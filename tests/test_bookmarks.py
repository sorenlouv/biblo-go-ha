"""Offline persistence checks with synthetic work and edition identifiers."""

from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from bookmarks import Bookmarks

WORK = "work-of:123456-basis:012345"
EDITION = "987654-basis:012345"
POINT = {"position": 7890.125, "duration": 12000.75}


class BookmarkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "bookmarks.sqlite3"
        self.store = Bookmarks(self.path)

    def test_restart_days_later(self):
        self.assertIsNone(self.store.load(WORK, EDITION))
        self.assertIsNone(self.store.age(WORK, EDITION))
        self.assertFalse(self.path.exists())
        with patch("bookmarks.time.time", return_value=1700000000) as now:
            self.assertTrue(self.store.save(WORK, EDITION, POINT))
            now.return_value += 6 * 86400
            restarted = Bookmarks(self.path)
            self.assertEqual(restarted.age(WORK, EDITION), 6 * 86400)
            self.assertEqual(restarted.load(WORK, EDITION), POINT)
            earlier = dict(POINT, position=90)
            self.assertTrue(restarted.save(WORK, EDITION, earlier))
            self.assertEqual(self.store.age(WORK, EDITION), 0)
            self.assertEqual(self.store.load(WORK, EDITION), earlier)

    def test_distinct_works_editions_and_clear(self):
        pairs = [(WORK, EDITION), (WORK, None), (WORK, EDITION + "2"), (WORK + "2", EDITION)]
        for index, pair in enumerate(pairs):
            self.assertTrue(self.store.save(*pair, dict(POINT, position=index)))
        for index, pair in enumerate(pairs):
            self.assertEqual(self.store.load(*pair)["position"], index)
        self.assertTrue(self.store.clear(WORK, EDITION))
        self.assertIsNone(self.store.load(WORK, EDITION))
        self.assertIsNone(self.store.age(WORK, EDITION))
        self.assertEqual(self.store.load(WORK, None)["position"], 1)
        self.assertTrue(self.store.clear(WORK, EDITION))

    def test_private_file_and_numeric_fields_only(self):
        point = dict(POINT, title="Forbidden title", session="Fake token", user=12345)
        self.assertTrue(self.store.save(WORK, EDITION, point))
        self.assertEqual(self.store.load(WORK, EDITION), POINT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        raw = self.path.read_bytes()
        for value in (WORK, EDITION, point["title"], point["session"]):
            self.assertNotIn(value.encode(), raw)

    def test_bad_readings_never_replace_a_valid_one(self):
        self.assertTrue(self.store.save(WORK, EDITION, POINT))
        for bad in (None, {}, dict(POINT, position=-1), dict(POINT, duration=0),
                    dict(POINT, position=99999), dict(POINT, position=True),
                    dict(POINT, position="2020"), dict(POINT, duration=float("inf")),
                    dict(POINT, duration=10**1000), dict(POINT, position=float("nan"))):
            with self.subTest(point=bad):
                self.assertFalse(self.store.save(WORK, EDITION, bad))
                self.assertEqual(self.store.load(WORK, EDITION), POINT)

    def test_expiry_prunes_old_rows_only(self):
        with patch("bookmarks.time.time", return_value=1700000000) as now:
            self.assertTrue(self.store.save(WORK, EDITION, POINT))
            now.return_value += 89 * 86400
            self.assertEqual(self.store.load(WORK, EDITION), POINT)
            self.assertTrue(self.store.save(WORK, None, POINT))
            now.return_value += 86400
            self.assertIsNone(self.store.load(WORK, EDITION))
            self.assertEqual(self.store.load(WORK, None), POINT)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM bookmarks").fetchone(), (1,))

    def test_database_write_failure_rolls_back(self):
        self.assertTrue(self.store.save(WORK, EDITION, POINT))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER fail AFTER INSERT ON bookmarks
                          BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        self.assertFalse(self.store.save(WORK, EDITION, dict(POINT, position=0)))
        self.assertEqual(Bookmarks(self.path).load(WORK, EDITION), POINT)

    def test_invalid_store_fails_closed(self):
        self.path.write_bytes(b"damaged database")
        self.assertIsNone(self.store.load(WORK, None))
        self.assertIsNone(self.store.age(WORK, None))
        self.assertFalse(self.store.save(WORK, None, POINT))
        self.assertFalse(self.store.clear(WORK, None))
        self.assertEqual(self.path.read_bytes(), b"damaged database")

    def test_refuse_symlink(self):
        target = self.path.with_name("another-file")
        target.touch()
        self.path.symlink_to(target)
        self.assertFalse(self.store.save(WORK, None, POINT))
        self.assertFalse(target.read_bytes())
