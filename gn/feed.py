"""Decode the forum's embedded data without executing any page script."""

import json
import re


def decode(text):
    text = text.lstrip("\ufeff \n\t\r")
    if text.startswith("{"):
        return json.loads(text)
    markers = list(re.finditer(r"\bvar\s+json_data\s*=\s*JSON\.parse\(\s*", text))
    if len(markers) != 1 or "player_table" not in text:
        raise ValueError("unrecognised players page")
    raw, _ = json.JSONDecoder().raw_decode(text, markers[0].end())
    return json.loads(raw)
