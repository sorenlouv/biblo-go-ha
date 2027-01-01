"""One listener's login and loans, against an offline GO! that uses real cookies and redirects."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from aiohttp import ClientError, web
from go import FORM, LIBRARY, NAME, PIN, SITE, USER, Go, edition, work
import library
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
        # Unknown, wrong, moved to another town, or something new. The page with the reason need not open.
        # After too many of them, the library's login answers 429 instead.
        for change in (*(dict(reject=reason) for reason in ("bonfd", "bonui", "bonim", "erreq", "another")),
                       dict(reject="bonfd", answers={"error=bonfd": 503}), dict(reject="bonfd", down=("error=bonfd",)),
                       dict(answers={"identityProviderCallback": 429})):
            with self.subTest(change=change):
                login, _ = await self.login()
                with patch.multiple(self.go, **change):
                    self.assertFalse(await login.submit(USER, PIN))
                self.assertIsNone(login.credentials)
        # Every other answer leaves it open whether the ID and the PIN are right.
        for change, error in ((dict(lost=True), ClientError), (dict(down=("/openid-connect",)), ClientError),
                              (dict(reject="sevua"), ShelfError),
                              (dict(answers={"identityProviderCallback": 502}), ShelfError),
                              (dict(answers={"/openid-connect": 429}), ShelfError),
                              (dict(answers={"/openid-connect": 503}), ShelfError)):
            with self.subTest(change=change):
                login, _ = await self.login()
                with patch.multiple(self.go, **change), self.assertRaises(error):
                    await login.submit(USER, PIN)
                self.assertIsNone(login.credentials)
        self.assertFalse(self.go.patrons)

    async def test_without_a_reason_the_login_page_has_refused(self):
        async def silent(request, path):
            if request.method == "POST":
                return web.Response(status=302, headers={"Location": "/login"})
            return web.Response(status=503) if broken else await provider(request, path)

        provider = self.go.provider
        for broken in (False, True):
            login, _ = await self.login()
            with patch.object(self.go, "provider", silent):
                if broken:
                    self.assertEqual(await self.code(login.submit(USER, PIN)), "unavailable")
                else:
                    self.assertFalse(await login.submit(USER, PIN))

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


class StayingSignedIn(LibraryFixture):
    """The library ends every login. The app signs in again until the listener signs out."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ahead, self.log = 0, []
        for module in ("library", "account"):
            self.enterContext(patch(module + ".time", Mock(time=lambda: time.time() + self.ahead)))
        self.enterContext(patch("builtins.print", self.log.append))
        self.file = self.home / "credentials.json"
        self.go.lend(BOOK)
        await self.library.adopt(await self.by_hand())
        self.library.account.save({"name": NAME, "expires": time.time() + 34 * 3600})

    async def asyncTearDown(self):
        for private in (USER, PIN, NAME, "700000"):
            self.assertNotIn(private, "".join(self.log))

    async def by_hand(self):
        login = Login()
        await login.open(LOGIN)
        self.assertTrue(await login.submit(USER, PIN))
        return login

    def end(self, *, known=True):
        """The library ends the login, before or after the app expects it."""
        self.go.patrons.clear()
        self.go.sessions.clear()
        if not known:
            self.library.account.clear()

    async def returns(self):
        """Whether the app gets in again by itself after the next end of the login."""
        self.end(known=False)
        before = self.go.logins
        found = await self.library.renew(self.library.renewals)
        self.assertEqual(self.go.logins - before, int(found))
        return found

    async def held(self, part):
        """A renewal that waits for this answer."""
        before = self.go.count(part)
        self.go.gates[part] = asyncio.Event()
        renewing = asyncio.create_task(self.library.extend() if part == "login?" else self.library.again())
        async with asyncio.timeout(15):
            while self.go.count(part) == before:
                await asyncio.sleep(.001)
        return renewing

    async def test_a_login_that_has_ended_is_renewed_when_somebody_needs_the_loans(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.library.account.save({"name": NAME, "expires": time.time() + self.ahead + 34 * 3600})
                self.end()
                self.ahead += 40 * 3600
                self.assertIsNone(self.library.account.load())
                if restart:
                    self.library = self.fresh()
                before = self.go.logins
                for books in await asyncio.gather(*(self.library.loans() for _ in range(3))):
                    self.assertIn(BOOK["id"], books)
                self.assertEqual(self.go.logins, before + 1)
                # Whoever reads the loans goes on to ask whose login it is, and when it ends.
                self.assertEqual(self.library.account.load(), {"name": None, "expires": None})
                self.assertEqual((await self.library.login())["name"], NAME)

    async def test_only_what_it_takes_to_sign_in_is_kept_and_only_for_this_app(self):
        saved = json.loads(self.file.read_text())
        self.assertAlmostEqual(saved.pop("worked"), time.time(), delta=5)
        self.assertEqual(saved, dict(user=USER, pin=PIN, agency="700000", refused=0))
        self.assertEqual([path.name for path in self.home.iterdir() if PIN in path.read_text()], [self.file.name])
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)

    async def test_it_is_renewed_in_good_time_and_nobody_waits_for_it(self):
        self.ahead = 21 * 3600
        self.assertFalse(self.library.due)
        self.ahead = 23 * 3600
        self.assertTrue(self.library.due)
        old, stamp = set(self.go.patrons), self.library.stamp
        renewing = await self.held("login?")
        self.assertEqual(self.library.stamp, stamp)
        self.assertIn(BOOK["id"], await self.library.loans())
        self.go.gates.pop("login?").set()
        await renewing
        self.assertFalse(self.library.due)
        # Firefox has to fetch the new one, and nobody sees a guest meanwhile.
        self.assertNotIn(self.library.stamp, (stamp, None))
        self.assertEqual(self.library.account.load(), {"name": NAME, "expires": None})
        # A story can still be playing with the old one.
        self.assertTrue(old < self.go.patrons)
        self.go.patrons -= old
        self.go.sessions.clear()
        self.assertIn(BOOK["id"], await self.library.loans())
        self.assertEqual(self.go.logins, 2)

    @staticmethod
    def troubles():
        """Everything short of a refusal, before or after the login has been sent."""
        return (dict(down=(LIBRARY,)), dict(down=("login.bib.dk",)), dict(answers={"login.bib.dk": 503}),
                dict(form="Vent lidt"), dict(lost=True), dict(answers={"login.bib.dk/login?": 429}),
                dict(answers={"identityProviderCallback": 502}), dict(reject="sevua"),
                dict(down=("/openid-connect",)), dict(answers={"/openid-connect": 500}))

    async def test_no_trouble_at_the_library_makes_the_app_forget_it(self):
        for trouble in self.troubles():
            with self.subTest(trouble=trouble):
                self.ahead += library.RENEWAL + 1
                self.library.account.save({"name": NAME, "expires": None})
                stamp = self.library.stamp
                with patch.multiple(self.go, **trouble):
                    for _ in range(5):
                        await self.library.extend()
                        self.ahead += 3600
                # The login of now is still good.
                self.assertEqual(self.library.stamp, stamp)
                self.assertTrue(self.library.due)
                self.assertTrue(await self.returns())

    async def test_nobody_is_asked_to_sign_in_because_the_library_is_away(self):
        for known in (True, False):
            self.end(known=known)
            for trouble in self.troubles():
                with (self.subTest(known=known, trouble=trouble), patch.multiple(self.go, **trouble),
                      patch("library.asyncio.sleep")):
                    self.assertEqual(await self.code(self.library.loans()), "unavailable")
            self.assertIn(BOOK["id"], await self.library.loans())
        self.end(known=False)
        self.catalogue.settings = None
        with patch.object(self.go, "down", ("/search",)):  # GO! does not tell where to sign in.
            self.assertEqual(await self.code(self.library.loans()), "unavailable")
        self.assertIn(BOOK["id"], await self.library.loans())

    async def test_a_refused_login_gets_one_more_try_much_later(self):
        self.end(known=False)
        with patch.object(self.go, "reject", "bonfd"):
            for _ in range(3):  # Opening the shelf again and again must not block anybody's card.
                self.assertEqual(await self.code(self.library.loans()), "login")
            self.library = self.fresh()
            self.assertEqual(await self.code(self.library.loans()), "login")
        self.assertEqual(self.go.logins, 2)
        self.ahead += library.PATIENCE + 1
        self.assertTrue(await self.returns())
        # After that success, it takes two more to forget it.
        self.end(known=False)
        with patch.object(self.go, "reject", "bonui"):
            for sent in (4, 5, 5, 5):
                self.assertEqual(await self.code(self.library.loans()), "login")
                self.assertEqual(self.go.logins, sent)
                self.ahead += library.PATIENCE + 1
        self.assertFalse(self.file.exists())
        self.assertFalse(await self.returns())

    async def test_another_library_never_gets_the_pin(self):
        self.end(known=False)
        self.go.form = FORM.replace("700000", "710000")
        self.assertEqual(await self.code(self.library.loans()), "login")
        self.assertEqual(self.go.logins, 1)
        self.assertFalse(self.file.exists())

    async def test_a_sign_out_during_a_renewal_is_the_last_word(self):
        for part, sent in (("login.bib.dk/login?", 0), ("identityProviderCallback", 1), ("/openid-connect", 1),
                           ("/auth/callback", 1)):
            with self.subTest(part=part):
                before = self.go.logins
                renewing = await self.held(part)
                session = self.library.part()
                self.library.account.clear()
                self.go.gates.pop(part).set()
                self.assertEqual(await self.code(renewing), "refresh")
                self.assertEqual(self.go.logins - before, sent)
                await self.library.end(session)
                # Nothing is left here, and nobody signed in at the library.
                self.assertEqual((list(self.home.iterdir()), self.go.patrons), ([], set()))
                self.assertEqual(await self.code(self.library.loans()), "login")
                await self.library.adopt(await self.by_hand())

    async def test_nothing_of_a_closed_profile_undoes_a_sign_out(self):
        """The app closes a profile that nobody uses. Somebody can open it again before its renewal has ended."""
        for part in ("login.bib.dk/login?", "identityProviderCallback", "/auth/callback"):
            with self.subTest(part=part):
                renewing = await self.held(part)
                await self.library.close()
                self.library = self.fresh()
                session = self.library.part()
                self.library.account.clear()
                self.go.gates.pop(part).set()
                self.assertEqual(await self.code(renewing), "refresh")
                await self.library.end(session)
                self.assertEqual((list(self.home.iterdir()), self.go.patrons), ([], set()))
                await self.library.adopt(await self.by_hand())

    async def test_nothing_is_left_of_a_write_that_has_failed_or_was_interrupted(self):
        with patch.object(Path, "replace", side_effect=OSError):
            await self.library.adopt(await self.by_hand())
        self.assertFalse([path for path in self.home.iterdir() if PIN in path.read_text()])
        for close in (lambda: self.library.part(), lambda: (self.home / "library.json").unlink()):
            await self.library.adopt(await self.by_hand())
            self.file.with_suffix(".tmp").write_text(self.file.read_text())
            close()
            self.library = self.fresh()
            self.assertFalse([path for path in self.home.iterdir() if PIN in path.read_text()])

    async def test_a_sign_out_in_an_earlier_version_counts_too(self):
        """Before version 2.2, signing out left only what it did not know."""
        (self.home / "library.json").unlink()
        self.library.account.clear()
        self.library = self.fresh()
        self.assertEqual(await self.code(self.library.loans()), "login")
        self.assertEqual((self.go.logins, self.file.exists()), (1, False))

    async def test_a_sign_out_right_after_a_renewal_finds_it(self):
        gate, previous = asyncio.Event(), self.library.browser
        close, cookies = previous.close, (self.home / "library.json").read_text()

        async def slowly():
            await gate.wait()
            await close()
        with patch.object(previous, "close", slowly):
            renewing = asyncio.create_task(self.library.again())
            async with asyncio.timeout(15):
                while self.library.browser is previous:
                    await asyncio.sleep(.001)
            # It is already complete for the next start, should the app end here.
            self.assertNotEqual((self.home / "library.json").read_text(), cookies)
            session = self.library.part()
            self.library.account.clear()
            gate.set()
            await renewing
        await self.library.end(session)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(await self.code(self.library.loans()), "login")

    async def test_whoever_signs_in_during_a_renewal_stays(self):
        other = await self.by_hand()
        other.credentials["user"] = "another"
        renewing = await self.held("identityProviderCallback")
        await self.library.adopt(other)
        kept = (self.home / "library.json").read_text()
        self.go.gates.pop("identityProviderCallback").set()
        self.assertEqual(await self.code(renewing), "refresh")
        self.assertEqual(json.loads(self.file.read_text())["user"], "another")
        self.assertEqual((self.home / "library.json").read_text(), kept)
        self.assertIn(BOOK["id"], await self.library.loans())

    async def test_without_a_readable_file_somebody_has_to_sign_in(self):
        good = json.loads(self.file.read_text())
        for text in ("", "{", "null", "[]", '{"user": "a"}', json.dumps({**good, "worked": "soon"})):
            with self.subTest(text=text):
                self.file.write_text(text)
                self.assertFalse(self.library.due)
                self.assertFalse(await self.returns())
        self.file.write_text(json.dumps(good))
        with patch("account._replace", side_effect=OSError):
            await self.library.adopt(await self.by_hand())
        # It can be that of somebody else, so the app does not go on with the one before.
        self.assertFalse(self.file.exists())
        self.assertIn(BOOK["id"], await self.library.loans())
        self.assertFalse(await self.returns())

    async def test_a_refusal_that_cannot_be_noted_is_final(self):
        self.end(known=False)
        with patch.object(self.go, "reject", "bonfd"), patch("account._replace", side_effect=OSError):
            for _ in range(3):
                self.assertEqual(await self.code(self.library.loans()), "login")
        self.assertEqual(self.go.logins, 2)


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
