import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace as S
from unittest.mock import AsyncMock, patch

import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import archive
import bridge
import commands
import net
import run
import service
import text
import watch
from test_gn import permits, snapshot

HERE = Path(__file__).parent
READER, OFFICER, BORDER = "31", "32", "33"
CONFIG = {
    "guild": "1",
    "archive_roles": [READER],
    "internal_roles": [OFFICER],
    "border_roles": [BORDER],
    "areas": {"Gallia": ["Languedoc", "Burgundy"], "Border": ["Tau-23", "Languedoc"]},
    "routes": [["Tau-23", "Languedoc"]],
    "ags_offset": 1274,
    "prefixes": [],
}
DOCS = {
    "public/gn/history.md": "---\nauthority: roleplay\n---\n# History\n\n"
    "## Combined Fleet\nThe Combined Fleet was created in 744 AGS.\n",
    "internal/gn/orders.md": "## Order 7\nThe Combined Fleet sealed codeword is Mistral.\n",
    "public/rules/server.md": "1.1 Metagaming is forbidden.\n"
    "1.1.2 Out of character data must not be used in roleplay.\n",
    "public/laws/code.md": "---\njurisdiction: Gallia\n---\nArticle 5 Smuggling is a crime.\n",
    "public/gallia/old.md": "---\nauthority: 4.86 archive\n---\nBurgundy shipyard shipyard.\n",
    "public/gallia/new.md": "---\nauthority: infocard\n---\n"
    "Infocard 65536\nBurgundy hosts a shipyard among many other long described places.\n",
}


def write_docs(root, docs=DOCS):
    for name, body in docs.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def chat(content):
    return net.Reply(200, json.dumps({"choices": [{"message": {"content": content}}]}))


def ask(op="gn-ask", roles=(READER,), guild="1", user="7", channel="5", **args):
    if op == "gn-ask":
        args = {
            "topic": "gn",
            "question": "When was the Combined Fleet created?",
            **args,
        }
    return {
        "request_id": "r1",
        "operation": op,
        "guild_id": guild,
        "channel_id": channel,
        "user_id": user,
        "role_ids": list(roles),
        "args": args,
    }


CLOUD = {"GN_AI_URL": "https://ai.test/v1/chat/completions", "GN_MODEL": "m"}
LOCAL = {"GN_AI_URL": "http://127.0.0.1:1/v1/chat/completions", "GN_MODEL": "m"}
DARKBOT = {"id": "1", "type": 1, "name": "darkbot", "description": "original"}
MENU = {"id": "2", "type": 3, "name": "gn-ask", "description": ""}


class ServiceCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.t = watch.epoch("2026-12-22T12:00:00Z")
        self.now = self.t
        self.db = watch.connect(":memory:")
        self.addCleanup(self.db.close)
        self.core = self.make()

    def make(self, docs=DOCS, env=None, **changes):
        root = Path(tempfile.mkdtemp(dir=self.root))
        write_docs(root / "docs", docs)
        path = root / "config.json"
        path.write_text(json.dumps({**CONFIG, **changes}), encoding="utf-8")
        archives = archive.index(root / "docs")
        for db in archives.values():
            self.addCleanup(db.close)
        return service.Service(
            service.load(path), self.db, archives, env or {}, lambda: self.now
        )

    def call(self, req, core=None):
        with redirect_stderr(io.StringIO()):
            reply = asyncio.run((core or self.core).handle(req))
        self.assertTrue(reply["messages"])
        self.assertTrue(all(0 < len(m) <= 1900 for m in reply["messages"]))
        return reply["code"], "\n".join(reply["messages"]), reply["sources"]


