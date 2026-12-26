import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import archive
import registry
import run
import watch


class TestGN(unittest.TestCase):
    def setUp(self):
        self.db = watch.connect(":memory:")
        self.addCleanup(self.db.close)
        self.t = watch.epoch("2026-12-22T12:00:00Z")
        self.reg = json.dumps(
            {
                "complete": True,
                "permits": [
                    {"name": "TAG-", "from": "2026-12-01", "until": "2027-01-01"}
                ],
            }
        )
        watch.sync(self.db, self.reg, self.t - 10, ["TAG-"])

    def feed(self, s, delta=0, name="Example"):
        tick = self.t + delta
        p = [] if not s else [{"Name": name, "System": s}]
        watch.observe(
            self.db,
            {
                "Timestamp": dt.datetime.fromtimestamp(tick, dt.UTC).isoformat(),
                "Players": p,
            },
            tick,
            [["Tau-23", "Languedoc"]],
        )

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]

    def test_retention(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 60)
        self.feed(None, 120)
        with self.assertRaises(ValueError):
            watch.sync(self.db, "{}", self.t + 130)
        self.assertEqual(self.count(), 1)
        watch.sync(self.db, self.reg, self.t + 140)
        self.assertEqual(self.count(), 0)

    def test_prefix(self):
        self.feed("Tau-23", 0, "TAG-A")
        self.feed("Languedoc", 60, "TAG-A")
        self.assertEqual(self.count(), 0)
        self.assertIn("VALID", watch.report(self.db, self.t + 60, ["Languedoc"])[1])
        self.assertEqual(
            watch.status(self.db, "xxTAG-a".lower(), self.t, self.t), "NO RECORD"
        )

    def test_gap(self):
        self.feed("Tau-23")
        self.feed("Languedoc", 190)
        self.assertEqual(self.count(), 0)

    def test_disconnect(self):
        self.feed("Tau-23")
        self.feed(None, 60)
        self.feed("Languedoc", 120)
        self.assertEqual(self.count(), 0)

    def test_unknown(self):
        self.feed("Unknown")
        self.feed("Languedoc", 60)
        self.assertEqual(self.count(), 0)
        self.assertIn("stale", watch.report(self.db, self.t + 300, ["Languedoc"])[1])

    def test_dates(self):
        self.assertEqual(
            watch.status(self.db, "tag-a", watch.epoch("2027-01-01"), self.t), "EXPIRED"
        )
        self.assertEqual(
            watch.status(self.db, "tag-a", self.t, self.t + 90000), "REGISTER UNKNOWN"
        )

    def test_topics(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "rules"
            folder.mkdir()
            (folder / "rules.md").write_text("Metagaming is forbidden.")
            db = archive.index(root)
            self.assertTrue(archive.search(db, "rules", "metagaming"))
            self.assertFalse(archive.search(db, "gn", "metagaming"))
            db.close()

    def test_darkstat(self):
        self.assertEqual(run.details({"Content": ["A", "B"]}), "A B")
        self.assertIn("No details", run.details({"Content": []}))

    def test_registry(self):
        with self.assertRaises(ValueError):
            registry.parse("<html>login</html>", 1274)
        head = (
            "<tr><td>HOLDER</td><td>AFFILIATION</td><td>AREA</td><td>VALIDITY</td></tr>"
        )
        row = "<tr><td>Test</td><td>FL</td><td>Languedoc Permit</td><td>01/01/752 - 02/01/752</td></tr>"
        data = registry.parse(
            f'<html><div id="pid_2411988"><table></table><table>{head}{row}</table></div></html>',
            1274,
        )
        self.assertEqual(json.loads(data)["permits"][0]["until"][:10], "2026-01-03")

    def test_restart(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "test.db"
            self.db = watch.connect(file)
            self.feed("Tau-23")
            self.feed("Languedoc", 60)
            self.db.close()
            self.db = watch.connect(file)
            self.assertEqual(self.count(), 1)
            self.db.close()

    def test_forum(self):
        import feed

        data = {"timestamp": "2026-12-22T16:45:01", "players": []}
        html = (
            "<script>var json_data = JSON.parse("
            + json.dumps(json.dumps(data))
            + ');</script><table id="player_table"></table>'
        )
        self.assertEqual(feed.decode(html), data)
        with self.assertRaises(ValueError):
            feed.decode("<html>login</html>")

    def test_authorization(self):
        from types import SimpleNamespace as S
        from unittest.mock import patch

        with (
            patch.object(run, "guild", S(id=1)),
            patch.object(run, "cfg", {"border_roles": ["4"], "archive_roles": ["3"]}),
        ):
            i = S(guild_id=1, user=S(roles=[S(id=3)]))
            self.assertTrue(run.authorized(i, False))
            self.assertFalse(run.authorized(i, True))
            i.guild_id = 2
            self.assertFalse(run.authorized(i, False))
