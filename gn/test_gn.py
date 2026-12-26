import asyncio
import datetime as dt
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import AsyncMock, patch

import feed
import net
import poll
import registry
import watch

ROUTES = [["Tau-23", "Languedoc"]]
HEAD = "<tr><td>HOLDER</td><td>AFFILIATION</td><td>AREA</td><td>VALIDITY</td></tr>"


def page(*rows, other=""):
    body = "".join(
        f"<tr><td>{name}</td><td>FL</td><td>{area}</td><td>{dates}</td></tr>"
        for name, area, dates in rows
    )
    return (
        f'<html><div id="pid_2411988"><table>{other}</table>'
        f"<table>{HEAD}{body}</table></div></html>"
    )


def permits(*rows, **extra):
    keys = ("name", "from", "until")
    return json.dumps(
        {"complete": True, "permits": [dict(zip(keys, r)) for r in rows], **extra}
    )


def snapshot(t, *players):
    return {
        "Timestamp": dt.datetime.fromtimestamp(t, dt.UTC).isoformat(),
        "Players": [dict(zip(("Name", "System", "Time Active"), p)) for p in players],
    }


class WatchCase(unittest.TestCase):
    def setUp(self):
        self.db = watch.connect(":memory:")
        self.addCleanup(lambda: self.db.close())
        self.t = watch.epoch("2026-12-22T12:00:00Z")
        self.reg = permits(("TAG-", "2026-12-01", "2027-01-01"))
        watch.sync(self.db, self.reg, self.t - 10, ["TAG-"])

    def feed(self, system, delta=0, name="Example", active=None):
        players = [] if not system else [(name, system, active)[: 3 if active else 2]]
        t = self.t + delta
        return watch.observe(self.db, snapshot(t, *players), t, ROUTES)

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]

    def status(self, name, day):
        t = watch.epoch(day)
        return watch.status(self.db, name.casefold(), t, self.t)


class TestCrossings(WatchCase):
    def test_retention(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 60)
        self.feed(None, 120)
        with self.assertRaises(ValueError):
            watch.sync(self.db, "{}", self.t + 130)
        self.assertEqual(self.count(), 1)
        watch.sync(self.db, self.reg, self.t + 140)
        self.assertEqual(self.count(), 0)

    def test_gap_boundary(self):
        for gap, expected in ((150, 1), (151, 0)):
            with self.subTest(gap=gap):
                self.setUp()
                self.feed("Tau-23")
                self.feed("Languedoc", gap)
                self.assertEqual(self.count(), expected)

    def test_disconnect(self):
        self.feed("Tau-23")
        self.feed(None, 60)
        self.feed("Languedoc", 120)
        self.assertEqual(self.count(), 0)

    def test_unknown_system(self):
        for first in ("Unknown", None, ""):
            with self.subTest(first=first):
                self.setUp()
                t = self.t
                watch.observe(self.db, snapshot(t, ("Example", first)), t, ROUTES)
                self.feed("Languedoc", 60)
                self.assertEqual(self.count(), 0)

    def test_reverse_and_repeat(self):
        self.feed("Languedoc")
        self.feed("Tau-23", 60)
        self.assertEqual(self.count(), 0)
        self.feed("Languedoc", 120)
        self.assertFalse(self.feed("Languedoc", 120))
        self.feed("Languedoc", 180)
        self.assertEqual(self.count(), 1)

    def test_stale_snapshot(self):
        self.feed("Tau-23")
        late = snapshot(self.t + 60, ("Example", "Languedoc"))
        with self.assertRaises(watch.Stale):
            watch.observe(self.db, late, self.t + 241, ROUTES)
        self.assertEqual(self.count(), 0)
        watch.observe(self.db, late, self.t + 240, ROUTES)
        self.assertEqual(self.count(), 1)

    def test_session_reset(self):
        for before, after, expected in (
            ("2:10", "2:11", 1),
            ("2:10", "0:01", 0),
            ("2h10", "1m", 0),
            ("0:01:50", "0:01:05", 0),
            ("1m 50s", "30s", 0),
            ("1m50s", "1m05s", 0),
            ("2h10", "2h05", 0),
            ("30s", "1m 30s", 1),
            ("9h 59m", "10h 0m", 1),
            ("n/a", "0:01", 1),
        ):
            with self.subTest(before=before, after=after):
                self.setUp()
                self.feed("Tau-23", active=before)
                self.feed("Languedoc", 60, active=after)
                self.assertEqual(self.count(), expected)

    def test_broken_snapshot_rolls_back(self):
        self.feed("Tau-23")
        twice = snapshot(self.t + 60, ("Example", "Languedoc"), ("EXAMPLE", "Tau-23"))
        with self.assertRaises(ValueError):
            watch.observe(self.db, twice, self.t + 60, ROUTES)
        self.feed("Languedoc", 90)
        self.assertEqual(self.count(), 1)

    def test_one_line_per_ship(self):
        for n, system in enumerate(("Tau-23", "Languedoc") * 2):
            self.feed(system, n * 60)
        code, lines = watch.border(self.db, self.t + 180)
        self.assertEqual((code, len(lines)), ("ok", 2))
        self.assertIn(f"<t:{self.t + 60}:f>", lines[1])
        self.assertIn(
            "Possible entry • no matching permit in registry", lines[1].split(" → ")[1]
        )

    def test_border_reports_missing_feed(self):
        self.assertEqual(watch.border(self.db, self.t)[0], "unavailable")
        self.feed("Tau-23")
        self.assertEqual(watch.border(self.db, self.t)[0], "no_data")