class TestAccess(ServiceCase):
    def test_denied_before_any_data(self):
        core = self.make(env={"GN_AI_URL": "https://ai.test/", "GN_MODEL": "m"})
        core.db = None
        for op, args in (
            ("gn-ask", {}),
            ("gn-stat", {"query": "Malta"}),
            ("gn-online", {}),
            ("gn-border", {}),
        ):
            for change in (
                {"roles": ()},
                {"roles": ("99",)},
                {"guild": "2", "roles": (READER, OFFICER, BORDER)},
            ):
                with (
                    self.subTest(op=op, change=change),
                    patch.object(net, "request", AsyncMock()) as http,
                    patch.object(archive, "search") as search,
                ):
                    code, message, _ = self.call(ask(op, **{**change, **args}), core)
                    self.assertEqual((code, message), ("denied", "Access denied"))
                    http.assert_not_awaited()
                    search.assert_not_called()

    def test_roles_do_not_overlap(self):
        self.assertEqual(self.call(ask("gn-border"))[0], "denied")
        self.assertEqual(self.call(ask(roles=(BORDER,)))[0], "denied")
        self.assertNotEqual(self.call(ask("gn-border", roles=(BORDER,)))[0], "denied")

    def test_internal_material_needs_internal_role(self):
        query = {"question": "Combined Fleet codeword"}
        _, message, sources = self.call(ask(**query))
        self.assertNotIn("Mistral", message)
        self.assertNotIn("orders", message + str(sources))
        self.now += 60
        self.assertIn("Mistral", self.call(ask(roles=(OFFICER,), **query))[1])

    def test_old_layout_stays_closed(self):
        with redirect_stderr(io.StringIO()):
            core = self.make({"rules/x.md": "Metagaming is forbidden."})
        query = {"topic": "rules", "question": "metagaming"}
        self.assertEqual(self.call(ask(**query), core)[0], "no_data")
        self.now += 60
        self.assertEqual(self.call(ask(roles=(OFFICER,), **query), core)[0], "ok")

    def test_malformed_requests(self):
        for req in (
            None,
            [],
            {},
            {**ask(), "path": "C:/"},
            {**ask(), "operation": "shell"},
            {**ask(), "operation": ["gn-ask"]},
            {**ask(), "guild_id": 1},
            {**ask(), "role_ids": READER},
            {**ask(), "request_id": ""},
            ask(topic="../local"),
            ask(question=" "),
            ask(question="x" * 401),
            ask(url="https://evil.test"),
            ask("gn-stat", query="ab"),
            ask("gn-stat"),
        ):
            with self.subTest(req=req):
                self.assertEqual(self.call(req)[0], "bad_request")

    def test_configuration(self):
        path = self.root / "config.json"
        for change in (
            {"archive_roles": ["1"]},  # @everyone
            {"border_roles": BORDER},
            {"ai_internal": "false"},
            {"routes": [["Tau-23"]]},
        ):
            path.write_text(json.dumps({**CONFIG, **change}))
            with self.subTest(change=change), self.assertRaises(SystemExit):
                service.load(path)
        old = {k: v for k, v in CONFIG.items() if k != "internal_roles"}
        path.write_text(json.dumps(old))
        self.assertEqual(service.load(path)["internal_roles"], frozenset())

    def test_failure_is_contained(self):
        with patch.object(archive, "search", side_effect=RuntimeError("secret path")):
            code, message, _ = self.call(ask())
        self.assertEqual((code, message), ("internal", "GN module error"))


class TestTerritory(ServiceCase):
    def test_online_and_border(self):
        watch.sync(self.db, permits(), self.t - 5)
        for delta, system in ((0, "Tau-23"), (60, "Languedoc")):
            self.now = self.t + delta
            data = snapshot(self.now, ("B|-Test_*", system))
            watch.observe(self.db, data, self.now, CONFIG["routes"])
        code, message, _ = self.call(ask("gn-online", roles=(BORDER,)))
        self.assertEqual(code, "ok")
        self.assertIn("B\\|-Test\\_\\* • Languedoc • NO RECORD", message)
        self.assertIn(f"<t:{self.now}:T>", message)
        self.assertEqual(
            self.call(ask("gn-online", roles=(BORDER,), area="Burgundy"))[0], "no_data"
        )
        self.assertEqual(
            self.call(ask("gn-online", roles=(BORDER,), area="border"))[0], "ok"
        )
        self.assertIn("Possible entry", self.call(ask("gn-border", roles=(BORDER,)))[1])

    def test_operator_note_is_visible(self):
        self.core.poller.notes["online"] = "Operator: polling stopped"
        self.assertIn(
            "polling stopped", self.call(ask("gn-online", roles=(BORDER,)))[1]
        )


