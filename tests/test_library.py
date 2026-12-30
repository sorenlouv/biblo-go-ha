"""One listener's login and loans, against an offline GO! that uses real cookies and redirects."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import ClientError, web
from go import FORM, LIBRARY, NAME, PIN, SITE, USER, Go, edition, work
from catalogue import Catalogue
from errors import ShelfError
from library import Library, Login

BOOK = {"id": "work-of:870970-basis:1001", "title": "En bog", "edition": "870970-basis:1003"}
OTHER = {"id": "work-of:870970-basis:1002", "title": "En anden bog", "edition": "870970-basis:1004"}
LOGIN = f"https://{LIBRARY}/login?current-path=/go"


class LibraryFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.go = await self.enterAsyncContext(Go())
        self.enterContext(patch("library.ClientSession", self.go.session))
        self.catalogue = Catalogue(self.go.session())
        self.library = self.fresh()

    def fresh(self):
        """As after a restart of the app."""
        library = Library(self.home, self.catalogue)
        library.open()
        return library

    def sign_in(self):
        self.go.sign_in(self.library.browser.jar)

    async def code(self, work):
        with self.assertRaises(ShelfError) as error:
            await work
        return error.exception.code


class Loans(LibraryFixture):
    async def test_each_loan_keeps_its_exact_edition_in_the_librarys_order(self):
        self.sign_in()
        for book in (OTHER, BOOK):
            self.go.lend(book)
        # The work also has a newer recording and an ebook that nobody borrowed.
        self.go.works[1]["manifestations"]["all"][:0] = [edition("9789999999999", year=2026),
                                                         edition("9789999999998", code="EBOOK")]
        self.go.loans.insert(0, dict(self.go.loans[0], id="ebook", material_id="9789999999998", material_type="ebook"))
        self.go.loans.append(dict(self.go.loans[1], id="returned", active=False))
        books = await self.library.loans()
        self.assertEqual(list(books), [OTHER["id"], BOOK["id"]])
        self.assertEqual({k: books[BOOK["id"]][k] for k in ("title", "edition", "isbn", "loan", "author")},
                         dict(title="En bog", edition=BOOK["edition"], isbn="9780000001001", loan="loan-1001",
                              author="Forfatter"))
        self.assertGreater(books[BOOK["id"]]["end"], time.time())

    async def test_a_loan_the_catalogue_lacks_is_still_on_the_shelf(self):
        self.sign_in()
        self.go.lend(BOOK)
        self.go.works.clear()
        self.assertEqual(await self.library.loans(), {"work-of:biblio:9780000001001": {
            "id": "work-of:biblio:9780000001001", "edition": "biblio:9780000001001", "cover": "", "title": "En bog",
            "author": "Forfatter", "isbn": "9780000001001", "loan": "loan-1001", "end": 4070944800.0}})

    async def test_a_changed_reply_is_no_empty_shelf(self):
        self.sign_in()
        self.go.lend(BOOK)
        for change in (dict(material_id="1"), dict(id="a/b"), dict(id=5), dict(end="soon", title=None)):
            with self.subTest(change=change), patch.dict(self.go.loans[0], change), patch.object(self.go, "works", []):
                self.assertEqual(await self.code(self.library.loans()), "unmatched")
        self.go.answers = {"/fbi": 500}
        self.assertEqual(await self.code(self.library.loans()), "unavailable")
        self.go.answers = {"/loans": 500}
        self.assertEqual(await self.code(self.library.loans()), "unavailable")
        self.go.answers, self.go.down = {}, ("/loans",)
        self.assertEqual(await self.code(self.library.loans()), "unavailable")
        self.go.down, self.go.loans = (), []
        self.assertEqual(await self.library.loans(), {})

    async def test_requests_share_one_renewed_session(self):
        self.sign_in()
        self.go.lend(BOOK)
        renewals = lambda: self.go.count("/auth/callback")  # noqa: E731
        await asyncio.gather(*(self.library.loans() for _ in range(3)))
        self.assertEqual(renewals(), 1)
        self.go.sessions.clear()
        await asyncio.gather(self.library.loans(), self.library.loans())
        self.assertEqual(renewals(), 2)

    async def test_a_guest_is_told_apart_from_an_outage(self):
        self.assertEqual(await self.code(self.library.loans()), "login")
        self.go.down = ("/auth/callback",)
        self.assertEqual(await self.code(self.library.loans()), "unavailable")
        self.go.down, self.go.answers = (), {"/auth/callback": 502}
        self.assertEqual(await self.code(self.library.loans()), "unavailable")

    async def test_a_brief_outage_at_the_library_does_not_end_a_known_login(self):
        self.library.account.save({"name": NAME, "expires": None})
        self.go.lend(BOOK)
        # GO! gives a guest's answer while it cannot reach the library's site.
        async def back_again(_):
            self.sign_in()

        with patch("library.asyncio.sleep", back_again):
            self.assertIn(BOOK["id"], await self.library.loans())
        self.go.sessions.clear()
        self.go.patrons.clear()
        with patch("library.asyncio.sleep"):
            self.assertEqual(await self.code(self.library.loans()), "login")
        self.assertEqual(self.go.count("/auth/callback"), 4)

    async def test_only_the_name_and_end_of_the_login_are_read(self):
        self.assertIsNone(await self.library.login())
        self.sign_in()
        await self.library.renew(0)
        self.go.name = " Anne-Lise  d’Øster "
        self.assertEqual(await self.library.login(), dict(name="Anne-Lise d’Øster", expires=4070908800.0))
        for name in ("", None, 5, "010101-1234", "12345678901234", "mail@example.org", "Support ID: abc", "a" * 101):
            with self.subTest(name=name):
                self.go.name = name
                self.assertIsNone((await self.library.login())["name"])
        for expires, known in ((None, None), ("soon", None), ("2020-01-01T00:00:00", None),
                               ("2020-01-01T00:00:00.000Z", 1577836800)):
            with self.subTest(expires=expires):
                self.go.expires = expires
                self.assertEqual((await self.library.login())["expires"], known)
        # An outage or a changed answer tells nothing about a confirmed login.
        self.go.down = ("/auth/session",)
        self.assertIsNone(await self.library.login())
        self.go.down = ()
        for reply in ([], None, "guest", {"isLoggedIn": "yes"}):
            with patch.object(self.go, "site", return_value=web.json_response(reply)):
                self.assertIsNone(await self.library.login())


    async def test_gos_own_page_gets_the_login_only_for_a_listener_who_is_signed_in(self):
        self.sign_in()
        await self.library.renew(0)
        self.assertEqual((self.library.cookies(), self.library.stamp), ([], None))
        self.library.account.save({"name": NAME, "expires": None})
        cookies = {cookie["name"]: cookie for cookie in self.library.cookies()}
        self.assertEqual(set(cookies), {"SSESSexample", "go-session.0", "go-session.1"})
        self.assertIn(cookies["go-session.0"]["value"], self.go.sessions)
        for cookie in cookies.values():
            self.assertEqual((cookie["url"], cookie["secure"], cookie["httpOnly"]), (f"https://{SITE}/", True, True))
        # A renewed session is another login to a page that already holds the old one.
        stamp = self.library.stamp
        await self.library.renew(self.library.renewals)
        self.assertNotEqual(self.library.stamp, stamp)
        await self.library.end(self.library.part())
        self.library.account.save({"name": NAME, "expires": None})
        self.assertEqual(self.library.cookies(), [])
        self.library.account.save({"name": NAME, "expires": time.time() - 1})
        self.assertIsNone(self.library.stamp)


class SigningIn(LibraryFixture):
    async def login(self):
        login = Login()
        self.addAsyncCleanup(login.close)
        return login, await login.open(LOGIN)

    async def test_login_survives_a_restart_and_ends_with_a_logout(self):
        self.go.lend(BOOK)
        login, branch = await self.login()
        self.assertEqual(branch, {"library": "Testby", "agency": "700000"})
        self.assertTrue(await login.submit(USER, PIN))
        self.assertFalse((self.home / "library.json").exists())
        await self.library.adopt(login)
        self.assertEqual((await self.library.login())["name"], NAME)
        saved = (self.home / "library.json").read_text()
        self.assertNotIn(USER, saved)
        self.assertNotIn(PIN, saved)
        self.library = self.fresh()
        self.go.sessions.clear()
        self.assertIn(BOOK["id"], await self.library.loans())
        await self.library.end(self.library.part())
        self.assertEqual((self.go.logouts, self.go.patrons, list(self.home.iterdir())), (1, set(), []))
        self.assertEqual(await self.code(self.library.loans()), "login")
        self.library = self.fresh()
        self.assertEqual(await self.code(self.library.loans()), "login")

    async def test_nobody_gets_the_old_login_while_it_ends(self):
        self.sign_in()
        self.go.lend(BOOK)
        self.library.account.save({"name": NAME, "expires": None})
        self.assertIn(BOOK["id"], await self.library.loans())
        gate = self.go.gates["/auth/logout"] = asyncio.Event()
        ending = asyncio.create_task(self.library.end(self.library.part()))
        self.assertFalse((self.home / "library.json").exists() or list(self.library.browser.jar))
        async with asyncio.timeout(15):
            while not self.go.count("/auth/logout"):
                await asyncio.sleep(.001)
        with patch("library.asyncio.sleep"):
            self.assertEqual(await self.code(self.library.loans()), "login")
        gate.set()
        await ending
        self.assertEqual((self.go.logouts, self.go.patrons), (1, set()))

    async def test_logout_forgets_the_login_here_even_without_an_answer(self):
        for down in ((SITE,), (LIBRARY,)):
            with self.subTest(down=down):
                self.sign_in()
                await self.library.renew(self.library.renewals)
                self.assertTrue((self.home / "library.json").exists())
                self.go.down = down
                await self.library.end(self.library.part())
                self.go.down = ()
                self.assertFalse((self.home / "library.json").exists())
                self.assertEqual(await self.code(self.library.loans()), "login")

    async def test_a_damaged_file_is_a_guest(self):
        for text in ("", "{", "[]", '{"a": 5}', json.dumps({"a": {"b": 5}})):
            with self.subTest(text=text):
                (self.home / "library.json").write_text(text)
                self.library = self.fresh()
                self.assertEqual(await self.code(self.library.loans()), "login")

    async def test_a_refused_or_lost_login_is_no_login(self):
        login, _ = await self.login()
        self.go.reject = True
        self.assertFalse(await login.submit(USER, PIN))
        self.go.reject = False
        for change, error in ((dict(lost=True), ClientError), (dict(down=("/openid-connect",)), ClientError)):
            login, _ = await self.login()
            with patch.multiple(self.go, **change), self.assertRaises(error):
                await login.submit(USER, PIN)
        self.assertFalse(self.go.patrons)

    async def test_an_unfamiliar_form_is_never_filled(self):
        for old, new in (('method="post"', 'method="get"'), ('action="/login/', 'action="https://other.invalid/login/'),
                         ('action="/login/', 'action="/elsewhere/'), ('action="/login/', 'action="//other.invalid/login/'),
                         ('type="password"', 'type="text"'), ('name="pincode"', 'name="pin"'),
                         ('type="submit"', 'type="submit" formaction="/any"'), ('id="pin-input"', 'id="pin-input" disabled'),
                         ('name="loginBibDkUserId"', 'name="loginBibDkUserId" value="somebody"'),
                         ('value="700000"', 'value="7000"'), ('value="Testby"', 'value=""'), ("</form>", "</form><form></form>"),
                         ("<form", '<base href="https://other.invalid/"><form'), ('method="post"', 'method="post" target="other"'),
                         ("</form>", "</form>" + '<input id="pin-input" type="password" name="pincode">')):
            with self.subTest(new=new):
                self.assertEqual(self.go.form.count(old), 1)
                self.go.form = FORM.replace(old, new)
                self.assertEqual(await self.code(self.login()), "unavailable")
            self.go.form = FORM
        self.assertFalse(self.go.logins)

    async def test_the_form_goes_only_to_the_librarys_own_sites(self):
        async def elsewhere(request, path):
            if request.method == "GET":
                return await provider(request, path)
            sent.append(await request.post())
            return web.Response(status=status, headers={"Location": target})

        provider, sent = self.go.provider, []
        for status, target in ((302, "https://other.invalid/"), (302, "http://login.bib.dk/"), (307, "/login/again"),
                               (308, f"https://{SITE}/user/profile"), (302, "https://login.bib.dk.other.invalid/")):
            with self.subTest(target=target), patch.object(self.go, "provider", elsewhere):
                login, _ = await self.login()
                self.assertEqual(await self.code(login.submit(USER, PIN)), "unavailable")
        self.assertEqual(len(sent), 5)
        self.assertFalse([a for a in self.go.asked if "invalid" in a or a.startswith("POST") and "abc" not in a])

    async def test_a_late_reply_cannot_change_the_next_listeners_login(self):
        self.sign_in()
        self.go.lend(BOOK)
        gate = self.go.gates["/auth/callback"] = asyncio.Event()
        reading = asyncio.create_task(self.library.loans())
        async with asyncio.timeout(15):
            while not self.go.count("/auth/callback"):
                await asyncio.sleep(.001)
        login = Login()
        self.go.sign_in(login.browser.jar)
        await self.library.adopt(login)
        gate.set()
        with self.assertRaises(ShelfError):
            await reading
        self.assertIn(BOOK["id"], await self.library.loans())

    async def test_no_more_than_the_needed_redirects(self):
        async def around(request, path):
            return web.Response(status=302, headers={"Location": "/login"})

        with patch.object(self.go, "library", around):
            self.assertEqual(await self.code(self.login()), "unavailable")
        self.assertEqual(self.go.count(LIBRARY), 12)


class CatalogueEntries(LibraryFixture):
    async def test_many_loans_are_looked_up_in_parts_and_only_once(self):
        isbns = [str(9780000000000 + n) for n in range(70)]
        self.go.works = [work(f"work-of:870970-basis:{n}", f"Bog {n}", edition(isbn)) for n, isbn in enumerate(isbns)]
        found = await self.catalogue.lookup(isbns + ["9781111111111"])
        self.assertEqual(list(found), isbns)
        self.assertEqual(self.go.count("/fbi"), 2)
        await self.catalogue.lookup(isbns)
        self.assertEqual(self.go.count("/fbi"), 2)
        # Books returned long ago do not pile up.
        with patch("catalogue.KNOWN", 50):
            await self.catalogue.lookup(isbns[:3])
        self.assertEqual(list(self.catalogue.editions), isbns[:3])


if __name__ == "__main__":
    unittest.main()