class TestSync(WatchCase):
    def test_order_does_not_depend_on_arrival(self):
        # Registry read as of t+90, crossings at t+60 and t+180.
        def early():
            self.feed("Tau-23")
            self.feed("Languedoc", 60)

        def late():
            self.feed("Tau-23", 120)
            self.feed("Languedoc", 180)

        def sync():
            watch.sync(self.db, self.reg, self.t + 90, ["TAG-"])

        for steps in ((early, sync, late), (early, late, sync), (sync, early, late)):
            with self.subTest(steps=[s.__name__ for s in steps]):
                self.setUp()
                for step in steps:
                    step()
                rows = self.db.execute("SELECT t FROM pending").fetchall()
                self.assertEqual(rows, [(self.t + 180,)])

    def test_changed_registry_does_not_depend_on_arrival(self):
        # The registry as of t+30 changes the permit of a ship crossing at t+60.
        held = permits(("Example", "2026-12-01", "2027-01-01"))
        for before, after, expected in (
            (held, permits(), "NO RECORD"),
            (permits(), held, None),
        ):
            for sync_first in (True, False):
                with self.subTest(expected=expected, sync_first=sync_first):
                    self.setUp()
                    watch.sync(self.db, before, self.t)
                    self.feed("Tau-23", 20)
                    if sync_first:
                        watch.sync(self.db, after, self.t + 30)
                    self.feed("Languedoc", 60)
                    if not sync_first:
                        watch.sync(self.db, after, self.t + 30)
                    rows = self.db.execute("SELECT t,status FROM pending").fetchall()
                    self.assertEqual(
                        rows, [(self.t + 60, expected)] if expected else []
                    )

    def test_previous_release_reads_the_current_permit(self):
        rows = (
            ("Ship", "2026-10-01", "2026-11-01"),
            ("Ship", "2027-02-01", "2027-03-01"),
            ("Ship", "2026-12-01", "2027-01-01"),
        )
        watch.sync(self.db, permits(*rows), self.t)
        start, end = self.db.execute(
            "SELECT start,end FROM permit WHERE id=?", ("ship",)
        ).fetchone()
        self.assertTrue(start <= self.t < end)

    def test_older_registry_is_ignored(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 60)
        for asof in (self.t - 10, self.t - 100):
            other = permits(("Example", "2026-12-01", "2027-01-01"))
            self.assertFalse(watch.sync(self.db, other, asof))
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.status("Example", "2026-12-22"), "NO RECORD")

    def test_failure_inside_sync_rolls_back(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 60)
        self.db.execute(
            "CREATE TRIGGER fail BEFORE DELETE ON pending "
            "BEGIN SELECT RAISE(ABORT,'disk'); END"
        )
        with self.assertRaises(sqlite3.Error):
            watch.sync(self.db, permits(), self.t + 90)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.status("TAG-a", "2026-12-22"), "VALID")
        self.assertEqual(watch.stamp(self.db, "sync"), self.t - 10)

    def test_restart(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "test.db"
            self.db.close()
            self.db = watch.connect(file)
            self.feed("Tau-23")
            self.feed("Languedoc", 60)
            self.db.close()
            self.db = watch.connect(file)
            self.assertEqual(self.count(), 1)
            watch.sync(self.db, self.reg, self.t + 90)
            self.assertEqual(self.count(), 0)
            self.db.close()

    def test_migration_keeps_journal(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "old.db"
            old = sqlite3.connect(file)
            old.executescript(f"""
            CREATE TABLE meta(k TEXT PRIMARY KEY, t INTEGER);
            CREATE TABLE live(id TEXT PRIMARY KEY,name TEXT,system TEXT);
            CREATE TABLE pending(id TEXT PRIMARY KEY,name TEXT,t INTEGER,route TEXT,status TEXT);
            CREATE TABLE permit(id TEXT PRIMARY KEY,start INTEGER,end INTEGER);
            INSERT INTO meta VALUES('sync',{self.t - 10}),('online',{self.t});
            INSERT INTO pending VALUES('a','A',{self.t},'Tau-23 → Languedoc','NO RECORD');
            INSERT INTO permit VALUES('b',{self.t - 9},{self.t + 9});
            """)
            old.close()
            for _ in range(2):
                db = watch.connect(file)
                self.assertIn("A • ", watch.border(db, self.t)[1][1])
                self.assertEqual(watch.status(db, "b", self.t, self.t), "VALID")
                # The statements of the previous release still run after a rollback.
                db.execute(
                    "INSERT OR IGNORE INTO pending VALUES('a','A',1,'r','EXPIRED')"
                )
                db.execute("DELETE FROM pending WHERE t=1")
                db.close()


class TestPermits(WatchCase):
    def test_prefix(self):
        self.feed("Tau-23", 0, "TAG-A")
        self.feed("Languedoc", 60, "TAG-A")
        self.assertEqual(self.count(), 0)
        code, lines = watch.online(self.db, self.t + 60, ["Languedoc"])
        self.assertEqual((code, lines[2]), ("ok", "TAG-A • Languedoc • VALID"))
        self.assertEqual(self.status("xxTAG-a", "2026-12-22"), "NO RECORD")

    def test_prefix_needs_configuration(self):
        watch.sync(self.db, self.reg, self.t, [])
        self.assertEqual(self.status("TAG-A", "2026-12-22"), "NO RECORD")
        self.assertEqual(self.status("tag-", "2026-12-22"), "VALID")

    def test_dates(self):
        self.assertEqual(self.status("tag-a", "2027-01-01"), "EXPIRED")
        self.assertEqual(self.status("tag-a", "2026-12-31T23:59:59"), "VALID")
        self.assertEqual(self.status("tag-a", "2026-11-30"), "NOT YET VALID")
        self.assertEqual(
            watch.status(self.db, "tag-a", self.t, self.t + 90000), "REGISTER UNKNOWN"
        )

    def test_renewal(self):
        rows = (
            ("Ship", "2026-10-01", "2026-11-01"),
            ("Ship", "2026-12-01", "2027-01-01"),
        )
        watch.sync(self.db, permits(*rows), self.t)
        self.assertEqual(self.status("Ship", "2026-10-15"), "VALID")
        self.assertEqual(self.status("Ship", "2026-11-15"), "NOT YET VALID")
        self.assertEqual(self.status("Ship", "2026-12-15"), "VALID")

    def test_unknown_registry_is_not_called_a_missing_permit(self):
        db = watch.connect(":memory:")
        self.addCleanup(db.close)
        for delta, system in ((0, "Tau-23"), (60, "Languedoc")):
            t = self.t + delta
            watch.observe(db, snapshot(t, ("Example", system)), t, ROUTES)
        line = watch.border(db, self.t + 60)[1][1]
        self.assertIn("registry status unknown", line)
        self.assertNotIn("no matching permit", line)

    def test_empty_area_differs_from_missing_feed(self):
        self.feed("Tau-23")
        self.assertEqual(
            watch.online(self.db, self.t + 180, ["Burgundy"])[0], "no_data"
        )
        code, lines = watch.online(self.db, self.t + 181, ["Tau-23"])
        self.assertEqual(code, "unavailable")
        self.assertIn("stale", lines[1])
        self.assertNotIn("Example", " ".join(lines))


class TestParsing(unittest.TestCase):
    def until(self, dates):
        data = registry.parse(page(("Test", "Languedoc Permit", dates)), 1274)
        permit = json.loads(data)["permits"][0]
        return permit["from"][:10], permit["until"][:10]

    def test_registry_dates(self):
        self.assertEqual(
            self.until("01/01/752 - 02/01/752"), ("2026-01-01", "2026-01-03")
        )
        self.assertEqual(
            self.until("30/12/752 - 31/12/752"), ("2026-12-30", "2027-01-01")
        )
        self.assertEqual(
            self.until("28/02/754 - 29/02/754"), ("2028-02-28", "2028-03-01")
        )
        with self.assertRaises(ValueError):
            self.until("28/02/752 - 29/02/752")  # 2026 has no such day

    def test_registry_rejects_other_pages(self):
        good = page(("Test", "Languedoc Permit", "01/01/752 - 02/01/752"))
        for text in (
            "<html>login</html>",
            good.replace("</html>", ""),
            good.replace("AREA", "ZONE"),
            page(),
            page(("Test", "Languedoc Permit", "soon")),
        ):
            with self.subTest(text=text[:40]), self.assertRaises(ValueError):
                registry.parse(text, 1274)

    def test_registry_skips_other_tables_and_areas(self):
        cargo = (
            "<tr><td>Cargo</td><td>FL</td><td>Languedoc Permit</td>"
            "<td>01/01/752 - 31/12/752</td></tr>"
        )
        text = page(
            ("Test", "Languedoc Permit", "01/01/752 - 02/01/752"),
            ("Module", "Modular Installation", "01/01/752 - 31/12/752"),
            other=cargo,
        )
        names = [p["name"] for p in json.loads(registry.parse(text, 1274))["permits"]]
        self.assertEqual(names, ["Test"])

    def test_forum(self):
        data = {"timestamp": "2026-12-22T16:45:01", "players": []}
        html = (
            "<script>var json_data = JSON.parse("
            + json.dumps(json.dumps(data))
            + ');</script><table id="player_table"></table>'
        )
        self.assertEqual(feed.decode(html), data)
        with self.assertRaises(ValueError):
            feed.decode("<html>login</html>")


class TestPoller(WatchCase):
    def setUp(self):
        super().setUp()
        self.now = self.t
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def poller(self, **env):
        cfg = {"routes": ROUTES, "ags_offset": 1274, "prefixes": ["TAG-"]}
        return poll.Poller(self.db, cfg, env, lambda: self.now)

    def file(self, name, text, mtime):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return str(path)

    def cross(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 60)
        self.now = self.t + 100

    def test_collected_registry(self):
        self.cross()
        old = self.file(
            "r.json",
            json.dumps({**json.loads(self.reg), "fetched_at": self.t - 10}),
            self.t + 90,
        )
        poller = self.poller(GN_REGISTER=old)
        asyncio.run(poller.registry())
        self.assertEqual(self.count(), 1)  # new file date, old content
        self.file(
            "r.json",
            json.dumps({**json.loads(self.reg), "fetched_at": self.t + 80}),
            self.t + 90,
        )
        asyncio.run(poller.registry())
        self.assertEqual(self.count(), 0)  # same holders, newer read

    def test_collected_version_wins_over_file_date(self):
        self.cross()
        text = json.dumps({**json.loads(self.reg), "fetched_at": self.t + 80})
        poller = self.poller(GN_REGISTER=self.file("r.json", text, self.t - 500))
        asyncio.run(poller.registry())
        self.assertEqual(self.count(), 0)

    def test_refusal_covers_the_whole_site(self):
        self.now = self.t + 7200
        poller = self.poller(
            GN_ONLINE="https://forum.test/online", GN_REGISTER="https://forum.test/reg"
        )

        with (
            patch.object(
                net, "request", AsyncMock(return_value=net.Reply(403, ""))
            ) as get,
            redirect_stderr(io.StringIO()),
        ):
            asyncio.run(asyncio.wait_for(poller.run(), 5))
        self.assertEqual(get.await_count, 1)
        self.assertEqual(set(poller.notes), {"online", "registry"})

    def test_exported_registry(self):
        html = page(("Test", "Languedoc Permit", "01/01/752 - 31/12/752"))
        poller = self.poller(GN_REGISTER=self.file("r.htm", html, self.t - 5))
        asyncio.run(poller.registry())
        self.assertEqual(self.status("Test", "2026-12-22"), "VALID")
        self.cross()
        for text in (html, "<html>login</html>", html.replace("31/12", "31/13")):
            self.file("r.htm", text, self.t + 90)
            try:
                asyncio.run(poller.registry())
            except ValueError:
                pass
            self.assertEqual(self.count(), 1)
            self.assertEqual(self.status("Test", "2026-12-22"), "VALID")
        self.file("r.htm", html + "<!-- saved again -->", self.t + 90)
        asyncio.run(poller.registry())
        self.assertEqual(self.count(), 0)

    def test_refusal_stops_requests(self):
        for kind, variable in (("online", "GN_ONLINE"), ("registry", "GN_REGISTER")):
            for reply in (
                net.Reply(403, ""),
                net.Reply(302, ""),
                net.Reply(429, ""),
                net.Reply(200, "<html>login</html>"),
            ):
                with self.subTest(kind=kind, reply=reply):
                    self.setUp()
                    self.cross()
                    self.now += 3600
                    poller = self.poller(**{variable: "https://forum.test/"})
                    with (
                        patch.object(
                            net, "request", AsyncMock(return_value=reply)
                        ) as get,
                        redirect_stderr(io.StringIO()),
                    ):
                        asyncio.run(asyncio.wait_for(poller.run(), 5))
                    self.assertEqual(get.await_count, 1)
                    self.assertIn("polling stopped", poller.notes[kind])
                    self.assertEqual(self.count(), 1)

    def test_outage_keeps_schedule(self):
        poller = self.poller(GN_ONLINE="https://forum.test/")
        good = net.Reply(200, json.dumps(snapshot(self.t, ("Example", "Tau-23"))))
        request = AsyncMock(side_effect=[net.Reply(503, ""), TimeoutError(), good])

        async def tick(_):
            self.now += 60
            if request.await_count == 3:
                raise asyncio.CancelledError

        with (
            patch.object(net, "request", request),
            patch.object(poll.asyncio, "sleep", tick),
            redirect_stderr(io.StringIO()) as log,
            self.assertRaises(asyncio.CancelledError),
        ):
            asyncio.run(poller.loop("online", poller.online, 60))
        self.assertEqual(poller.notes, {})
        self.assertIn("online update failing", log.getvalue())
        self.assertEqual(watch.stamp(self.db, "online"), self.t)

    def test_players_api(self):
        # The format Darkbot reads: lower case keys and time in game like 1h50 or 58m.
        def reply(t, system, played):
            player = {
                "time": played,
                "name": "Example",
                "system": system,
                "region": "Border Worlds",
            }
            stamp = dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S")
            data = {"error": None, "players": [player], "timestamp": stamp}
            return net.Reply(200, json.dumps(data))

        for played, expected in (("1h00", 1), ("1m", 0)):
            with self.subTest(played=played):
                self.setUp()
                poller = self.poller(GN_ONLINE="http://api.test/players?key=x")
                replies = [
                    reply(self.t, "Tau-23", "59m"),
                    reply(self.t + 60, "Languedoc", played),
                ]
                with patch.object(net, "request", AsyncMock(side_effect=replies)):
                    asyncio.run(poller.online())
                    self.now += 60
                    asyncio.run(poller.online())
                self.assertEqual(self.count(), expected)

    def test_restart_respects_interval(self):
        poller = self.poller(GN_REGISTER="https://forum.test/")
        with patch.object(net, "request", AsyncMock()) as get:
            self.assertIs(asyncio.run(poller.registry()), False)
        get.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
