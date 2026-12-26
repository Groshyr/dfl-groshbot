"""Register or remove the GN guild commands, one by one.

Bulk overwrite deletes every command it does not mention, so it is never used here.
Discord does not tell who created a command, so the IDs we created are kept in a file.
"""

import asyncio
import json
import os
import sys
import time
from getpass import getpass
from pathlib import Path

MANIFEST = json.loads(
    Path(__file__).with_name("commands.json").read_text(encoding="utf-8")
)
NAMES = frozenset(c["name"] for c in MANIFEST)
LEDGER = Path("local/owned-commands.json")


class Conflict(RuntimeError):
    """Going on would change or shadow commands that do not belong to GN."""


def shape(command):
    """The fields we define, without the defaults Discord adds or leaves out."""
    return command["description"], [
        (
            o["type"],
            o["name"],
            o["description"],
            bool(o.get("required")),
            o.get("min_length"),
            o.get("max_length"),
            [(c["name"], c["value"]) for c in o.get("choices") or []],
        )
        for o in command.get("options") or []
    ]


def owned(ledger):
    if not ledger.exists():
        return set()
    return set(json.loads(ledger.read_text(encoding="utf-8")))


def remember(ledger, ids):
    temp = ledger.with_suffix(".tmp")
    temp.write_text(json.dumps(sorted(ids)), encoding="utf-8")
    temp.replace(ledger)


def ours(command, ids):
    """Only the ID proves it, another integration may use the same name and shape."""
    return str(command["id"]) in ids


async def current(http, app, guild):
    return {
        "global": await http.get_global_commands(app),
        "guild": await http.get_guild_commands(app, guild),
    }


async def foreign(http, app, guild, ids):
    """Whether the application has commands outside GN, in any of its guilds."""
    have = await current(http, app, guild)
    if have["global"] or not all(ours(c, ids) for c in have["guild"]):
        return True
    last = None
    while page := await http.get_guilds(200, after=last, with_counts=False):
        for other in page:
            if str(other["id"]) != str(guild) and not all(
                ours(c, ids) for c in await http.get_guild_commands(app, other["id"])
            ):
                return True
        last = page[-1]["id"]
    return False


async def register(http, app, guild, ledger=LEDGER, shared=False, adopt=False):
    """Create or update what differs. Returns the changed names."""
    ids = owned(ledger)
    have = {
        c["name"]: c
        for c in await http.get_guild_commands(app, guild)
        if c.get("type", 1) == 1 and c["name"] in NAMES
    }
    if adopt:
        ids |= {str(c["id"]) for c in have.values()}
    taken = [name for name, c in have.items() if not ours(c, ids)]
    if taken:
        raise Conflict(f"{', '.join(taken)} exists and was not created by GN")
    if not shared and await foreign(http, app, guild, ids):
        raise Conflict("this application has commands outside GN")
    changed = []
    for command in MANIFEST:
        name = command["name"]
        if name in have and shape(have[name]) == shape(command):
            continue
        created = await http.upsert_guild_command(app, guild, command)
        ids.add(str(created["id"]))
        remember(ledger, ids)  # after every call, a later one may fail
        changed.append(name)
    remember(ledger, ids)
    return changed


async def remove(http, app, guild, ledger=LEDGER):
    """Delete only the GN commands of this guild. Returns the removed names."""
    ids = owned(ledger)
    gone = [c for c in await http.get_guild_commands(app, guild) if ours(c, ids)]
    for command in gone:
        await http.delete_guild_command(app, guild, command["id"])
    return [c["name"] for c in gone]


async def main(action, flags):
    import discord

    import service

    guild = service.load("local/config.json")["guild"]
    token = os.environ.get("GN_TOKEN") or getpass("Discord bot token: ")
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        http, app = client.http, client.application_id
        before = json.dumps(
            await current(http, app, guild), ensure_ascii=False, indent=2
        )
        if action == "list":
            return print(before)
        backup = Path(f"local/commands-{app}-{int(time.time())}.json")
        backup.write_text(before, encoding="utf-8")
        print("Previous commands saved to", backup)
        if action == "register":
            changed = await register(
                http,
                app,
                guild,
                shared="--shared" in flags,
                adopt="--adopt" in flags,
            )
            print("Changed", changed)
        else:
            print("Removed", await remove(http, app, guild))


if __name__ == "__main__":
    action, *flags = sys.argv[1:] or [""]
    allowed = {"--shared", "--adopt"} if action == "register" else set()
    if action not in ("list", "register", "remove") or set(flags) - allowed:
        raise SystemExit(
            "usage: commands.py list | register [--shared] [--adopt] | remove"
        )
    try:
        asyncio.run(main(action, flags))
    except Conflict as exc:
        raise SystemExit(f"Stopped, nothing changed: {exc}. See README.") from None
