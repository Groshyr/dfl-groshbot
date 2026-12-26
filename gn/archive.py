import re
import sqlite3
from pathlib import Path


def index(folder):
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE VIRTUAL TABLE docs USING fts5(topic UNINDEXED,source UNINDEXED,body,tokenize='porter unicode61')"
    )
    for topic in ("gn", "gallia", "rules", "laws"):
        for path in (Path(folder) / topic).glob("*"):
            if path.suffix.lower() not in (".md", ".txt") or not path.is_file():
                continue
            data = path.read_text(encoding="utf-8-sig")
            start = 0
            while start < len(data):
                end = min(start + 1500, len(data))
                if end < len(data):
                    end = max(start + 1100, data.rfind("\n", start + 1100, end))
                db.execute(
                    "INSERT INTO docs VALUES(?,?,?)",
                    (topic, f"{path.name} @{start}", data[start:end]),
                )
                if end == len(data):
                    break
                start = end - 180
    db.commit()
    return db


def search(db, topic, q):
    words = [
        x
        for x in re.findall(r"\w+", q.lower())
        if x
        not in [
            "what",
            "who",
            "why",
            "when",
            "was",
            "the",
            "is",
            "can",
            "did",
            "in",
            "of",
            "to",
            "are",
            "a",
            "an",
            "and",
            "как",
            "что",
            "это",
            "для",
            "где",
            "когда",
            "кто",
        ]
    ]
    if not words:
        return []
    query = " OR ".join('"' + x + '"' for x in dict.fromkeys(words[:24]))
    return db.execute(
        "SELECT source,body FROM docs WHERE docs MATCH ? AND topic=? ORDER BY rank LIMIT 4",
        (query, topic),
    ).fetchall()
