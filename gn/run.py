"""Standalone bot for a separate Discord application. Never use the Darkbot token."""

import asyncio
import os
from getpass import getpass

import discord

import commands
import service

SILENT = discord.AllowedMentions.none()


def request(i):
    """The bridge request for a slash command interaction."""
    return {
        "request_id": str(i.id),
        "operation": i.data["name"],
        "guild_id": str(i.guild_id or 0),
        "channel_id": str(i.channel_id or 0),
        "user_id": str(i.user.id),
        "role_ids": [str(r.id) for r in getattr(i.user, "roles", [])],
        "args": {o["name"]: o["value"] for o in i.data.get("options", [])},
    }


class Bot(discord.Client):
    def __init__(self, core):
        # Member roles are resolved through the guild cache, which needs this intent.
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=SILENT)
        self.core = core

    async def setup_hook(self):
        # Runs once per process, before the gateway. Reconnects do not repeat it.
        await commands.register(self.http, self.application_id, self.core.cfg["guild"])
        self.updates = asyncio.create_task(self.core.run())

    async def on_interaction(self, i):
        if (
            i.type is not discord.InteractionType.application_command
            or i.data["name"] not in commands.NAMES
        ):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        first, *rest = (await self.core.handle(request(i)))["messages"]
        await i.edit_original_response(content=first, allowed_mentions=SILENT)
        for part in rest:
            await i.followup.send(part, ephemeral=True, allowed_mentions=SILENT)


if __name__ == "__main__":
    try:
        Bot(service.start()).run(
            os.environ.get("GN_TOKEN") or getpass("Discord bot token: ")
        )
    except commands.Conflict as exc:
        raise SystemExit(f"Stopped, nothing changed: {exc}. See README.") from None
