"""Background updates of the online snapshot and the permit registry."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import feed
import net
import registry
import watch

ONLINE_EVERY = 60
REGISTRY_EVERY = 1800


class Refused(Exception):
    """The site declined automated access. Only the operator may resume polling."""


async def fetch(url):
    reply = await net.request("GET", url)
    if reply.status >= 500:
        raise ValueError("source outage")
    if reply.status != 200:
        raise Refused(f"HTTP {reply.status}")
    return reply.text


class Poller:
    def __init__(self, db, cfg, env, clock):
        self.db, self.cfg, self.clock = db, cfg, clock
        self.sources = {
            "online": env.get("GN_ONLINE", ""),
            "registry": env.get("GN_REGISTER", ""),
        }
        self.notes = {}
        self.refused = set()  # sites, not sources: a refusal covers both
        # Restarts must not shorten the interval between requests to the site.
        self.due = {
            "online": watch.stamp(db, "online") + ONLINE_EVERY,
            "registry": watch.stamp(db, "sync") + REGISTRY_EVERY,
        }

    def remote(self, kind):
        return self.sources[kind].startswith(("https://", "http://"))

    def site(self, kind):
        return urlsplit(self.sources[kind]).hostname if self.remote(kind) else None

    def waiting(self, kind, every):
        now = self.clock()
        if self.site(kind) in self.refused:
            raise Refused("site refused another request")
        if self.remote(kind):
            if now < self.due[kind]:
                return True
            self.due[kind] = now + every
        return False

    async def online(self):
        """One update. False when no attempt was due."""
        if self.waiting("online", ONLINE_EVERY):
            return False
        source = self.sources["online"]
        if self.remote("online"):
            text = await fetch(source)
            try:
                data = feed.decode(text)
            except ValueError:
                raise Refused("login or unknown page") from None
        else:
            data = feed.decode(Path(source).read_text(encoding="utf-8-sig"))
        watch.observe(self.db, data, self.clock(), self.cfg["routes"])

    async def registry(self):
        """One update. False when no attempt was due."""
        if self.waiting("registry", REGISTRY_EVERY):
            return False
        source, now, digest = self.sources["registry"], self.clock(), ""
        if self.remote("registry"):
            asof = now
            text = await fetch(source)
            try:
                text = registry.parse(text, self.cfg["ags_offset"])
            except ValueError:
                raise Refused("login or unknown page") from None
        else:
            asof, fetched = int(Path(source).stat().st_mtime), None
            exported = not source.lower().endswith(".json")
            if exported and asof <= watch.stamp(self.db, "sync"):
                return
            text = Path(source).read_text(encoding="utf-8-sig")
            if not exported:
                fetched = json.loads(text).get("fetched_at")
            if fetched is not None:
                asof = int(fetched)
            else:
                # Copying an old export renews its date but not its contents.
                digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
                if digest == watch.stamp(self.db, "digest"):
                    return
            if asof > now + 30:
                raise ValueError("registry from the future")
            if asof <= watch.stamp(self.db, "sync"):
                return
            if exported:
                text = registry.parse(text, self.cfg["ags_offset"])
        watch.sync(self.db, text, asof, self.cfg["prefixes"], digest)

    def note(self, kind, text):
        if self.notes.get(kind) != text:
            print(text, file=sys.stderr, flush=True)
        self.notes[kind] = text

    async def loop(self, kind, step, seconds):
        while True:
            try:
                if await step() is not False:
                    self.notes.pop(kind, None)
            except Refused as exc:
                self.refused.add(self.site(kind))
                self.note(
                    kind,
                    f"Operator: {kind} source refused access ({exc}), polling stopped",
                )
                return
            except Exception as exc:  # noqa: BLE001 - keep the schedule alive
                self.note(kind, f"Operator: {kind} update failing")
                print(kind, type(exc).__name__, file=sys.stderr, flush=True)
            await asyncio.sleep(seconds)

    async def run(self):
        steps = (("online", self.online, 60), ("registry", self.registry, 30))
        await asyncio.gather(
            *(self.loop(k, step, s) for k, step, s in steps if self.sources[k])
        )