class TestAsk(ServiceCase):
    def answer(self, *replies, env=None, **request):
        core = self.make(env=env or CLOUD)
        with patch.object(net, "request", AsyncMock(side_effect=replies)) as http:
            result = self.call(ask(**request), core)
        return *result, http

    def test_acceptance_questions_without_model(self):
        code, message, sources = self.call(ask())
        self.assertEqual(code, "ok")
        self.assertIn("744 AGS", message)
        self.assertIn("history.md § Combined Fleet", sources[0])
        code, message, sources = self.call(
            ask(topic="rules", question="Is metagaming allowed?")
        )
        self.assertIn("1.1 Metagaming", sources[0])
        self.assertIn("not in-game law", message)
        for question, words in (
            ("Who built the orbital casino near Manchester?", "Not enough data"),
            ("Кто построил казино?", "Недостаточно данных"),
        ):
            code, message, sources = self.call(
                ask(topic="gallia", question=question, user=str(len(question)))
            )
            self.assertEqual((code, sources), ("no_data", []))
            self.assertIn(words, message)

    def test_exact_paragraph(self):
        sources = self.call(ask(topic="rules", question="1.1.2"))[2]
        self.assertIn("§ 1.1.2", sources[0])

    def test_labels(self):
        self.assertIn(
            "Article 5", self.call(ask(topic="laws", question="smuggling"))[2][0]
        )
        self.assertIn(
            "jurisdiction: Gallia",
            self.call(ask(topic="laws", question="smuggling", user="8"))[1],
        )
        sources = self.call(ask(topic="gallia", question="Burgundy shipyard"))[2]
        self.assertIn("infocard", sources[0])
        self.assertIn("4.86", sources[-1])

    def test_missing_documents(self):
        core = self.make({})
        code, message, _ = self.call(ask(), core)
        self.assertEqual(code, "no_data")
        self.assertIn("no accessible documents", message)

    def test_model_answer_with_citation(self):
        code, message, sources, http = self.answer(
            chat("combined fleet created"), chat("It was created in 744 AGS [1].")
        )
        self.assertEqual(code, "ok")
        self.assertIn("It was created in 744 AGS", message)
        self.assertEqual(len(sources), 1)
        self.assertIn(sources[0].split(" §")[0], message)
        self.assertEqual(http.await_count, 2)

    def test_unbacked_answers_fall_back_to_excerpt(self):
        for bad in (
            "Created in 744 AGS.",
            "Created in 744 AGS [9].",
            "In 745 AGS [1].",
            "It has 12 ships [1].",
        ):
            with self.subTest(bad=bad):
                code, message, sources, _ = self.answer(
                    chat("combined fleet"), chat(bad)
                )
                self.assertEqual(code, "ok")
                self.assertIn("did not match its sources", message)
                self.assertIn("744 AGS", message)
                self.assertNotIn("745", message)
                self.assertTrue(sources)

    def test_model_reports_missing_data(self):
        code, message, sources, _ = self.answer(chat("fleet"), chat("INSUFFICIENT"))
        self.assertEqual((code, sources), ("no_data", []))
        self.assertIn("Not enough data", message)

    def test_model_failure_returns_excerpt(self):
        for reply in (net.Reply(500, ""), net.Reply(200, "<html>"), TimeoutError()):
            with self.subTest(reply=reply):
                code, message, sources, _ = self.answer(reply, reply)
                self.assertEqual(code, "ok")
                self.assertIn("AI is unavailable", message)
                self.assertIn("744 AGS", message)
                self.assertTrue(sources)

    def test_internal_documents_stay_off_the_cloud(self):
        _, message, _, http = self.answer(roles=(OFFICER,))
        http.assert_not_awaited()
        self.assertIn("not approved for internal", message)
        _, _, _, http = self.answer(
            chat("codeword"), chat("Mistral [1]"), env=LOCAL, roles=(OFFICER,)
        )
        self.assertEqual(http.await_count, 2)
        _, _, _, http = self.answer(
            chat("rules"),
            chat("INSUFFICIENT"),
            roles=(OFFICER,),
            topic="rules",
            question="metagaming",
        )
        self.assertEqual(http.await_count, 2)  # nothing internal in this topic

    def test_prompt_has_no_live_or_internal_data(self):
        watch.observe(
            self.db,
            snapshot(self.t, ("SecretShip", "Tau-23")),
            self.t,
            CONFIG["routes"],
        )
        *_, http = self.answer(chat("fleet codeword"), chat("INSUFFICIENT"))
        sent = str(http.await_args_list)
        self.assertIn("Combined Fleet", sent)
        for word in ("SecretShip", "Mistral", READER):
            self.assertNotIn(word, sent)

    def test_context_isolation(self):
        core = self.make(env=LOCAL)
        first = "Combined Fleet alpha"

        def previous(**request):
            replies = [chat("fleet"), chat("INSUFFICIENT")]
            with patch.object(net, "request", AsyncMock(side_effect=replies)) as http:
                self.call(ask(question="Combined Fleet beta", **request), core)
            return first in str(http.await_args_list)

        def begin():
            core.desk.recent.clear()
            with patch.object(net, "request", AsyncMock(return_value=chat("fleet"))):
                self.call(ask(question=first), core)
            self.now += 20

        begin()
        self.assertTrue(previous())
        for other in (
            {"user": "8"},
            {"channel": "6"},
            {"topic": "rules"},
            {"roles": (READER, OFFICER)},
        ):
            with self.subTest(other=other):
                begin()
                self.assertFalse(previous(**other))
        begin()
        self.assertEqual(self.call(ask(roles=()), core)[0], "denied")
        self.assertEqual(core.desk.recent, {})  # revoked access clears the context
        begin()
        self.now += 300
        self.assertFalse(previous())

    def test_downgrade_clears_context_in_every_channel(self):
        self.call(ask(roles=(OFFICER,), channel="5"))
        self.call(ask(channel="6"))
        self.assertEqual([k[1] for k in self.core.desk.recent], ["6"])

    def test_topics_are_separate(self):
        found = archive.search(
            self.core.desk.archives, archive.SCOPES, "gn", "metagaming"
        )
        self.assertEqual(found, [])

    def test_cooldown_and_expiry(self):
        self.call(ask())
        self.assertEqual(self.call(ask())[0], "rate_limited")
        self.now += 301
        self.core.desk.purge()
        self.assertEqual(self.core.desk.recent, {})

    def test_provider_address(self):
        for url in (
            "http://ai.test/",
            "http://localhost.evil.test/",
            "http://127.0.0.1:1@evil.test/",
            "file:///etc/passwd",
        ):
            with self.subTest(url=url), self.assertRaises(SystemExit):
                self.make(env={"GN_AI_URL": url, "GN_MODEL": "m"})


