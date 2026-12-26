import json
from datetime import UTC, datetime, timedelta

from bs4 import BeautifulSoup


def parse(text, offset):
    soup = BeautifulSoup(text, "html.parser")
    tables = soup.select("#pid_2411988 table")
    if len(tables) != 2 or "</html>" not in text.lower():
        raise ValueError("unexpected registry page")
    rows = [
        [c.get_text(strip=True) for c in r.find_all("td", recursive=False)]
        for r in tables[-1].select("tr")
    ]
    if not rows or rows[0] != ["HOLDER", "AFFILIATION", "AREA", "VALIDITY"]:
        raise ValueError("unexpected header")

    def date(s):
        d, m, y = map(int, s.split("/"))
        return datetime(y + offset, m, d, tzinfo=UTC)

    permits = []
    for name, org, area, validity in rows[1:]:
        if area != "Languedoc Permit":
            continue
        a, b = validity.split(" - ")
        permits.append(
            {
                "name": name,
                "from": date(a).isoformat(),
                "until": (date(b) + timedelta(days=1)).isoformat(),
            }
        )
    if not permits:
        raise ValueError("manual check required for empty registry")
    return json.dumps({"complete": True, "permits": permits})
