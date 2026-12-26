"""Object lookup on DarkStat. Reports a failure instead of guessing."""

import json

import net
from text import escape, shorten

SITE = "https://darkstat.dd84ai.com/"


def render(text):
    data = {k.lower(): v for k, v in json.loads(text).items()}
    content, found = data.get("content") or [], data.get("found") or []
    if not isinstance(content, list) or not isinstance(found, list):
        raise TypeError("bad DarkStat response")
    body = "\n".join(content).replace("**", "").replace("```yml", "").replace("```", "")
    body = body.strip()
    if not body or (not found and body.lower().startswith("no matching")):
        return "no_data", [
            "No match on DarkStat. Try a more specific name or nickname."
        ]
    # An exact nickname match is described in full even when Found lists others.
    if len(found) > 1 and not body.startswith("entity:"):
        rows = [
            " • ".join(
                escape(str(f.get(k) or "—")) for k in ("Name", "Nickname", "Entity")
            )
            for f in found[:10]
        ]
        return "ok", [f"{len(found)} matches, repeat with an exact nickname", *rows]
    return "ok", [escape(shorten(body, 3500))]


class DarkStat:
    def __init__(self, clock):
        self.clock, self.resume = clock, 0

    async def lookup(self, query):
        """Response code, lines and sources."""
        if self.clock() < self.resume:
            code, lines = "rate_limited", ["DarkStat request limit reached. Try later."]
        else:
            code, lines = await self.ask(query)
        return code, [*lines, SITE], [SITE]

    async def ask(self, query):
        try:
            reply = await net.request(
                "POST",
                SITE + "api/info_query",
                timeout=15,
                headers={"Accept": "application/json"},
                json={"Query": query},
            )
            if reply.status == 429:
                wait = int(reply.retry_after) if reply.retry_after.isdecimal() else 60
                self.resume = self.clock() + min(max(wait, 1), 3600)
                return "rate_limited", ["DarkStat request limit reached. Try later."]
            if reply.status != 200:
                raise ValueError("DarkStat error")
            return render(reply.text)
        except TimeoutError:
            return "unavailable", ["DarkStat timed out. No live data."]
        except net.ERRORS:
            return "unavailable", ["DarkStat unavailable. No live data."]
