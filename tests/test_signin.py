"""Both ways to sign in, and signing out, through the app's own web handlers."""
import asyncio
import json
import time
import unittest
from unittest.mock import Mock, patch

from aiohttp import web
from go import FORM, NAME, PIN, SITE, USER
from player import BOOK, LOAN, NEST, OTHER, OTHER_LOAN, PlayerFixture, until
from library import Login
import main
from signin import SignIn
from timeline import Rest

OWNER = "ingress:demo"
SIGNED_IN = {"signedIn": True, "account": NAME}
GUEST = {"signedIn": False, "account": None}


def fields():
    return dict(user=USER, pin=PIN)


class SignInFixture(PlayerFixture):
    async def fresh(self):
        await super().fresh()
        self.login = self.remote.signin

    async def guest(self):
        """Nobody is signed in, and the shelf has just found out."""
        await asyncio.gather(*self.s.chores)
        self.go.patrons.clear()
        self.go.sessions.clear()
        self.s.go.browser.jar.clear()
        self.s.go.credentials.clear()
        self.s.clear_library()
        self.s.guest_at = time.monotonic()

    @property
    def account(self):
        """What the list of profiles shows."""
        return main.Player(self.remote.profile).login()

    async def ready(self, owner=OWNER):
        result = await self.login.prepare(owner)
        self.assertEqual((result["state"], result["library"], result["agency"]), ("ready", "Testby", "700000"))
        return result["ticket"]

    def request(self, data, **headers):
        request = Mock(remote="172.30.32.2", content_type="application/json",
                       headers={"X-Remote-User-Name": "demo", "X-Biblo": "1", "Origin": "https://ha.example",
                                "X-Forwarded-Host": "ha.example", "X-Forwarded-Proto": "https", **headers})

        async def body():
            return dict(data)

        request.json = body
        return request

    async def held(self, part, work):
        """Start something, and let GO!'s answer to this part of it wait."""
        self.hold(part)
        before = self.go.count(part)
        task = asyncio.create_task(work)
        await self.asked(before + 1, part)
        return task

    async def call(self, data=None, headers=None, **more):
        with patch.object(self.remote, "input_data", main.Remote.input_data):
            response = await main.ingress(self.request({**(data or {}), **more}, **(headers or {})), self.remote.login)
        self.assertIn("no-store", response.headers["Cache-Control"])
        for private in (USER, PIN, NAME):
            self.assertNotIn(private, response.text)
        return json.loads(response.text)


