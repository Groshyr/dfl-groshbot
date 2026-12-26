"""Document search. Public and internal files live in separate indexes."""

import re
import sqlite3
import sys
from pathlib import Path
from typing import NamedTuple

TOPICS = ("gn", "gallia", "rules", "laws")
SCOPES = ("public", "internal")
# A Markdown heading, or a line opening with a numbered rule, article or infocard.
HEADING = re.compile(
    r"^(?:#{1,6}[ \t]+(?P<title>\S.*)"
    r"|(?P<mark>(?:(?:rule|article|section|infocard|правило|статья|раздел|инфокарта|§)"
    r"[ \t]*#?\d[\d.]*|\d+(?:\.\d+)+)\b.*))$",
    re.MULTILINE | re.IGNORECASE,
)
STOP = frozenset(
    re.findall(
        r"\w+",
        "a about an and any are by can did do does for from had has have how in is it "
        "me of on or say tell that the there this to was were what when where which "
        "who why with без был была было были где для есть и из или как какая какие "
        "какой когда кто ли мне на не о об от по про с скажи что это",
    )
)


class Hit(NamedTuple):
    source: str
    body: str


def frontmatter(data):
    """Optional leading '---' block with authority and jurisdiction."""
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", data, re.DOTALL)
    if not m:
        return {}, 0
    pairs = (line.partition(":") for line in m[1].splitlines())
    return {k.strip().lower(): v.strip() for k, _, v in pairs}, m.end()


def passages(data, start):
    """Yield (offset, section, body), never mixing two sections in one passage."""
    marks = list(HEADING.finditer(data, start))
    edges = [(start, "", start)] + [
        (m.start(), (m["title"] or m["mark"]).strip(), m.end() if m["title"] else None)
        for m in marks
    ]
    for n, (begin, section, after) in enumerate(edges):
        stop = edges[n + 1][0] if n + 1 < len(edges) else len(data)
        if after is not None and not data[after:stop].strip():
            continue  # a bare heading
        while begin < stop:
            end = min(begin + 1500, stop)
            if end < stop:
                end = max(begin + 1100, data.rfind("\n", begin + 1100, end))
            yield begin, section, data[begin:end]
            if end == stop:
                break
            begin = end - 180


def index(folder):
    folder = Path(folder)
    archives = {}
    for scope in SCOPES:
        db = archives[scope] = sqlite3.connect(":memory:")
        db.execute(
            "CREATE VIRTUAL TABLE docs USING fts5(topic UNINDEXED,source UNINDEXED,"
            "legacy UNINDEXED,body,tokenize='porter unicode61')"
        )
    for topic in TOPICS:
        places = [(scope, folder / scope / topic) for scope in SCOPES]
        if (folder / topic).is_dir():
            # The old layout does not say what is public, so keep it closed.
            print(f"docs/{topic} is treated as internal", file=sys.stderr)
            places.append(("internal", folder / topic))
        for scope, place in places:
            for path in sorted(place.glob("*")):
                if path.suffix.lower() in (".md", ".txt") and path.is_file():
                    add(archives[scope], topic, path)
    for db in archives.values():
        db.commit()
    return archives


def add(db, topic, path):
    data = path.read_text(encoding="utf-8-sig")
    meta, start = frontmatter(data)
    authority = meta.get("authority", "")
    jurisdiction = meta.get("jurisdiction", "")
    if topic == "laws" and not jurisdiction:
        jurisdiction = "not stated"
    suffix = f" • {authority}" if authority else ""
    suffix += f" • jurisdiction: {jurisdiction}" if jurisdiction else ""
    db.executemany(
        "INSERT INTO docs VALUES(?,?,?,?)",
        (
            (
                topic,
                path.name
                + (f" § {section[:80]}" if section else "")
                + f" @{offset}"
                + suffix,
                int(authority.startswith("4.86")),
                body.strip(),
            )
            for offset, section, body in passages(data, start)
            if body.strip()
        ),
    )


def has(archives, scopes, topic):
    return any(
        archives[s]
        .execute("SELECT 1 FROM docs WHERE topic=? LIMIT 1", (topic,))
        .fetchone()
        for s in scopes
    )


def search(archives, scopes, topic, question, strict=False):
    """Best passages from the given scopes only. Strict wants half of the terms.

    Ranks of separate indexes are not comparable, matched terms are, so they go first.
    """
    words = re.findall(r"\w+(?:\.\w+)*", question.lower())
    terms = [f'"{w}"' for w in dict.fromkeys(words) if w not in STOP][:24]
    if not terms:
        return []
    found = []
    for scope in scopes:
        db = archives[scope]
        rows = db.execute(
            "SELECT rowid,legacy,rank,source,body FROM docs "
            "WHERE docs MATCH ? AND topic=? ORDER BY legacy,rank LIMIT 40",
            (" OR ".join(terms), topic),
        ).fetchall()
        seen = {}
        for term in terms:
            for (row,) in db.execute(
                "SELECT rowid FROM docs WHERE docs MATCH ? AND topic=?", (term, topic)
            ):
                seen[row] = seen.get(row, 0) + 1
        found += [
            (legacy, -seen[row], rank, source, body)
            for row, legacy, rank, source, body in rows
            if not strict or seen[row] * 2 >= len(terms)
        ]
    # Passages from 4.86 only fill gaps left by current material.
    found.sort()
    return [Hit(source, body) for *_, source, body in found[:4]]
