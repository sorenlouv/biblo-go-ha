"""The login of version 2.0, read from the file that Firefox left."""
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from go import SITE
import migrate
from test_library import BOOK, LibraryFixture


class Migration(LibraryFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch("builtins.print"))
        self.old, self.waiting = self.home / "profile", self.home / "login-2.0"
        self.device = self.old / f"storage/default/https+++{SITE}/ls/data.sqlite"
        self.go.patrons.add("known")

    def firefox(self, *cookies):
        """The parts of a Firefox profile that matter, in Firefox's own layout."""
        self.device.parent.mkdir(parents=True)
        self.device.write_bytes(b"GO!'s number for this device")
        (self.old / "cookies.sqlite-wal").touch()
        with closing(sqlite3.connect(self.old / "cookies.sqlite")) as db, db:
            db.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, originAttributes TEXT NOT NULL DEFAULT '', "
                       "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, lastAccessed INTEGER, "
                       "creationTime INTEGER, isSecure INTEGER, isHttpOnly INTEGER)")
            db.executemany("INSERT INTO moz_cookies (name, value, host, path, expiry, isSecure, isHttpOnly) "
                           "VALUES (?, ?, ?, '/', 4070908800, 1, 1)", cookies)

    def firefox_starts(self):
        """It begins without any cookies, as Tab.sign_in() has it do."""
        for file in self.old.glob("cookies.sqlite*"):
            file.write_bytes(b"")

    def busy(self):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        return patch("migrate.sqlite3.connect", side_effect=error)

    def assert_firefox_has_no_login_but_the_same_device(self):
        self.assertFalse(list(self.old.glob("cookies*")) or self.waiting.exists())
        self.assertTrue(self.device.read_bytes())

    async def test_a_listener_stays_signed_in_on_the_same_device(self):
        self.firefox(("SSESSexample", "known", ".example.dk"), ("connect.sid", "secret", "login.bib.dk"),
                     ("go-session.0", "old", SITE), ("SSESSother", "secret", ".example.net"),
                     ("SSESSother", "secret", "www.example.dk"))
        self.go.lend(BOOK)
        migrate.run(self.home)
        library = self.fresh()
        self.assertEqual(list(await library.loans()), [BOOK["id"]])
        kept = (self.home / "library.json").read_text()
        self.assertNotIn("secret", kept)
        self.assert_firefox_has_no_login_but_the_same_device()
        migrate.run(self.home)
        self.assertEqual((self.home / "library.json").read_text(), kept)

    async def test_a_newer_login_is_never_replaced(self):
        self.sign_in()
        await self.library.loans()
        login = (self.home / "library.json").read_bytes()
        self.firefox(("SSESSexample", "outdated", ".example.dk"))
        migrate.run(self.home)
        self.assertEqual((self.home / "library.json").read_bytes(), login)
        self.assert_firefox_has_no_login_but_the_same_device()

    async def test_unreadable_files_leave_a_guest(self):
        self.old.mkdir()
        (self.old / "cookies.sqlite").write_bytes(b"damaged" * 100)
        migrate.run(self.home)
        self.assertEqual((list(self.home.iterdir()), list(self.old.iterdir())), ([self.old], []))
        self.assertEqual(await self.code(self.fresh().loans()), "login")

    async def test_a_login_that_cannot_be_saved_waits_for_the_next_start(self):
        self.firefox(("SSESSexample", "known", ".example.dk"))
        self.go.lend(BOOK)
        for trouble in (patch("migrate.CookieJar.save", side_effect=OSError), self.busy()):
            with trouble:
                migrate.run(self.home)
            self.assertFalse((self.home / "library.json").exists())
            # A guest can hear samples meanwhile. Firefox must not get at the login that waits.
            self.firefox_starts()
        migrate.run(self.home)
        self.assertEqual(list(await self.fresh().loans()), [BOOK["id"]])
        self.assertFalse(self.waiting.exists())

    async def test_an_interrupted_move_goes_on_at_the_next_start(self):
        self.firefox(("SSESSexample", "known", ".example.dk"))
        self.go.lend(BOOK)
        replace, moved = Path.replace, []

        def power_cut(file, target):
            if moved:
                raise OSError
            moved.append(replace(file, target))
        with patch.object(Path, "replace", power_cut):
            migrate.run(self.home)
        self.assertEqual([file.name for file in moved], ["cookies.sqlite-wal"])
        self.assertTrue((self.old / "cookies.sqlite").exists())
        migrate.run(self.home)
        self.assertEqual(list(await self.fresh().loans()), [BOOK["id"]])
        self.assert_firefox_has_no_login_but_the_same_device()

    async def test_a_login_that_waits_does_not_survive_a_sign_out(self):
        self.firefox(("SSESSexample", "known", ".example.dk"))
        with self.busy():
            migrate.run(self.home)
        self.assertTrue(self.waiting.exists())
        self.sign_in()
        await self.library.renew(0)
        await self.library.end(self.library.part())
        self.go.patrons.add("known")  # The library would still accept the old one.
        migrate.run(self.home)
        self.assertEqual(await self.code(self.fresh().loans()), "login")
        self.assertFalse(self.waiting.exists())

    async def test_a_guest_stays_a_guest(self):
        self.firefox(("go-session.0", "old", SITE))
        migrate.run(self.home)
        self.assertEqual(list(self.home.iterdir()), [self.old])
        self.assert_firefox_has_no_login_but_the_same_device()

    async def test_a_new_profile_has_nothing_to_carry_over(self):
        migrate.run(self.home)
        self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
