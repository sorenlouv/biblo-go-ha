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
from catalogue import unlisted

ISBN = "9780000012345"
BOOK = {"id": "work-of:123456-basis:012345", "edition": "987654-basis:012345"}
OTHER = {**BOOK, "edition": "987654-basis:543210"}
# The same recording as the shelf gets it, while the catalogue lacks it, and after its edition has moved.
LOAN = {**BOOK, "isbn": ISBN}
LACKING = {**dict(zip(("id", "edition"), unlisted(ISBN))), "isbn": ISBN}
MOVED = {"id": "work-of:123456-basis:777777", "edition": "987654-basis:777777", "isbn": ISBN}
POINT = {"position": 7890.125, "duration": 12000.75}


class BookmarkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "bookmarks.sqlite3"
        self.store = Bookmarks(self.path)

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]

    def test_restart_days_later(self):
        self.assertIsNone(self.store.load(BOOK))
        self.assertFalse(self.path.exists())
        with patch("bookmarks.time.time", return_value=1700000000) as now:
            self.assertTrue(self.store.save(BOOK, POINT))
            now.return_value += 6 * 86400
            restarted = Bookmarks(self.path)
            self.assertEqual(restarted.load(BOOK), POINT)
            earlier = dict(POINT, position=90)
            self.assertTrue(restarted.save(BOOK, earlier))
            self.assertEqual(self.store.load(BOOK), earlier)

    def test_distinct_works_editions_and_clear(self):
        self.assertFalse(self.store.save({**BOOK, "edition": None}, POINT))
        books = [BOOK, OTHER, {**BOOK, "id": BOOK["id"] + "2"}, {**OTHER, "isbn": ISBN}]
        for index, book in enumerate(books):
            self.assertTrue(self.store.save(book, dict(POINT, position=index)))
        for book, position in zip(books, (0, 3, 2, 3)):
            self.assertEqual(self.store.load(book)["position"], position)
        self.assertTrue(self.store.clear(BOOK))
        self.assertIsNone(self.store.load(BOOK))
        self.assertEqual(self.store.load(OTHER)["position"], 3)
        self.assertTrue(self.store.clear(BOOK))

    def test_a_place_follows_the_recording_when_the_catalogue_changes(self):
        with patch("bookmarks.time.time", return_value=1700000000) as now:
            for position, (before, after) in enumerate(((LOAN, LACKING), (LACKING, LOAN), (LOAN, MOVED), (MOVED, LOAN))):
                now.return_value += 60
                self.assertTrue(self.store.save(before, dict(POINT, position=position)))
                self.assertEqual(self.store.load(after)["position"], position)

    def test_a_finished_book_is_finished_under_every_name(self):
        names = [LOAN, LACKING, MOVED]
        for started in names:
            for finished in names:
                with self.subTest(started=started["id"], finished=finished["id"]):
                    self.assertTrue(self.store.save(started, POINT))
                    self.assertTrue(self.store.clear(finished))
                    self.assertFalse([book for book in names if self.store.load(book, strict=True)])
        # The next listen starts a new place.
        self.assertTrue(self.store.save(LACKING, dict(POINT, position=0)))
        self.assertEqual([self.store.load(book)["position"] for book in names], [0, 0, 0])

    def test_a_place_from_an_earlier_version_is_kept_and_an_earlier_version_can_read_a_new_one(self):
        # Until 2.1 the work and edition were the only name.
        self.assertTrue(self.store.save(BOOK, POINT))
        self.assertEqual((self.store.load(LOAN), self.rows()), (POINT, 1))
        later = dict(POINT, position=8000)
        self.assertTrue(self.store.save(LOAN, later))
        self.assertEqual((self.store.load(BOOK), self.rows()), (later, 2))
        self.assertTrue(self.store.clear(LOAN))
        self.assertIsNone(self.store.load(BOOK))

    def test_private_file_and_numeric_fields_only(self):
        point = dict(POINT, title="Forbidden title", session="Fake token", user=12345)
        self.assertTrue(self.store.save(LOAN, point))
        self.assertEqual(self.store.load(LOAN), POINT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        raw = self.path.read_bytes()
        for value in (*LOAN.values(), point["title"], point["session"]):
            self.assertNotIn(value.encode(), raw)

    def test_bad_readings_never_replace_a_valid_one(self):
        self.assertTrue(self.store.save(BOOK, POINT))
        for bad in (None, {}, dict(POINT, position=-1), dict(POINT, duration=0),
                    dict(POINT, position=99999), dict(POINT, position=True),
                    dict(POINT, position="2020"), dict(POINT, duration=float("inf")),
                    dict(POINT, duration=10**1000), dict(POINT, position=float("nan"))):
            with self.subTest(point=bad):
                self.assertFalse(self.store.save(BOOK, bad))
                self.assertEqual(self.store.load(BOOK), POINT)

    def test_expiry_prunes_old_rows_only(self):
        with patch("bookmarks.time.time", return_value=1700000000) as now:
            self.assertTrue(self.store.save(BOOK, POINT))
            now.return_value += 89 * 86400
            self.assertEqual(self.store.load(BOOK), POINT)
            self.assertTrue(self.store.save(OTHER, POINT))
            now.return_value += 86400
            self.assertIsNone(self.store.load(BOOK))
            self.assertEqual(self.store.load(OTHER), POINT)
            self.assertEqual(self.rows(), 1)

    def test_database_write_failure_rolls_back(self):
        self.assertTrue(self.store.save(LOAN, POINT))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE writes (key BLOB)")
            # Both names of the recording change, or none of them.
            db.execute("""CREATE TRIGGER fail AFTER INSERT ON bookmarks BEGIN
                          INSERT INTO writes VALUES (NEW.key);
                          SELECT RAISE(ABORT, 'write failed') WHERE (SELECT COUNT(*) FROM writes) = 2; END""")
        self.assertFalse(self.store.save(LOAN, dict(POINT, position=0)))
        for book in (LOAN, BOOK, LACKING):
            self.assertEqual(Bookmarks(self.path).load(book), POINT)

    def test_invalid_store_fails_closed(self):
        self.path.write_bytes(b"damaged database")
        self.assertIsNone(self.store.load(OTHER))
        with self.assertRaises(OSError):
            self.store.load(OTHER, strict=True)
        self.assertFalse(self.store.save(OTHER, POINT))
        self.assertFalse(self.store.clear(OTHER))
        self.assertEqual(self.path.read_bytes(), b"damaged database")

    def test_refuse_symlink(self):
        target = self.path.with_name("another-file")
        target.touch()
        self.path.symlink_to(target)
        self.assertFalse(self.store.save(OTHER, POINT))
        self.assertFalse(target.read_bytes())
