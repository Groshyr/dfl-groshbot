"""Discord-safe text. Everything from players, documents or sites goes through escape."""

import re

LIMIT = 1900
SPECIAL = re.compile(r"https?://[^\s<>|*`\[\]\\@]+|[\\*_~`|\[\]<>#]|@(?=everyone|here)")


def escape(value):
    def safe(m):
        if m[0] == "@":
            return "@\u200b"
        return m[0] if m[0].startswith("http") else "\\" + m[0]

    return SPECIAL.sub(safe, value)


def shorten(value, limit):
    if len(value) <= limit:
        return value
    cut = value.rfind(" ", limit // 2, limit)
    return value[: cut if cut > 0 else limit] + " … (shortened)"


def split(lines):
    """Pack lines into messages below the Discord limit without dropping any text."""
    pieces = []
    for line in "\n".join(lines).split("\n"):
        while len(line) > LIMIT:
            cut = line.rfind(" ", LIMIT // 2, LIMIT)
            cut = cut if cut > 0 else LIMIT
            head = line[:cut]
            # Keep a backslash together with the character it escapes.
            cut -= (len(head) - len(head.rstrip("\\"))) % 2
            pieces.append(line[:cut])
            line = line[cut:]
        pieces.append(line)
    parts = [""]
    for piece in pieces:
        if len(parts[-1]) + len(piece) + 1 > LIMIT:
            parts.append("")
        parts[-1] += piece + "\n"
    return [p.strip() for p in parts if p.strip()]