class TestDarkStat(ServiceCase):
    def stat(self, reply, core=None):
        effect = {"side_effect": [reply]}
        with patch.object(net, "request", AsyncMock(**effect)):
            return self.call(ask("gn-stat", query="Malta"), core)

    def test_replies(self):
        found = [
            {"Name": f"Ship {n}", "Nickname": f"ship_{n}", "Entity": "Ship"}
            for n in range(38)
        ]
        body = lambda **data: net.Reply(200, json.dumps(data))
        for reply, code, words in (
            (
                body(Content=["entity: **Base**", "name: Malta"], Found=found[:1]),
                "ok",
                "name: Malta",
            ),
            (
                body(Content=["entity: **Shield**"], Found=found[:2]),
                "ok",
                "entity: Shield",
            ),
            (
                body(Content=["Multiple entities were found"], Found=found),
                "ok",
                "38 matches",
            ),
            (
                body(Content=["no matching names were found."], Found=None),
                "no_data",
                "No match",
            ),
            (body(Content=[], Found=None), "no_data", "No match"),
            (body(content=["entity: Base"]), "ok", "entity: Base"),
            (net.Reply(200, "<html>error</html>"), "unavailable", "No live data"),
            (net.Reply(200, "[]"), "unavailable", "No live data"),
            (net.Reply(502, ""), "unavailable", "No live data"),
            (TimeoutError(), "unavailable", "timed out"),
        ):
            with self.subTest(reply=reply):
                got, message, sources = self.stat(reply)
                self.assertEqual(got, code)
                self.assertIn(words, message)
                self.assertIn(sources[0], message)

    def test_rate_limit_pauses_requests(self):
        self.assertEqual(self.stat(net.Reply(429, "", "120"))[0], "rate_limited")
        self.now += 119
        with patch.object(net, "request", AsyncMock()) as http:
            self.assertEqual(
                self.call(ask("gn-stat", query="Malta"))[0], "rate_limited"
            )
        http.assert_not_awaited()
        self.now += 1
        self.assertEqual(self.stat(net.Reply(200, '{"Content":["x"]}'))[0], "ok")

    def test_long_reply_keeps_source(self):
        reply = net.Reply(200, json.dumps({"Content": ["entity: " + "word_ " * 3000]}))
        _, message, sources = self.stat(reply)
        self.assertIn("(shortened)", message)
        self.assertTrue(message.endswith(sources[0]))