class SigningIn(SignInFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.guest()

    async def test_the_shelf_signs_in_even_without_loans(self):
        self.go.loans.clear()
        ticket = (await self.call(action="prepare"))["ticket"]
        self.assertEqual((await self.login.prepare("local"))["state"], "busy")
        self.assertEqual(await self.login.submit("local", ticket, fields()), "expired")
        action = dict(action="submit", ticket=ticket, **fields())
        self.assertEqual(await self.call(action), {"state": "signed-in"})
        self.assertEqual(self.s.reported, "empty")
        self.assertEqual(self.account, SIGNED_IN)
        self.assertNotIn("Liv", json.dumps(await self.remote.state()))
        self.assertNotIn("Liv", str(await self.remote.room()))
        self.assertEqual(await self.call(action), {"state": "expired"})
        self.assertEqual((self.go.logins, self.login.generation), (1, 1))
        self.assertFalse(self.login.active)
        self.s.rescue.send.assert_not_called()

    async def test_login_survives_a_restart_but_not_a_sign_out(self):
        ticket = await self.ready()
        self.assertEqual(await self.login.submit(OWNER, ticket, fields()), "signed-in")
        for signed_in in (True, False):
            await main.finish(self.remote)
            library = main.Library(self.remote.profile.home, self.catalogue)
            library.open()
            self.remote = main.Remote(Mock(), library, None, self.remote.profile)
            self.s, self.login = self.remote.shelf, self.remote.signin
            self.remotes.append(self.remote)
            self.assertEqual(self.account, SIGNED_IN if signed_in else GUEST)
            self.assertEqual(await self.login.account(fresh=True), "signed-in" if signed_in else "guest")
            if signed_in:
                self.assertEqual((await self.login.logout(OWNER))["state"], "signed-out")

    async def test_sign_in_over_plain_http(self):
        headers = {"X-Forwarded-Proto": "http", "X-Forwarded-Host": "ha.example:8123",
                   "Origin": "http://ha.example:8123"}
        ticket = (await self.call(action="prepare", headers=headers))["ticket"]
        self.assertEqual(await self.call(action="submit", ticket=ticket, headers=headers, **fields()),
                         {"state": "signed-in"})
        for origin in ("http://other.invalid", "http://ha.example:8123", "https://ha.example", "null"):
            with self.assertRaises(web.HTTPForbidden):
                await self.call(action="prepare", headers={"X-Forwarded-Proto": "http", "Origin": origin})
        self.assertFalse(self.login.active)

    async def test_require_supervisor_same_origin_and_json(self):
        for name, value in [("X-Remote-User-Name", "other"), ("X-Forwarded-Proto", "http"),
                            ("Origin", "https://other.invalid"), ("Sec-Fetch-Site", "cross-site"),
                            ("Origin", "null"), ("X-Biblo", "0")]:
            with self.subTest(name=name, value=value), self.assertRaises(web.HTTPForbidden):
                await self.call(action="prepare", headers={name: value})
        for data in ({"action": "submit"}, {"action": "other", "ticket": "a"}, {"ticket": 5}, {}):
            with self.subTest(data=data), self.assertRaises(web.HTTPBadRequest):
                await self.call(data)
        self.assertFalse(self.login.active)
        self.assertFalse(self.go.count("login"))

    async def test_an_unfamiliar_form_is_never_offered(self):
        self.go.form = FORM.replace('type="password"', 'type="text"')
        self.assertEqual(await self.login.prepare("local"), {"state": "unknown"})
        self.assertFalse(self.login.incomplete.exists() or self.login.active or self.go.logins)
        self.go.form = FORM
        self.go.down = ("login.bib.dk",)
        self.assertEqual(await self.login.prepare(OWNER), {"state": "unknown"})
        self.go.down = ()
        await self.login.cancel(OWNER, await self.ready())

    async def test_cancellation_and_activity_after_prepare(self):
        ticket = await self.ready()
        await self.login.cancel(OWNER, ticket)
        self.assertEqual(await self.login.submit(OWNER, ticket, fields()), "expired")
        for field in ("loading", "prepared", "sleep_until", "save_error"):
            ticket = await self.ready("local")
            with patch.object(self.s, field, True):
                self.assertEqual(await self.login.submit("local", ticket, fields()), "expired")
                self.assertEqual(await self.login.prepare("local"), {"state": "busy"})
        ticket = await self.ready()
        self.s.clear_library()
        self.assertEqual(await self.login.submit(OWNER, ticket, fields()), "expired")
        self.assertEqual(self.go.logins, 0)

    async def test_a_forgotten_form_closes_by_itself(self):
        ticket = await self.ready()
        attempt = self.login.pending
        self.assertAlmostEqual(attempt.expiry.when() - asyncio.get_running_loop().time(), 180, delta=2)
        attempt.expiry._run()
        await until(lambda: not self.login.active)
        await until(lambda: attempt.login.browser.http.closed)
        self.assertEqual(await self.login.submit(OWNER, ticket, fields()), "expired")

    async def test_only_complete_text_is_ever_sent(self):
        for bad in ({}, dict(user=USER), dict(user=USER, pin=""), dict(user=" ", pin=PIN), dict(user=USER, pin=5),
                    dict(user="a\nb", pin=PIN), dict(user="a" * 129, pin=PIN), dict(fields(), agency="1")):
            with self.subTest(bad=bad):
                self.assertEqual(await self.login.submit(OWNER, await self.ready(), dict(bad)), "invalid")
        self.assertEqual(self.go.logins, 0)
        self.assertFalse(self.login.incomplete.exists())

    async def test_manual_login_works_during_a_preview(self):
        self.lend_sample()
        self.assertEqual((await self.play("preview", id=BOOK["id"], output=NEST))[0], 200)
        self.assertEqual(await self.login.prepare("local"), {"state": "busy"})
        ticket = (await self.call(action="prepare"))["ticket"]
        self.assertEqual(await self.call(action="submit", ticket=ticket, **fields()), {"state": "signed-in"})
        self.assertTrue(await self.playing())
        self.assertEqual(self.go.logins, 1)
        # GO!'s page signs in with the login of now before it opens the first loan.
        self.assertEqual((await self.start()).status, 200)
        self.assertTrue(await self.playing())

    async def test_the_helper_stops_after_one_uncertain_answer_until_a_person_signs_in(self):
        for fault in (dict(reject="bonfd"), dict(lost=True), dict(down=("/openid-connect",))):
            with self.subTest(fault=fault):
                ticket, sent = await self.ready("local"), fields()
                with patch.multiple(self.go, **fault):
                    self.assertEqual(await self.login.submit("local", ticket, sent), "unknown")
                self.assertFalse(sent)
                self.assertEqual(self.account, GUEST)
                self.login = self.remote.signin = SignIn(self.remote)  # As after a restart.
                self.s.guest_at = time.monotonic()
                self.assertEqual(await self.login.prepare("local"), {"state": "manual"})
                self.assertEqual(await self.login.submit(OWNER, await self.ready(), fields()), "signed-in")
                self.assertFalse(self.login.incomplete.exists())
                self.assertEqual(await self.login.prepare("local"), {"state": "signed-in"})
                await self.guest()

    async def test_lost_cancel_is_replaceable_by_same_ingress_user_only(self):
        first = await self.ready()
        self.assertEqual(await self.login.prepare("ingress:other"), {"state": "busy"})
        second = await self.ready()
        self.assertNotEqual(first, second)
        await self.login.cancel(OWNER, first)
        self.assertEqual(await self.login.submit(OWNER, first, fields()), "expired")
        self.assertEqual(self.login.pending.ticket, second)
        self.assertEqual(await self.call(action="cancel", ticket=second), {"state": "cancelled"})
        self.assertFalse(self.login.active)
        self.assertEqual(self.go.logins, 0)

    async def test_catalogue_outage_after_confirmed_signin_does_not_lock_next_start(self):
        ticket = await self.ready("local")
        self.go.works.clear()
        with patch.dict(self.go.loans[0], material_id="1"):
            self.assertEqual(await self.login.submit("local", ticket, fields()), "unknown")
        self.assertEqual((self.go.logins, self.login.incomplete.exists(), self.account), (1, False, SIGNED_IN))
        self.assertEqual(await self.login.account(fresh=True), "signed-in")

    async def test_a_visitor_who_leaves_while_the_form_opens_leaves_nothing_behind(self):
        task = await self.held("login.bib.dk", self.login.prepare(OWNER))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.release("login.bib.dk")
        self.assertFalse(self.login.active)
        await self.login.cancel(OWNER, await self.ready())

    async def test_cached_loans_are_not_proof_of_login(self):
        self.s.cache = {BOOK["id"]: BOOK}
        self.s.refresh_at, self.s.guest_at = time.monotonic(), 0
        self.go.asked.clear()
        ticket = await self.ready("local")
        self.assertEqual(self.go.count("/loans"), 1)
        await self.login.cancel("local", ticket)
        self.assertFalse(self.s.cache or self.go.logins)

    async def test_an_uncertain_answer_about_the_login_never_opens_a_form(self):
        self.assertEqual(await self.login.submit("local", await self.ready("local"), fields()), "signed-in")
        self.go.down = ("/loans",)
        self.assertEqual(await self.login.prepare("local"), {"state": "unknown"})
        self.assertEqual(self.go.logins, 1)


class StayingSignedIn(SignInFixture):
    """The library ends every login after a while. Only Log ud ends it here."""

    def setUp(self):
        super().setUp()
        self.remembered = lambda: (self.remote.profile.home / "credentials.json").exists()

    async def by_hand(self):
        await self.guest()
        self.assertEqual(await self.login.submit(OWNER, await self.ready(), fields()), "signed-in")
        await asyncio.gather(*self.s.chores)

    def end(self):
        self.go.patrons.clear()
        self.go.sessions.clear()

    async def test_nobody_notices_that_the_library_has_ended_the_login(self):
        await self.by_hand()
        self.end()
        before = await self.status()
        shelf = json.loads((await self.s.books(Mock(query={"refresh": "1"}))).body)
        self.assertEqual({book["id"] for book in shelf["books"]}, {BOOK["id"], OTHER["id"]})
        self.assertEqual(await self.status(), before)
        self.assertEqual((self.account, self.s.guest_at, self.go.logins), (SIGNED_IN, 0, 2))
        # The next loan opens with the new login.
        self.assertEqual((await self.start()).status, 200)
        self.assertTrue(await self.playing())

    async def test_a_story_and_its_queue_go_on_while_the_login_is_renewed(self):
        await self.by_hand()
        self.assertEqual((await self.start()).status, 200)
        page, old = self.page, set(self.go.patrons)
        await self.move(610)
        with patch("library.RENEWAL", 0):
            await self.s.stay()
        await asyncio.gather(*self.s.chores)
        self.assertEqual(self.go.logins, 2)
        self.assertIs(self.page, page)
        self.assertTrue(await self.playing())
        self.assertEqual((await self.status())["position"], 610)
        self.go.patrons -= old
        self.go.sessions = {session for session in self.go.sessions if session.rsplit("-", 1)[0] not in old}
        self.assertEqual((await self.start(OTHER)).status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual(self.go.opened, [LOAN, OTHER_LOAN])

    async def test_trouble_while_it_is_renewed_changes_nothing(self):
        await self.by_hand()
        for trouble in (dict(reject="sevua"), dict(reject="bonfd"), dict(down=("login.bib.dk",)), dict(down=(SITE,))):
            with self.subTest(trouble=trouble), patch("library.RENEWAL", 0), patch.multiple(self.go, **trouble):
                before = await self.status()
                await self.s.stay()
                self.assertEqual(await self.status(), before)
                self.assertEqual(self.account, SIGNED_IN)
                self.assertTrue(self.s.cache and self.remembered())
                self.assertEqual(self.s.reported, "unavailable" if SITE in trouble.get("down", ()) else "ready")

    async def test_the_library_is_away_when_the_login_ends(self):
        await self.by_hand()
        self.end()
        self.s.account.save({"name": NAME, "expires": time.time() - 1})
        with patch.object(self.go, "reject", "sevua"):
            with patch("library.RENEWAL", 0):
                await self.s.stay()
            self.assertEqual(self.go.logins, 2)
            self.assertEqual(await self.login.prepare(OWNER), {"state": "unknown"})
            self.assertFalse((await self.status())["guest"])
            # Nobody has to sign in, but somebody can sign out.
            self.assertEqual(self.account, {"signedIn": True, "account": None})
        self.assertEqual(await self.login.prepare(OWNER), {"state": "signed-in"})
        self.assertEqual(self.account, SIGNED_IN)

    async def refused(self):
        """The library has ended the login, and does not let the app in again."""
        self.end()
        self.s.account.clear()
        with patch.object(self.go, "reject", "bonfd"):
            self.assertEqual(await self.login.account(fresh=True), "guest")
        self.assertTrue(self.remembered())

    async def test_after_a_refusal_somebody_can_sign_in_or_out(self):
        await self.by_hand()
        await self.refused()
        # The app tries once more later, so this is not yet a guest.
        self.assertEqual(self.account, {"signedIn": True, "account": None})
        # The helper may have the login that the library has just refused.
        self.s.guest_at = 0
        self.assertEqual(await self.login.prepare("local"), {"state": "manual"})
        self.assertEqual(self.go.logins, 2)
        self.assertEqual(await self.login.submit(OWNER, await self.ready(), fields()), "signed-in")
        self.assertEqual(self.account, SIGNED_IN)
        await self.refused()
        self.assertEqual((await self.login.logout(OWNER))["state"], "signed-out")
        self.assertEqual((self.account, self.remembered()), (GUEST, False))

    async def test_the_helper_does_not_go_on_where_the_app_has_given_up(self):
        await self.by_hand()
        await self.refused()
        self.assertFalse(self.login.incomplete.exists())
        with patch.object(self.go, "reject", "bonfd"), patch("library.PATIENCE", 0):
            self.assertEqual(await self.login.account(fresh=True), "guest")
        self.assertEqual((self.account, self.remembered()), (GUEST, False))
        self.assertEqual(await self.login.prepare("local"), {"state": "manual"})
        self.assertEqual(self.go.logins, 3)
        self.assertEqual(await self.login.submit(OWNER, await self.ready(), fields()), "signed-in")
        self.assertFalse(self.login.incomplete.exists())

    async def test_a_page_that_promises_not_to_keep_the_login_is_taken_at_its_word(self):
        """One that was opened before version 2.2 can stay open during the update."""
        for more in ({}, dict(remember="true"), dict(remember=True)):
            with self.subTest(more=more):
                await self.by_hand()
                await self.refused()
                ticket = (await self.call(action="prepare"))["ticket"]
                reply = await self.call(action="submit", ticket=ticket, **fields(), **more)
                self.assertEqual((reply, self.account), ({"state": "signed-in"}, SIGNED_IN))
                # Nor does the app go on with the one it had before.
                self.assertEqual(self.remembered(), more == dict(remember=True))

    async def test_signing_out_ends_it_for_good(self):
        await self.by_hand()
        self.assertTrue(self.remembered())
        self.assertEqual((await self.login.logout(OWNER))["state"], "signed-out")
        self.assertFalse(self.remembered())
        self.assertEqual(await self.login.account(fresh=True), "guest")
        with patch("library.RENEWAL", 0):
            await self.s.stay()
        self.assertEqual((self.account, self.go.logins, self.go.patrons), (GUEST, 1, set()))

    async def test_the_helper_hands_over_a_login_that_the_app_cannot_renew(self):
        # Somebody signed in before the app could remember a login.
        self.assertEqual((self.account, self.remembered()), (SIGNED_IN, False))
        self.assertEqual(await self.login.prepare(OWNER), {"state": "signed-in"})
        self.s.sleep_until = time.time() + 900
        self.assertEqual(await self.login.prepare("local"), {"state": "busy"})
        self.s.sleep_until = None
        with patch.object(self.go, "reject", "bonfd"):
            self.assertEqual(await self.login.submit("local", await self.ready("local"), fields()), "unknown")
        # The login of now lasts, and nobody sends the refused one again.
        self.assertEqual((self.account, self.remembered()), (SIGNED_IN, False))
        for _ in range(2):
            self.assertEqual(await self.login.account(fresh=True), "signed-in")
            self.assertEqual(await self.login.prepare("local"), {"state": "manual"})
        self.login.incomplete.unlink()
        self.assertEqual(await self.login.submit("local", await self.ready("local"), fields()), "signed-in")
        self.assertEqual((self.account, self.remembered()), (SIGNED_IN, True))
        self.assertEqual(await self.login.prepare("local"), {"state": "signed-in"})
        self.assertEqual(self.go.logins, 2)


class NextListener(SignInFixture):
    """Somebody signs in while the profile still holds the story of the one before."""

    async def next_listener(self):
        login = Login()
        await login.open((await self.catalogue.site())["login"])
        self.assertTrue(await login.submit(USER, PIN))
        self.s.invalidate_library()
        await self.s.adopt(login)
        await self.s.library()

    async def paused(self):
        self.assertEqual((await self.start()).status, 200)
        await self.move(610)
        await self.event("playing", "paused")

    async def test_nobody_goes_on_with_the_previous_listeners_loan(self):
        await self.paused()
        # The next one has borrowed the same recording.
        self.go.loans[0]["id"] = "loan-2001"
        self.go.recordings["loan-2001"] = self.go.recordings[LOAN]
        await self.next_listener()
        # A tap on the speaker says nothing about who is listening.
        await self.event("paused", "playing")
        self.assertFalse(await self.playing() or self.s.link.player)
        self.assertEqual(self.go.opened, [LOAN])
        self.assertEqual((await self.play("resume", output=NEST))[0], 200)
        self.assertEqual((self.go.opened, await self.played()), ([LOAN, "loan-2001"], [605]))

    async def test_who_signs_in_again_keeps_the_player(self):
        await self.paused()
        await self.next_listener()
        await self.event("paused", "playing")
        self.assertTrue(await self.playing())
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual((self.go.opened, await self.played()), ([LOAN], [0, 610]))

    async def test_nothing_opened_for_one_listener_starts_for_the_next(self):
        async def session():
            """Whose login GO!'s page has."""
            cookies = {c["name"]: c["value"] for c in await self.page.context.cookies()}
            return cookies["SSESSexample"], cookies["go-session.0"]

        _, reply = await self.play("prepare", intent="loan", id=BOOK["id"], output=NEST)
        await until(lambda: self.go.opened)
        await self.next_listener()
        await self.refuse(dict(action="loan", id=BOOK["id"], output=NEST, ticket=reply["ticket"]), 409, "changed")
        await asyncio.gather(*self.s.chores)
        self.assertEqual((await session())[0], "patron-1")
        start = await self.held("checkoutId=", self.start(OTHER))
        await self.next_listener()
        answer = await start
        self.assertEqual((answer.status, json.loads(answer.body)), (409, {"error": "changed"}))
        self.release()
        await asyncio.gather(*self.s.chores)
        self.assertIsNone(self.s.current)
        self.assertFalse(await self.page.locator("wdb-player-bar").count())
        self.assertEqual((await self.start()).status, 200)
        own = {c["name"]: c["value"] for c in self.s.go.cookies()}
        self.assertEqual(await session(), ("patron-2", own["go-session.0"]))


class SigningOut(SignInFixture):
    def leave_logins(self):
        """Fill the folder of Firefox as GO!'s page and its player do. Return what is left of it."""
        folder = self.remote.profile.home / "profile"
        for part in ("ls", "idb"):
            (folder / f"storage/default/https+++{SITE}" / part).mkdir(parents=True)
        (folder / "cookies.sqlite").touch()
        return lambda: sorted(path.name for path in (*folder.glob("*.sqlite"), *folder.glob("storage/default/*/*")))

    async def logout_during_story(self, playing):
        self.assertEqual((await self.start()).status, 200)
        await self.move(175)
        if not playing:
            await self.play("pause")
        self.s.sleep_until = time.time() + 900
        self.s.queue.edit("add", OTHER["id"], self.s.cache[OTHER["id"]])
        browser, page, logins = self.remote.browser, self.page, self.leave_logins()
        self.assertEqual(await self.login.prepare("local"), {"state": "busy"})
        self.assertEqual(await self.call(action="prepare"), {"state": "signed-in"})
        self.assertEqual((await self.playing(), len(self.s.queue.items)), (playing, 1))
        self.assertIsNotNone(self.s.sleep_until)
        self.assertEqual(self.account, SIGNED_IN)
        self.assertEqual(await self.call(action="logout"), {"state": "signed-out", "stopped": True})
        self.assertEqual(self.account, GUEST)
        self.assertEqual((self.go.logouts, self.go.patrons), (1, set()))
        # Firefox has ended, with the login of its player. GO! still knows the device.
        self.assertTrue(page.is_closed() and browser.starting.done())
        self.assertEqual(logins(), ["ls"])
        self.assertEqual(self.saved(), 175)
        self.assertIsNone(self.s.current or self.s.link.player or self.s.sleep_until or self.s.page
                          or self.remote.browser)
        self.assertFalse(self.s.queue.items or self.s.cache)
        self.assertEqual(self.login.generation, 1)
        await self.login.cancel(OWNER, await self.ready())
        # The library answers as to any other visitor, and no request carries the old login.
        self.assertFalse(list(self.s.go.browser.jar))

    async def test_logout_while_playing(self):
        await self.logout_during_story(True)

    async def test_logout_while_paused(self):
        await self.logout_during_story(False)

    async def test_failed_bookmark_write_reports_the_error_but_still_signs_out(self):
        await self.start()
        await self.move(175)
        with patch.object(self.s.marks, "save", return_value=False) as save:
            self.assertEqual(await self.call(action="logout"),
                             {"state": "signed-out", "stopped": True, "saveError": True})
            save.assert_called()
        self.assertFalse(self.go.patrons)

    async def test_every_phone_is_a_guest_while_the_login_ends(self):
        self.lend_sample()
        self.assertEqual((await self.start()).status, 200)
        logins = self.leave_logins()
        ending = await self.held("/auth/logout", self.login.logout(OWNER))
        self.assertEqual((self.account, self.s.cache, self.remote.browser, logins()), (GUEST, {}, None, ["ls"]))
        self.assertEqual(await self.login.account(), "guest")
        # GO! still knows the login, but the next Firefox must not get it.
        self.assertTrue(self.go.patrons)
        self.assertEqual((await self.play("preview", id=BOOK["id"], output=NEST))[0], 200)
        self.assertFalse(await self.page.context.cookies())
        self.release("/auth/logout")
        self.assertEqual(await ending, {"state": "signed-out", "stopped": True})
        self.assertFalse(self.go.patrons)
        self.assertTrue(await self.playing())

    async def test_the_story_ends_even_if_nobody_waits_for_it(self):
        self.assertEqual((await self.start()).status, 200)
        await self.move(175)
        logins, real = self.leave_logins(), asyncio.timeout
        async with self.remote.lock:
            with patch("signin.asyncio.timeout", lambda seconds: real(seconds and seconds / 200)):
                self.assertEqual(await self.call(action="logout"), {"state": "unknown"})
            self.assertEqual((self.account, await self.playing()), (GUEST, True))
        await asyncio.gather(*self.s.chores)
        self.assertIsNone(self.s.current or self.remote.browser)
        self.assertEqual((self.saved(), logins()), (175, ["ls"]))

    async def test_logout_without_firefox_also_forgets_the_login_of_its_player(self):
        logins = self.leave_logins()
        self.assertIsNone(self.remote.browser)
        self.assertEqual(await self.call(action="logout"), {"state": "signed-out", "stopped": True})
        self.assertEqual(logins(), ["ls"])

    async def test_the_first_loan_after_a_login_waits_for_gos_page_to_sign_in(self):
        self.lend_sample()
        await self.guest()
        await self.s.tidy()
        self.assertEqual((await self.play("preview", id=BOOK["id"], output=NEST))[0], 200)
        self.assertFalse(await self.page.context.cookies())
        self.assertEqual(await self.login.submit(OWNER, await self.ready(), fields()), "signed-in")
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual({c["name"] for c in await self.page.context.cookies()},
                         {c["name"] for c in self.s.go.cookies()})

    async def test_logout_during_loading_cancels_the_pending_start(self):
        opening = await self.held("checkoutId=", self.start())
        ending = asyncio.create_task(self.call(action="logout"))
        self.assertEqual(json.loads((await opening).body), {"error": "changed"})
        self.release()
        self.assertEqual(await ending, {"state": "signed-out", "stopped": True})
        self.assertIsNone(self.s.page or self.remote.browser)
        self.assertFalse(self.go.patrons)

    async def test_refused_logout_leaves_the_player_alone(self):
        await self.start()
        async with self.login.lock:
            self.assertEqual(await self.call(action="logout"), {"state": "busy"})
        self.assertTrue(await self.playing())
        self.assertEqual(self.login.generation, 0)

    async def test_logout_needs_same_origin_and_ends_the_login_here_without_an_answer(self):
        with self.assertRaises(web.HTTPForbidden):
            await self.call(action="logout", headers={"Origin": "https://other.invalid"})
        self.assertEqual(self.go.logouts, 0)
        self.go.down = ("/auth/logout",)
        self.assertEqual(await self.call(action="logout"), {"state": "signed-out", "stopped": True})
        self.assertFalse(list(self.s.go.browser.jar))
        self.assertEqual((self.login.generation, self.account), (1, GUEST))
        self.assertTrue(self.s.guest_at)

    async def test_a_read_under_way_during_logout_cannot_bring_the_login_back(self):
        for part in ("/loans", "/fbi", "/auth/session"):
            with self.subTest(part=part):
                self.go.sign_in(self.s.go.browser.jar)
                self.s.account.clear()
                self.catalogue.editions.clear()
                await self.s.go.renew(self.s.go.renewals)
                reading = await self.held(part, self.login.account(fresh=True))
                self.login.generation = 0
                self.assertEqual((await self.login.logout(OWNER))["state"], "signed-out")
                self.release(part)
                self.assertEqual(await reading, "unknown")
                self.assertEqual(self.account, GUEST)
                self.assertFalse(self.s.cache or list(self.s.go.browser.jar))
                self.assertFalse((self.remote.profile.home / "library.json").exists())

    async def test_explicit_logout_dismisses_my_open_form(self):
        await self.guest()
        ticket = await self.ready()
        self.assertEqual(await self.call(action="logout"), {"state": "signed-out", "stopped": True})
        self.assertFalse(self.login.active)
        self.assertEqual(await self.login.submit(OWNER, ticket, fields()), "expired")
        self.assertEqual(self.go.logins, 0)


class Idle(SignInFixture):
    async def test_detached_pause_is_busy_until_stop(self):
        self.lend_sample()
        await self.play("preview", id=BOOK["id"], output=NEST)
        await self.play("pause")
        await self.event("paused", "away")
        self.assertFalse(await self.playing() or self.s.link.player)
        self.assertFalse(await self.s.idle())
        self.assertEqual(await self.login.prepare("local"), {"state": "busy"})
        await self.play("stop")
        self.assertTrue(await self.s.idle())
        await self.play("pause")
        self.assertFalse(await self.s.idle())
        # Once its player has ended, only the place on the shelf is left.
        await self.remote.sleep()
        self.assertIsInstance(self.s.page, Rest)
        self.assertTrue(await self.s.idle())

    async def test_a_paused_story_can_close_without_its_queue_or_timer(self):
        await self.start()
        self.assertFalse(await self.s.idle(paused=True))
        await self.play("pause")
        await self.event("paused", "away")
        self.assertFalse(await self.s.idle())
        self.assertTrue(await self.s.idle(paused=True))
        for name, value in (("sleep_until", time.time() + 900), ("loading", True), ("need_pause", True)):
            with patch.object(self.s, name, value):
                self.assertFalse(await self.s.idle(paused=True))
        self.s.queue.items.append({"id": "next"})
        self.assertFalse(await self.s.idle(paused=True))
        self.s.queue.items.clear()
        self.s.link.bind(NEST)
        self.assertFalse(await self.s.idle(paused=True))
        self.s.link.bind(None)
        async with self.remote.lock:
            self.assertFalse(await self.s.idle(paused=True))
        self.assertTrue(await self.s.idle(paused=True))


if __name__ == "__main__":
    unittest.main()
