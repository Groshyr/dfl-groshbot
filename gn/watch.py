"""One GN guild per database. Times are UTC seconds."""

import datetime as dt
import json
import sqlite3


def connect(path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, t INTEGER);
    CREATE TABLE IF NOT EXISTS live(id TEXT PRIMARY KEY,name TEXT,system TEXT);
    CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY,name TEXT,t INTEGER,route TEXT,status TEXT);
    CREATE TABLE IF NOT EXISTS permit(id TEXT PRIMARY KEY,start INTEGER,end INTEGER);
    """)
    return db


def stamp(db, key):
    row = db.execute("SELECT t FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else 0


def epoch(s):
    t = dt.datetime.fromisoformat(s)
    return int((t if t.tzinfo else t.replace(tzinfo=dt.UTC)).timestamp())


def sync(db, text, now, prefixes=()):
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
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS prefix(id TEXT PRIMARY KEY)")
        db.execute("DELETE FROM prefix")
        db.executemany(
            "INSERT INTO prefix VALUES(?)",
            [(x.casefold(),) for x in prefixes if x.strip()],
        )
        db.execute("DELETE FROM permit")
        db.executemany("INSERT INTO permit VALUES(?,?,?)", rows)
        db.execute("DELETE FROM pending")
        db.execute("REPLACE INTO meta VALUES('sync',?)", (now,))


def status(db, key, t, now):
    last = stamp(db, "sync")
    if not last or now - last > 86400:
        return "REGISTER UNKNOWN"
    row = db.execute("SELECT start,end FROM permit WHERE id=?", (key,)).fetchone()
    if not row:
        row = db.execute(
            "SELECT start,end FROM permit JOIN prefix USING(id) WHERE substr(?,1,length(id))=id ORDER BY length(id) DESC LIMIT 1",
            (key,),
        ).fetchone()
        if not row:
            return "NO RECORD"
    if t < row[0]:
        return "NOT YET VALID"
    return "VALID" if t < row[1] else "EXPIRED"


def observe(db, raw, now, routes):
    data = {k.lower(): v for k, v in raw.items()}
    t = epoch(data["timestamp"])
    prev = stamp(db, "online")
    if (
        data.get("error")
        or not isinstance(data["players"], list)
        or not -30 <= now - t <= 180
    ):
        raise ValueError("unusable snapshot")
    if t <= prev:
        return
    old = dict(db.execute("SELECT id,system FROM live")) if 0 < t - prev <= 150 else {}
    with db:
        db.execute("DELETE FROM live")
        for player in data["players"]:
            p = {k.lower(): v for k, v in player.items()}
            name, system = p["name"].strip(), p["system"].strip()
            if not name or not system:
                raise ValueError("empty player fields")
            key = name.casefold()
            db.execute("INSERT INTO live VALUES(?,?,?)", (key, name, system))
            origin = old.get(key)
            if origin and [origin, system] in routes:
                result = status(db, key, t, now)
                if result != "VALID" and t > stamp(db, "sync"):
                    db.execute(
                        "INSERT OR IGNORE INTO pending VALUES(?,?,?,?,?)",
                        (key, name, t, f"{origin} → {system}", result),
                    )
        db.execute("REPLACE INTO meta VALUES('online',?)", (t,))


def report(db, now, systems=None):
    seen, updated = stamp(db, "online"), stamp(db, "sync")
    rows = [
        f"OOC • Languedoc permits • sync {f'<t:{updated}:R>' if updated else 'unknown'}"
    ]
    if systems is None:
        for name, t, route, state in db.execute(
            "SELECT name,t,route,status FROM pending ORDER BY t DESC"
        ):
            rows.append(f"{name} • <t:{t}:t> • possible {route} • {state}")
    else:
        if not seen or now - seen > 180:
            return rows + ["Online feed unavailable or stale"]
        rows[0] += f" • online <t:{seen}:R>"
        for key, name, system in db.execute("SELECT * FROM live ORDER BY system,id"):
            if system.casefold() in {s.casefold() for s in systems}:
                rows.append(f"{name} • {system} • {status(db, key, now, now)}")
    return rows if len(rows) > 1 else rows + ["No matches"]
