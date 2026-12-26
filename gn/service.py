"""The four GN operations, independent of Discord. See README for the contract."""

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

import archive
import ask
import commands
import darkstat
import poll
import text
import watch

FIELDS = {
    "request_id",
    "operation",
    "guild_id",
    "channel_id",
    "user_id",
    "role_ids",
    "args",
}
OPTIONS = {c["name"]: c["options"] for c in commands.MANIFEST}
ROLE_KEYS = ("archive_roles", "internal_roles", "border_roles")


class BadRequest(ValueError):
    pass


def load(path):
    """Read and check the configuration. Roles missing from it grant nothing."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        cfg = {**{key: [] for key in ROLE_KEYS}, "ai_internal": False, **raw}
        cfg["guild"] = str(cfg["guild"])
        for key in ROLE_KEYS:
            if not isinstance(cfg[key], list):
                raise TypeError(f"{key} must be a list")
            cfg[key] = frozenset(map(str, cfg[key]))
            if cfg["guild"] in cfg[key]:
                raise ValueError(f"{key} contains @everyone")
        if type(cfg["ai_internal"]) is not bool:
            raise ValueError("ai_internal must be true or false")
        if type(cfg["ags_offset"]) is not int:
            raise ValueError("ags_offset must be a number")
        if any(len(r) != 2 for r in cfg["routes"]):
            raise ValueError("routes must be pairs")
        if not all(isinstance(v, list) for v in cfg["areas"].values()):
            raise ValueError("areas must map names to lists")
        if not isinstance(cfg["prefixes"], list):
            raise TypeError("prefixes must be a list")
    except KeyError as exc:
        raise SystemExit(f"{path}: missing {exc}") from None
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise SystemExit(f"{path}: {exc}") from None
    return cfg


def is_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9]{1,20}", value))


def check(req):
    """Validated arguments of a request, or BadRequest."""
    if not isinstance(req, dict) or set(req) != FIELDS:
        raise BadRequest("fields")
    if not isinstance(req["operation"], str) or req["operation"] not in OPTIONS:
        raise BadRequest("operation")
    if not isinstance(req["request_id"], str) or not 1 <= len(req["request_id"]) <= 100:
        raise BadRequest("request_id")
    if not all(is_id(req[k]) for k in ("guild_id", "channel_id", "user_id")):
        raise BadRequest("ids")
    if not isinstance(req["role_ids"], list) or not all(map(is_id, req["role_ids"])):
        raise BadRequest("role_ids")
    args, options = req["args"], OPTIONS[req["operation"]]
    if not isinstance(args, dict) or set(args) - {o["name"] for o in options}:
        raise BadRequest("args")
    clean = {}
    for option in options:
        name = option["name"]
        if name not in args:
            if option.get("required"):
                raise BadRequest(name)
            continue
        value = args[name].strip() if isinstance(args[name], str) else ""
        low, high = max(option.get("min_length", 1), 1), option.get("max_length", 100)
        choices = [c["value"] for c in option.get("choices", ())]
        if not low <= len(value) <= high or (choices and value not in choices):
            raise BadRequest(name)
        clean[name] = value
    return clean


class Service:
    def __init__(self, cfg, db, archives, env, clock=time.time):
        self.cfg, self.db = cfg, db
        self.clock = lambda: int(clock())
        self.poller = poll.Poller(db, cfg, env, self.clock)
        self.desk = ask.Desk(archives, cfg, env, self.clock)
        self.darkstat = darkstat.DarkStat(self.clock)

    async def handle(self, req):
        """Always returns a reply. Failures stay inside the module."""
        rid = req.get("request_id") if isinstance(req, dict) else None
        try:
            args = check(req)
            code, lines, sources = await self.dispatch(req, args)
        except BadRequest:
            code, lines, sources = "bad_request", ["Invalid request"], []
        except Exception as exc:  # noqa: BLE001 - process boundary, details go to the log
            print("GN failure", type(exc).__name__, file=sys.stderr, flush=True)
            code, lines, sources = "internal", ["GN module error"], []
        return {
            "request_id": rid if isinstance(rid, str) else None,
            "code": code,
            "messages": text.split(lines),
            "sources": sources,
        }

    async def dispatch(self, req, args):
        # Access comes first: nothing below runs for a denied request.
        op, roles = req["operation"], set(req["role_ids"])
        home = req["guild_id"] == self.cfg["guild"]
        officer, reader, border = (
            home and not roles.isdisjoint(self.cfg[k])
            for k in ("internal_roles", "archive_roles", "border_roles")
        )
        scopes = archive.SCOPES if officer else ("public",) if reader else ()
        self.desk.restrict(req["guild_id"], req["user_id"], scopes)
        if op in ("gn-online", "gn-border"):
            if not border:
                return "denied", ["Access denied"], []
            return self.territory(op, args)
        if not scopes:
            return "denied", ["Access denied"], []
        if op == "gn-stat":
            return await self.darkstat.lookup(args["query"])
        key = (req["guild_id"], req["channel_id"], req["user_id"], args["topic"])
        return await self.desk.answer(key, scopes, args["topic"], args["question"])

    def territory(self, op, args):
        if op == "gn-border":
            code, lines = watch.border(self.db, self.clock())
        else:
            area = args.get("area", "Gallia")
            areas = {k.casefold(): v for k, v in self.cfg["areas"].items()}
            systems = areas.get(area.casefold(), [area])
            code, lines = watch.online(self.db, self.clock(), systems)
            lines.insert(1, "Area • " + text.escape(area))
        return code, lines + list(self.poller.notes.values()), []

    async def run(self):
        """Background updates until cancelled."""

        async def expire():
            while True:
                await asyncio.sleep(60)
                self.desk.purge()

        await asyncio.gather(self.poller.run(), expire())


def start():
    """The service for the current directory, configured by local/ and environment."""
    cfg = load("local/config.json")
    return Service(
        cfg,
        watch.connect("local/watch.sqlite"),
        archive.index("local/docs"),
        os.environ,
    )