class TestText(unittest.TestCase):
    def test_split_loses_nothing(self):
        lines = ["a" * 1899 + "\\*" + "b" * 2500, "", "word " * 900, "end"]
        parts = text.split(lines)
        self.assertTrue(all(len(p) <= text.LIMIT for p in parts))
        self.assertEqual(
            "".join("".join(parts).split()), "".join("".join(lines).split())
        )
        self.assertFalse(any(p.endswith("\\") for p in parts))

    def test_escape(self):
        self.assertEqual(text.escape("[a](b) <@1>"), "\\[a\\](b) \\<@1\\>")
        self.assertNotIn("@everyone", text.escape("@everyone https://x.test/@everyone"))
        self.assertEqual(text.escape("https://x.test/a_b"), "https://x.test/a_b")


class TestNet(unittest.TestCase):
    def test_limits(self):
        async def big(_):
            return web.Response(body=b"x" * 2000)

        async def moved(_):
            raise web.HTTPFound("/big")

        async def refused(_):
            return web.Response(status=403, body=b"x" * 2000)

        async def slow(_):
            await asyncio.sleep(5)

        async def scenario():
            app = web.Application()
            app.router.add_get("/big", big)
            app.router.add_get("/moved", moved)
            app.router.add_get("/slow", slow)
            app.router.add_get("/refused", refused)
            async with TestServer(app) as server:
                self.assertEqual(
                    (await net.request("GET", server.make_url("/moved"))).status, 302
                )
                with patch.object(net, "LIMIT", 1000), self.assertRaises(ValueError):
                    await net.request("GET", server.make_url("/big"))
                with patch.object(net, "LIMIT", 1000):
                    reply = await net.request("GET", server.make_url("/refused"))
                    self.assertEqual(reply.status, 403)
                with self.assertRaises(TimeoutError):
                    await net.request("GET", server.make_url("/slow"), timeout=0.1)

        asyncio.run(scenario())


class FakeHTTP:
    """Discord command storage that fills in defaults the way the API does."""

    def __init__(self, glob=(), guild=(), elsewhere=()):
        self.store = {"global": list(glob), "guild": list(guild)}
        self.elsewhere = list(elsewhere)
        self.writes = 0

    async def get_guilds(self, limit, after=None, with_counts=True):
        return [] if after else [{"id": "1"}, {"id": "2"}]

    async def get_global_commands(self, app):
        return self.store["global"]

    async def get_guild_commands(self, app, guild):
        return list(self.store["guild"] if str(guild) == "1" else self.elsewhere)

    async def upsert_guild_command(self, app, guild, payload):
        self.writes += 1
        rows = self.store["guild"]
        rows[:] = [c for c in rows if (c["type"], c["name"]) != (1, payload["name"])]
        options = [
            {k: v for k, v in o.items() if v is not False}
            for o in payload.get("options", [])
        ]
        rows.append(
            {
                **payload,
                "id": f"id-{payload['name']}",
                "options": options,
                "nsfw": False,
                "default_member_permissions": None,
            }
        )
        return rows[-1]

    async def delete_guild_command(self, app, guild, command):
        self.store["guild"] = [c for c in self.store["guild"] if c["id"] != command]


