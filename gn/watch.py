"""One GN guild per database. Times are UTC seconds.

Order is decided by source time, never by arrival. A registry read as of S settles
every crossing with t <= S and keeps every later one, whichever is processed first.
"""

import datetime as dt
import json
import re
import sqlite3
from contextlib import contextmanager

from text import escape

GAP = 150
STALE = 180
REGISTRY_TTL = 86400
BASIS = {
    "NO RECORD": "no matching permit in registry",
    "EXPIRED": "no matching permit in registry (expired)",
    "NOT YET VALID": "no matching permit in registry (not yet valid)",
    "REGISTER UNKNOWN": "registry status unknown",
}


class Stale(ValueError):
    """A well-formed snapshot outside the accepted time window."""


@contextmanager
def write(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    with write(db):
        if db.execute("PRAGMA user_version").fetchone()[0] < 1:
            migrate(db)
    return db


def migrate(db):
    # Column order matches version 0, so the previous release can still use the file.
    db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, t INTEGER)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS live(id TEXT PRIMARY KEY,name TEXT,system TEXT)"
    )
    db.execute("CREATE TABLE IF NOT EXISTS prefix(id TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE session(id TEXT PRIMARY KEY, active INTEGER)")
    db.execute(
        "CREATE TABLE permitted(id TEXT,name TEXT,t INTEGER,route TEXT,PRIMARY KEY(id,t))"
    )
    for table, columns in (
        (
            "pending",
            "id TEXT,name TEXT,t INTEGER,route TEXT,status TEXT,PRIMARY KEY(id,t)",
        ),
        ("permit", "id TEXT,start INTEGER,end INTEGER"),
    ):
        old = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if old:
            db.execute(f"ALTER TABLE {table} RENAME TO {table}_v0")
        db.execute(f"CREATE TABLE {table}({columns})")
        if old:
            db.execute(f"INSERT INTO {table} SELECT * FROM {table}_v0")
            db.execute(f"DROP TABLE {table}_v0")
    db.execute("PRAGMA user_version=1")