class TestCommands(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = Path(folder.name) / "owned.json"

    def register(self, http, **flags):
        return asyncio.run(commands.register(http, 9, 1, self.ledger, **flags))

    def remove(self, http):
        return asyncio.run(commands.remove(http, 9, 1, self.ledger))

    def test_register_is_idempotent_and_removal_is_exact(self):
        http = FakeHTTP([DARKBOT], [DARKBOT, MENU])
        self.assertEqual(set(self.register(http, shared=True)), commands.NAMES)
        self.assertEqual(self.register(http, shared=True), [])
        self.assertEqual(http.writes, 4)
        self.assertEqual(len(http.store["guild"]), 6)
        self.remove(http)
        self.assertEqual(http.store["guild"], [DARKBOT, MENU])
        self.assertEqual(http.store["global"], [DARKBOT])

    def test_changed_command_is_updated(self):
        http = FakeHTTP()
        self.register(http)
        http.store["guild"][0]["description"] = "old"
        self.assertEqual(len(self.register(http)), 1)

    def test_same_name_from_another_owner_is_untouched(self):
        other = {**DARKBOT, "name": "gn-ask"}
        http = FakeHTTP((), [other])
        for flags in ({}, {"shared": True}):
            with self.assertRaises(commands.Conflict):
                self.register(http, **flags)
        self.assertEqual(self.remove(http), [])
        self.assertEqual((http.writes, http.store["guild"]), (0, [other]))
        self.assertEqual(set(self.register(http, adopt=True)), commands.NAMES)
        self.assertEqual(set(self.remove(http)), commands.NAMES)

    def test_identical_command_needs_adoption(self):
        same = [{**c, "id": f"x{n}"} for n, c in enumerate(commands.MANIFEST)]
        http = FakeHTTP((), same)
        with self.assertRaises(commands.Conflict):
            self.register(http)
        self.assertEqual(self.remove(http), [])
        self.assertEqual(self.register(http, adopt=True), [])
        self.assertEqual(set(self.remove(http)), commands.NAMES)

    def test_standalone_refuses_a_shared_application(self):
        for http in (
            FakeHTTP([DARKBOT]),
            FakeHTTP((), [DARKBOT]),
            FakeHTTP((), (), [DARKBOT]),
        ):
            with self.assertRaises(commands.Conflict):
                self.register(http)
            self.assertEqual(http.writes, 0)


class TestStandalone(ServiceCase):
    def interaction(self, client, name="gn-ask", roles=(READER,)):
        role = {
            "permissions": "0",
            "color": 0,
            "colors": {"primary_color": 0},
            "hoist": False,
            "managed": False,
            "mentionable": False,
            "flags": 0,
            "position": 0,
        }
        state = client._connection
        state.user = S(
            id=9,
            _to_minimal_user_json=lambda: {
                "id": "9",
                "username": "bot",
                "discriminator": "0",
                "avatar": None,
            },
        )
        if state.intents.guilds:  # Discord sends guild data only with this intent
            state._add_guild_from_data(
                {
                    "id": "1",
                    "name": "g",
                    "roles": [
                        {**role, "id": "1", "name": "@everyone"},
                        {**role, "id": READER, "name": "reader"},
                    ],
                }
            )
        options = [
            {"name": "topic", "type": 3, "value": "gn"},
            {"name": "question", "type": 3, "value": "Combined Fleet"},
        ]
        i = discord.Interaction(
            state=state,
            data={
                "id": "100",
                "type": 2,
                "token": "t",
                "version": 1,
                "application_id": "9",
                "guild_id": "1",
                "attachment_size_limit": 1,
                "channel": {"id": "5", "type": 0, "name": "c", "position": 0},
                "data": {"id": "8", "name": name, "type": 1, "options": options},
                "member": {
                    "user": {
                        "id": "7",
                        "username": "u",
                        "discriminator": "0",
                        "avatar": None,
                    },
                    "roles": list(roles),
                    "joined_at": None,
                    "deaf": False,
                    "mute": False,
                    "flags": 0,
                    "permissions": "0",
                },
            },
        )
        return i

    def run_bot(self, scenario):
        async def main():
            async with run.Bot(self.core) as bot:
                await scenario(bot)

        asyncio.run(main())

    def test_interaction_becomes_a_valid_request(self):
        async def scenario(bot):
            req = run.request(self.interaction(bot))
            self.assertIn(READER, req["role_ids"])
            self.assertEqual((await self.core.handle(req))["code"], "ok")
            self.now += 60
            req = run.request(self.interaction(bot, roles=()))
            self.assertEqual((await self.core.handle(req))["code"], "denied")

        self.run_bot(scenario)

    def test_reply_is_private_and_silent(self):
        reply = {"messages": ["one", "two"]}

        async def scenario(bot):
            def fake(name):
                return S(
                    id=1,
                    type=discord.InteractionType.application_command,
                    data={"name": name},
                    guild_id=1,
                    channel_id=5,
                    user=S(id=7, roles=[]),
                    response=S(defer=AsyncMock()),
                    followup=S(send=AsyncMock()),
                    edit_original_response=AsyncMock(),
                )

            i, other = fake("gn-border"), fake("darkbot")
            with patch.object(self.core, "handle", AsyncMock(return_value=reply)):
                await bot.on_interaction(i)
                await bot.on_interaction(other)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            i.edit_original_response.assert_awaited_once_with(
                content="one", allowed_mentions=run.SILENT
            )
            i.followup.send.assert_awaited_once_with(
                "two", ephemeral=True, allowed_mentions=run.SILENT
            )
            self.assertEqual(run.SILENT.to_dict(), {"parse": []})
            other.response.defer.assert_not_awaited()

        self.run_bot(scenario)


class TestBridge(unittest.TestCase):
    """The parent's side of the contract, over real pipes."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        write_docs(self.root / "local/docs")
        self.config = self.root / "local/config.json"
        self.config.write_text(json.dumps(CONFIG))

    def start(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GN_")}
        child = subprocess.Popen(
            [sys.executable, str(HERE / "bridge.py")],
            cwd=self.root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def stop():
            child.kill()
            child.communicate()

        self.addCleanup(stop)
        return child

    @staticmethod
    def exchange(child, *lines):
        out, err = child.communicate(b"".join(line + b"\n" for line in lines), 30)
        return [json.loads(row) for row in out.splitlines()], err

    def test_round_trip(self):
        req = ask(question="Флот Combined Fleet")
        child = self.start()
        replies, _ = self.exchange(
            child,
            json.dumps({**req, "request_id": "a"}).encode(),
            json.dumps({**ask("gn-border"), "request_id": "b"}).encode(),
            b"not json",
            b"[" * 60000,
            b"x" * 200000,
            json.dumps(
                {**ask("gn-border", roles=(BORDER,)), "request_id": "c"}
            ).encode(),
        )
        self.assertEqual(child.returncode, 0)
        self.assertEqual(replies[0], {"ready": True, "protocol": 1})
        codes = {r["request_id"]: r["code"] for r in replies[1:]}
        self.assertEqual(
            codes, {"a": "ok", "b": "denied", "c": "unavailable", None: "bad_request"}
        )
        self.assertEqual(len(replies), 7)
        self.assertEqual(set(replies[1]), {"request_id", "code", "messages", "sources"})

    def test_reply_size_is_bounded(self):
        core = S(
            run=AsyncMock(),
            handle=AsyncMock(
                return_value={
                    "request_id": "r1",
                    "code": "ok",
                    "messages": ["x" * bridge.REPLY_LIMIT],
                    "sources": [],
                }
            ),
        )
        out = io.BytesIO()
        asyncio.run(bridge.serve(core, io.BytesIO(b"{}\n"), out))
        reply = json.loads(out.getvalue().splitlines()[1])
        self.assertEqual((reply["request_id"], reply["code"]), ("r1", "internal"))

    def test_blocked_module_ends_with_its_parent(self):
        code = (
            "import asyncio, io, time, bridge\n"
            "bridge.GRACE = 0.2\n"
            "class Core:\n"
            "    async def run(self):\n"
            "        await asyncio.sleep(0.1)\n"
            "        time.sleep(60)\n"
            "asyncio.run(bridge.serve(Core(), io.BytesIO(), io.BytesIO()))\n"
        )
        child = subprocess.run(
            [sys.executable, "-c", code], cwd=HERE, check=False, timeout=30
        )
        self.assertIn(child.returncode, (0, 1))

    def test_two_processes_and_restart(self):
        first, second = self.start(), self.start()
        for child in (first, second):
            self.assertTrue(json.loads(child.stdout.readline())["ready"])
        first.kill()
        first.wait()
        for child in (second, self.start()):
            replies, _ = self.exchange(child, json.dumps(ask()).encode())
            self.assertEqual(replies[-1]["code"], "ok")

    def test_bad_configuration_ends_the_child(self):
        self.config.write_text("{}")
        child = self.start()
        replies, err = self.exchange(child)
        self.assertEqual((replies, child.returncode), ([], 1))
        self.assertIn(b"missing 'guild'", err)

    def test_bridge_does_not_import_discord(self):
        code = "import bridge, sys; sys.exit('discord' in sys.modules)"
        self.assertEqual(
            subprocess.run(
                [sys.executable, "-c", code], cwd=HERE, check=False
            ).returncode,
            0,
        )


if __name__ == "__main__":
    unittest.main()