def stamp(db, key):
    row = db.execute("SELECT t FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else 0


def epoch(s):
    t = dt.datetime.fromisoformat(s)
    return int((t if t.tzinfo else t.replace(tzinfo=dt.UTC)).timestamp())


def sync(db, text, asof, prefixes=(), digest=""):
    """Replace the registry with the version read at asof. False if it is not newer."""
    # Reject partial responses and unexpected markup before replacing any records.
    doc = json.loads(text)
    if doc.get("complete") is not True or not isinstance(doc.get("permits"), list):
        raise ValueError("incomplete register")
    rows = []
    for p in doc["permits"]:
        name = p["name"].strip().casefold()
        start, end = epoch(p["from"]), epoch(p["until"])
        if not name or end <= start:
            raise ValueError("invalid permit")
        rows.append((name, start, end))
    # The previous release reads one row per holder, so the current permit goes first.
    rows.sort(key=lambda r: (not r[1] <= asof < r[2], -r[2]))
    with write(db):
        if asof <= stamp(db, "sync"):
            return False
        db.execute("DELETE FROM prefix")
        db.executemany(
            "INSERT OR IGNORE INTO prefix VALUES(?)",
            [(x.strip().casefold(),) for x in prefixes if x.strip()],
        )
        db.execute("DELETE FROM permit")
        db.executemany("INSERT INTO permit VALUES(?,?,?)", rows)
        db.execute("REPLACE INTO meta VALUES('sync',?)", (asof,))
        db.execute("REPLACE INTO meta VALUES('digest',?)", (digest,))
        # Later crossings were judged by the replaced version, so judge them again.
        later = db.execute(
            "SELECT id,name,t,route FROM pending WHERE t>?1 "
            "UNION ALL SELECT id,name,t,route FROM permitted WHERE t>?1",
            (asof,),
        ).fetchall()
        db.execute("DELETE FROM pending")
        db.execute("DELETE FROM permitted")
        for crossing in later:
            record(db, *crossing)
    return True


def record(db, key, name, t, route):
    """File a crossing under pending or permitted by the stored registry."""
    result = status(db, key, t, t)
    if result == "VALID":
        db.execute("INSERT INTO permitted VALUES(?,?,?,?)", (key, name, t, route))
    else:
        db.execute(
            "INSERT INTO pending VALUES(?,?,?,?,?)", (key, name, t, route, result)
        )


def status(db, key, t, now):
    last = stamp(db, "sync")
    if not last or now - last > REGISTRY_TTL:
        return "REGISTER UNKNOWN"
    # A holder may have several rows after a renewal, any one covering t is enough.
    rows = db.execute(
        "SELECT start,end FROM permit WHERE id=?1 OR "
        "(id IN (SELECT id FROM prefix) AND substr(?1,1,length(id))=id)",
        (key,),
    ).fetchall()
    if not rows:
        return "NO RECORD"
    if any(start <= t < end for start, end in rows):
        return "VALID"
    return "NOT YET VALID" if any(t < start for start, _ in rows) else "EXPIRED"


def active(player):
    """Time active in seconds, or None when the feed has no readable value."""
    for key, value in player.items():
        if re.sub(r"[^a-z]", "", key) not in ("timeactive", "time"):
            continue
        value = str(value).strip().lower()
        m = re.fullmatch(r"()(\d+):(\d\d)(?::(\d\d))?", value) or re.fullmatch(
            r"(?:(\d+)\s*d[a-z]*)?\s*(?:(\d+)\s*h[a-z]*)?\s*"
            r"(?:(\d+)\s*(?:m[a-z]*|$))?\s*(?:(\d+)\s*s[a-z]*)?",
            value,
        )
        if m and any(m.groups()):
            days, hours, minutes, seconds = (int(x or 0) for x in m.groups())
            return ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    return None


def observe(db, raw, now, routes):
    """Store a snapshot and record crossings. False if it is not newer."""
    data = {k.lower(): v for k, v in raw.items()}
    t = epoch(data["timestamp"])
    if data.get("error") or not isinstance(data["players"], list):
        raise ValueError("unusable snapshot")
    if not -30 <= now - t <= STALE:
        raise Stale("snapshot outside the time window")
    players = {}
    for player in data["players"]:
        p = {k.lower(): v for k, v in player.items()}
        name = p["name"].strip()
        key = name.casefold()
        if not name or key in players:
            raise ValueError("empty or repeated player name")
        system = (p.get("system") or "").strip() or "Unknown"
        players[key] = (name, system, active(p))
    allowed = {(a.casefold(), b.casefold()) for a, b in routes}
    with write(db):
        prev = stamp(db, "online")
        if t <= prev:
            return False
        old = {}
        if t - prev <= GAP:
            old = {
                key: (system, played)
                for key, system, played in db.execute(
                    "SELECT id,system,active FROM live LEFT JOIN session USING(id)"
                )
            }
        settled = stamp(db, "sync")
        db.execute("DELETE FROM live")
        db.execute("DELETE FROM session")
        for key, (name, system, played) in players.items():
            db.execute("INSERT INTO live VALUES(?,?,?)", (key, name, system))
            if played is not None:
                db.execute("INSERT INTO session VALUES(?,?)", (key, played))
            if key not in old or t <= settled:
                continue
            origin, before = old[key]
            if (origin.casefold(), system.casefold()) not in allowed:
                continue
            if None not in (before, played) and played < before:
                continue  # a new game session, not a jump
            record(db, key, name, t, f"{origin} → {system}")
        db.execute("REPLACE INTO meta VALUES('online',?)", (t,))
    return True


def header(db):
    updated = stamp(db, "sync")
    return (
        "OOC • Languedoc permits • registry sync "
        f"{f'<t:{updated}:R>' if updated else 'unknown'}"
    )


def online(db, now, systems):
    """Response code and lines for players in the given systems."""
    seen = stamp(db, "online")
    rows = [header(db)]
    if not seen or now - seen > STALE:
        last = f" • last snapshot <t:{seen}:f>" if seen else ""
        return "unavailable", rows + ["Online feed unavailable or stale" + last]
    rows.append(f"Online snapshot <t:{seen}:T>")
    wanted = {s.casefold() for s in systems}
    found = [
        f"{escape(name)} • {escape(system)} • {status(db, key, now, now)}"
        for key, name, system in db.execute("SELECT * FROM live ORDER BY system,id")
        if system.casefold() in wanted
    ]
    if found:
        return "ok", rows + found
    return "no_data", rows + ["No players seen in this area"]


def border(db, now):
    """Response code and lines for the first unsettled crossing of every ship."""
    rows = [header(db)]
    seen = stamp(db, "online")
    stale = not seen or now - seen > STALE
    if stale:
        rows.append("Online feed unavailable or stale • new entries are not observed")
    found = [
        f"{escape(name)} • <t:{t}:f> • {escape(route)} • Possible entry • {BASIS[state]}"
        for name, t, route, state in db.execute(
            "SELECT name,MIN(t),route,status FROM pending GROUP BY id ORDER BY 2 DESC"
        )
    ]
    if found:
        return "ok", rows + found
    rows.append("No possible entries recorded since registry sync")
    return "unavailable" if stale else "no_data", rows
