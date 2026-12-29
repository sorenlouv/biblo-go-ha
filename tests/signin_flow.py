"""Drive the real headless Firefox and both login entry points against fake sites only."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "biblo_player"))
from playwright.async_api import async_playwright
from aiohttp import web
from aiohttp.test_utils import TestServer
from bookmarks import Bookmarks
import loans
import main
from main import Remote
from playback import BOOK, EDITION, NEST, OTHER, PLAYER, library
from policy import HOME, PROFILE_URL
from signin import SignIn, PROVIDER

GUEST = """<button data-cy="profile-button" aria-label="Login">Login</button>
<button data-cy="login-sheet-adgangsplatformen-button" onclick="location.href='https://login.bib.dk/login'">Log ind</button>"""
PROFILE = """<button data-cy="profile-button" aria-label="Tilgå profilsiden">Profil</button>
<h1>Min side</h1><div data-cy="loan-slider">Du har ikke lånt noget endnu</div>"""
FORM = """<form method="post" action="/login/fixture">
<input id="libraryid-input" type="hidden" name="agency" value="700000">
<input id="libraryname-input" type="hidden" name="libraryName" value="Testby">
<input id="userid-input" type="text" name="loginBibDkUserId">
<input id="pin-input" type="password" name="pincode">
<button id="borchk-submit" type="submit">Log ind</button></form>"""
USER = "ingress:demo"
COOKIE = dict(name="SSESSexample", value="example", url=HOME, httpOnly=True)


def fixture_fields():
    return dict(user="fixture-id", pin="fixture-code")


class Flow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("settings.HOMES", Path(home)))
        Path(home, "1").mkdir()
        self.pw = pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        self.browser = await pw.firefox.launch()
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context(service_workers="block")
        self.logged = self.reject = False
        self.posts = 0
        self.logouts = 0
        self.form = FORM
        self.remote = Remote(self.context, Mock())
        self.login = self.remote.signin
        self.player = main.Player(self.remote.profile)
        self.player.remote = self.remote
        await self.context.route("**/*", self.fixture)
        self.page = await self.context.new_page()
        await self.page.goto(HOME)
        self.context.set_default_timeout(1200)
        self.remote.shelf.guest_at = time.monotonic()

    async def fixture(self, route):
        req = route.request
        if req.method == "POST":
            self.posts += 1
            if (not self.reject and req.url == PROVIDER + "/login/fixture" and
                    req.post_data_json.get("pincode") == "fixture-code" and
                    req.post_data_json.get("loginBibDkUserId") == "fixture-id"):
                self.logged = True
                # The library sets its cookie without an end.
                await req.frame.page.context.add_cookies([COOKIE])
                return await route.fulfill(content_type="text/html", body=f"<script>location.replace('{HOME}')</script>")
            return await route.fulfill(content_type="text/html", body="Account prompt")
        if req.url == PROVIDER + "/login":
            html = self.form
        elif req.url in (HOME, PROFILE_URL):
            html = PROFILE if self.logged else GUEST
        elif req.url == HOME + "auth/session" and self.logged:
            return await route.fulfill(json=dict(isLoggedIn=True, expires="2099-01-01T00:00:00.000Z",
                                                 user=dict(name="Liv Søndergaard")))
        else:
            return await route.abort()
        await route.fulfill(content_type="text/html; charset=utf-8", body=html)

    async def ready(self, owner=USER):
        result = await self.login.prepare(owner)
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["library"], "Testby")
        self.assertEqual(self.remote.tabs, [self.page])
        self.assertEqual(len(self.remote.shelf.hidden), 1)
        return result["ticket"]

    def request(self, data):
        request = Mock(remote="172.30.32.2", content_type="application/json",
                       headers={"X-Remote-User-Name":"demo", "X-Biblo":"1",
                                "Origin":"https://ha.example", "X-Forwarded-Host":"ha.example",
                                "X-Forwarded-Proto":"https"})
        async def body():
            return data.copy()
        request.json = body
        return request

    async def call(self, **data):
        response = await main.ingress(self.request(data), self.remote.login)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotIn("fixture-", response.text)
        return json.loads(response.text)

    async def test_native_flow_uses_real_profile_even_without_loans(self):
        result = await self.call(action="prepare")
        ticket = result["ticket"]
        self.assertEqual(self.remote.tabs, [self.page])
        self.assertEqual((await self.login.prepare("local"))["state"], "busy")
        self.assertEqual(await self.login.submit("local", ticket, fixture_fields()), "expired")
        action = dict(action="submit", ticket=ticket, **fixture_fields())
        self.assertEqual(await self.call(**action), {"state":"signed-in"})
        self.assertEqual(self.remote.shelf.reported, "empty")
        self.assertEqual(self.player.login(), {"signedIn":True, "account":"Liv Søndergaard"})
        # The login outlives the browser, and ends when the library says so.
        cookie, = await self.context.cookies(HOME)
        self.assertGreater(cookie["expires"], time.time() + 7 * 86400)
        self.assertNotIn("Liv", (await self.remote.status(None)).text)
        self.assertNotIn("Liv", str(await self.remote.room()))
        self.assertEqual(await self.call(**action), {"state":"expired"})
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.context.pages, [self.page])
        self.assertEqual(self.page.url, HOME)
        self.assertFalse(self.login.active)
        self.assertEqual(self.login.generation, 1)
        self.remote.shelf.rescue.send.assert_not_called()

    async def test_login_survives_a_restart_but_not_a_sign_out(self):
        async def launch():
            context = await self.pw.firefox.launch_persistent_context(
                self.remote.profile.home / "profile", service_workers="block")
            await context.route("**/*", self.fixture)
            remote = Remote(context, Mock())
            await remote.page.goto(HOME)
            return remote

        remote = await launch()
        remote.shelf.guest_at = time.monotonic()
        ticket = (await remote.signin.prepare(USER))["ticket"]
        self.assertEqual(await remote.signin.submit(USER, ticket, fixture_fields()), "signed-in")
        # The library may repeat its cookie without an end at any time.
        await remote.context.add_cookies([COOKIE])
        await main.finish(remote)
        remote = await launch()
        self.assertEqual([c["value"] for c in await remote.context.cookies(HOME)], ["example"])
        self.assertEqual(remote.shelf.account.load()["name"], "Liv Søndergaard")
        self.assertEqual((await remote.signin.logout(USER))["state"], "signed-out")
        await main.finish(remote)
        remote = await launch()
        self.assertEqual(await remote.context.cookies(HOME), [])
        self.assertIsNone(remote.shelf.account.load())
        await main.finish(remote)

    async def test_native_http_login_uses_the_same_headless_provider(self):
        async def submit(data):
            request = self.request(data)
            request.headers.update({"X-Forwarded-Proto":"http", "X-Forwarded-Host":"ha.example:8123",
                                    "Origin":"http://ha.example:8123"})
            response = await main.ingress(request, self.remote.login)
            return json.loads(response.text)

        result = await submit(dict(action="prepare"))
        ticket = result["ticket"]
        result = await submit(dict(action="submit", ticket=ticket, **fixture_fields()))
        self.assertEqual(result, {"state":"signed-in"})
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.context.pages, [self.page])
        self.assertFalse(self.login.active)

    async def test_http_rejects_cross_origin_login(self):
        for origin in ("http://other.invalid", "http://ha.example:8123", "https://ha.example", "null"):
            request = self.request({"action":"prepare"})
            request.headers.update({"X-Forwarded-Proto":"http", "Origin":origin})
            with self.assertRaises(web.HTTPForbidden):
                await main.ingress(request, self.remote.login)
        self.assertFalse(self.login.active)

    async def test_require_supervisor_same_origin_and_json(self):
        for key, value in [("X-Remote-User-Name", "other"), ("X-Forwarded-Proto", "http"),
                           ("Origin", "https://other.invalid"), ("Sec-Fetch-Site", "cross-site"),
                           ("Origin","null"), ("X-Biblo","0")]:
            request = self.request({"action":"prepare"})
            request.headers[key] = value
            with self.assertRaises(web.HTTPForbidden):
                await main.ingress(request, self.remote.login)
        self.assertFalse(self.login.active)

    async def test_unfamiliar_or_replaced_form_is_never_submitted(self):
        for edit in ['form.action="https://other.invalid/"', 'form.method="get"',
                     'form.querySelector("button").formAction="/any"',
                     'form.querySelector("[name=agency]").value="700001"',
                     'form.outerHTML=form.outerHTML', 'form.querySelector("#pin-input").disabled=true']:
            ticket = await self.ready()
            await self.login.pending.form.evaluate("form => {" + edit + "}")
            self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "expired")
        self.assertEqual(self.posts, 0)
        self.assertEqual(self.context.pages, [self.page])
        self.form = FORM.replace('type="password"', 'type="text"')
        self.assertEqual(await self.login.prepare("local"), {"state":"unknown"})
        self.assertFalse(self.login.incomplete.exists())

    async def test_cancellation_and_activity_after_prepare(self):
        ticket = await self.ready()
        await self.login.cancel(USER, ticket)
        self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "expired")
        for field in ("loading", "prepared", "sleep_until", "save_error"):
            ticket = await self.ready("local")
            with patch.object(self.remote.shelf, field, True):
                self.assertEqual(await self.login.submit("local", ticket, fixture_fields()), "expired")
                self.assertEqual(await self.login.prepare("local"), {"state":"busy"})
        ticket = await self.ready()
        self.remote.shelf.clear_library()
        self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "expired")
        self.assertEqual(self.posts, 0)
        self.assertEqual(self.context.pages, [self.page])

    async def test_manual_login_works_during_a_preview(self):
        shelf = self.remote.shelf
        await self.page.set_content(PLAYER)
        await self.page.evaluate("toggle.click()")
        shelf.current = dict(BOOK, sample=True)
        shelf.bound_page, shelf.bound_url = self.page, self.page.url
        self.assertEqual(await self.login.prepare("local"), {"state":"busy"})
        result = await self.call(action="prepare")
        self.assertEqual(await self.call(action="submit", ticket=result["ticket"], **fixture_fields()),
                         {"state":"signed-in"})
        self.assertEqual(await self.page.evaluate("toggle.ariaLabel"), "Pause")
        self.assertEqual(self.posts, 1)

    async def logout(self):
        # Use a loopback server for real HTTP redirects. Playwright's route
        # interception only sees the first request in a redirect chain.
        async def handle(request):
            if request.path == "/auth/logout":
                self.logouts += 1
                if not self.reject:
                    self.logged = False
                raise web.HTTPFound("/")
            if request.path == "/user/profile" and not self.logged:
                raise web.HTTPFound("/")
            return web.Response(text=PROFILE if self.logged else GUEST, content_type="text/html")

        app = web.Application()
        app.router.add_get("/{path:.*}", handle)
        async with TestServer(app) as server:
            home = str(server.make_url("/"))
            await self.context.route(home + "**", lambda route: route.continue_())
            with patch("signin.HOME", home):
                return await self.call(action="logout")

    async def logout_during_story(self, playing):
        self.logged = True
        shelf = self.remote.shelf
        shelf.marks = Bookmarks(self.login.incomplete.with_name("test.sqlite"))
        await self.page.set_content(PLAYER)
        await self.page.evaluate('slider.setAttribute("aria-valuenow", "175")')
        if playing:
            await self.page.evaluate("toggle.click()")
        shelf.current = dict(BOOK, sample=False)
        shelf.bound_page, shelf.bound_url, shelf.edition = self.page, self.page.url, EDITION
        shelf.link.bind(NEST)
        shelf.guest_at = 0
        shelf.cache = library()
        shelf.sleep_until = time.time() + 900
        shelf.queue.edit("add", OTHER["id"], shelf.cache[OTHER["id"]])
        self.assertEqual(await self.login.prepare("local"), {"state":"busy"})
        with patch.object(loans, "get_loans", return_value=library()), \
                patch.object(loans, "login", return_value=dict(name="Liv Søndergaard", expires=None)):
            self.assertEqual(await self.call(action="prepare"), {"state":"signed-in"})
        self.assertEqual(await self.page.evaluate("toggle.ariaLabel"), "Pause" if playing else "Afspil")
        self.assertEqual(len(shelf.queue.items), 1)
        self.assertIsNotNone(shelf.sleep_until)
        self.assertEqual(self.player.login(), {"signedIn":True, "account":"Liv Søndergaard"})
        self.assertEqual(await self.logout(), {"state":"signed-out", "stopped":True})
        self.assertEqual(self.player.login(), {"signedIn":False, "account":None})
        self.assertEqual(self.logouts, 1)
        self.assertTrue(self.page.is_closed())
        self.assertEqual(self.context.pages, self.remote.tabs)
        self.assertEqual(len(self.remote.tabs), 1)
        self.assertEqual(shelf.marks.load(BOOK["id"], EDITION)["position"], 175)
        self.assertIsNone(shelf.current)
        self.assertIsNone(shelf.link.player)
        self.assertIsNone(shelf.sleep_until)
        self.assertFalse(shelf.queue.items or shelf.cache)
        self.assertEqual(self.login.generation, 1)
        self.page = self.remote.page
        await self.page.goto(HOME)
        self.assertEqual(self.posts, 0)
        await self.login.cancel(USER, await self.ready())

    async def test_logout_while_playing(self):
        await self.logout_during_story(True)

    async def test_logout_while_paused(self):
        await self.logout_during_story(False)

    async def test_failed_bookmark_write_reports_the_error_but_still_signs_out(self):
        shelf = self.remote.shelf
        shelf.guest_at = 0
        self.logged = True
        await self.page.set_content(PLAYER)
        await self.page.evaluate('slider.setAttribute("aria-valuenow", "175"); toggle.click()')
        shelf.current = dict(BOOK, sample=False)
        shelf.bound_page, shelf.bound_url, shelf.edition = self.page, self.page.url, EDITION
        with patch.object(shelf.marks, "save", return_value=False) as save:
            self.assertEqual(await self.logout(), {"state":"signed-out", "stopped":True, "saveError":True})
            save.assert_called_once()
        self.assertTrue(self.page.is_closed())
        self.assertFalse(self.logged)

    async def test_logout_during_loading_cancels_the_pending_start(self):
        self.logged = True
        shelf = self.remote.shelf
        shelf.loading = True
        self.assertEqual(await self.logout(), {"state":"signed-out", "stopped":True})
        self.assertTrue(shelf.cancelled)
        self.assertTrue(self.page.is_closed())

    async def test_refused_logout_leaves_the_player_alone(self):
        await self.page.set_content(PLAYER)
        await self.page.evaluate("toggle.click()")
        async with self.login.lock:
            self.assertEqual(await self.call(action="logout"), {"state":"busy"})
        self.assertEqual(await self.page.evaluate("toggle.ariaLabel"), "Pause")
        self.assertEqual(self.login.generation, 0)

    async def test_logout_needs_same_origin_and_ends_the_login_here_without_an_answer(self):
        self.logged = self.reject = True
        await self.context.add_cookies([dict(name="SSESSexample", value="example", url=HOME)])
        request = self.request({"action":"logout"})
        request.headers["Origin"] = "https://other.invalid"
        with self.assertRaises(web.HTTPForbidden):
            await main.ingress(request, self.remote.login)
        self.assertEqual(self.logouts, 0)
        self.assertTrue(await self.context.cookies(HOME))
        self.assertEqual(await self.logout(), {"state":"signed-out", "stopped":True})
        self.assertEqual(self.logouts, 1)
        self.assertFalse(await self.context.cookies(HOME))
        self.assertEqual(self.login.generation, 1)
        self.assertTrue(self.remote.shelf.guest_at)

    async def test_local_success_skips_repeat_and_rejected_attempt_survives_restart(self):
        self.reject = True
        ticket = await self.ready("local")
        with patch.object(self.login.pending.page, "wait_for_url", side_effect=TimeoutError):
            fields = fixture_fields()
            self.assertEqual(await self.login.submit("local", ticket, fields), "unknown")
            self.assertFalse(fields)
        self.login = SignIn(self.remote)
        self.assertEqual(await self.login.prepare("local"), {"state":"manual"})
        self.reject = False
        ticket = await self.ready()
        self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "signed-in")
        self.assertFalse(self.login.incomplete.exists())
        self.assertEqual(await self.login.prepare("local"), {"state":"signed-in"})
        self.assertEqual(self.context.pages, [self.page])

    async def test_lost_cancel_is_replaceable_by_same_ingress_user_only(self):
        first = await self.ready()
        self.assertEqual(await self.login.prepare("ingress:other"), {"state":"busy"})
        second = await self.ready()
        self.assertNotEqual(first, second)
        await self.login.cancel(USER, first)
        self.assertEqual(await self.login.submit(USER, first, fixture_fields()), "expired")
        self.assertEqual(self.login.pending.ticket, second)
        self.assertEqual(await self.call(action="cancel", ticket=second), {"state":"cancelled"})
        self.assertFalse(self.login.active)
        self.assertEqual(self.context.pages, [self.page])
        self.assertEqual(self.posts, 0)

    async def test_profile_read_ending_during_logout_cannot_bring_the_login_back(self):
        shelf = self.remote.shelf

        async def sign_out(page):
            shelf.clear_library()
            await self.context.clear_cookies()
            return dict(name="Liv Søndergaard", expires=None)

        await self.context.add_cookies([dict(name="SSESSexample", value="example", url=HOME)])
        with patch.object(loans, "get_loans", return_value=library()), patch.object(loans, "login", sign_out):
            self.assertEqual(await self.login.account(fresh=True), "unknown")
        self.assertEqual(self.player.login(), {"signedIn":False, "account":None})
        self.assertFalse(await self.context.cookies(HOME))

    async def test_a_loan_list_opened_during_logout_cannot_bring_the_login_back(self):
        self.logged = True
        await self.context.add_cookies([COOKIE])
        shelf, opened, read = self.remote.shelf, asyncio.Event(), asyncio.Event()
        cookies = self.context.cookies

        async def slowly(*args):
            found = await cookies(*args)
            if found and not opened.is_set():
                opened.set()
                await read.wait()
            return found

        async def session(page):
            return dict(name="Liv Søndergaard", expires=None)

        async def handle(route):
            # Another phone opens its loans while GO! signs out, and reads the
            # login's cookie just before this phone clears it.
            other = asyncio.create_task(shelf.library(force=True))
            self.addAsyncCleanup(asyncio.gather, other, return_exceptions=True)
            await opened.wait()
            asyncio.get_running_loop().call_later(.3, read.set)
            await route.abort()

        await self.context.route("**/auth/logout", handle)
        with (patch.object(loans, "get_loans", return_value=library()), patch.object(loans, "login", session),
              patch.object(self.context, "cookies", slowly)):
            self.assertEqual((await self.login.logout(USER))["state"], "signed-out")
        self.assertTrue(read.is_set())
        self.assertFalse(await self.context.cookies(HOME))
        self.assertEqual(self.player.login(), {"signedIn":False, "account":None})
        await main.finish(self.remote)

    async def test_explicit_logout_dismisses_my_open_form(self):
        ticket = await self.ready()
        self.assertEqual(await self.logout(), {"state":"signed-out", "stopped":True})
        self.assertFalse(self.login.active)
        self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "expired")
        self.assertEqual(self.posts, 0)
        self.assertEqual(self.context.pages, self.remote.tabs)

    async def test_failed_native_submission_leaves_retry_to_the_parent(self):
        ticket = await self.ready()
        self.reject = True
        with patch.object(self.login.pending.page, "wait_for_url", side_effect=TimeoutError):
            self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "unknown")
        self.assertEqual(await self.login.prepare("local"), {"state":"manual"})
        self.reject = False
        ticket = await self.ready()
        self.assertEqual(await self.login.submit(USER, ticket, fixture_fields()), "signed-in")
        self.assertFalse(self.login.incomplete.exists())

    async def test_catalogue_outage_after_confirmed_signin_does_not_lock_next_start(self):
        ticket = await self.ready("local")
        with patch.object(loans, "get_loans", side_effect=loans.LoanError("unmatched")):
            self.assertEqual(await self.login.submit("local", ticket, fixture_fields()), "unknown")
        self.assertTrue(self.logged)
        self.assertEqual(self.posts, 1)
        self.assertFalse(self.login.incomplete.exists())
        self.assertEqual(self.player.login(), {"signedIn":True, "account":"Liv Søndergaard"})
        self.assertEqual(await self.login.account(fresh=True), "signed-in")

    async def test_cancelled_new_page_never_becomes_the_player(self):
        opened, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        create = self.context.new_page

        async def late_page():
            page = await create()
            page.on("close", lambda *_: closed.set())
            opened.set()
            await release.wait()
            return page

        with patch.object(self.context, "new_page", side_effect=late_page):
            task = asyncio.create_task(self.login.prepare(USER))
            await asyncio.wait_for(opened.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.remote.tabs, [self.page])
            release.set()
            await asyncio.wait_for(closed.wait(), 5)
        self.assertEqual(self.context.pages, [self.page])
        self.assertEqual(self.remote.page, self.page)
        self.assertFalse(self.login.active)

    async def test_detached_pause_is_busy_until_stop(self):
        shelf = self.remote.shelf
        shelf.current = {"sample": True, "id": "sample"}
        shelf.bound_page, shelf.bound_url = self.page, self.page.url
        shelf.paused_at = time.monotonic()
        self.assertFalse(await self.login.idle())
        self.assertEqual(await self.login.prepare("local"), {"state":"busy"})
        with patch.object(self.remote, "status", return_value=None):
            await shelf.play(self.request({"action":"stop"}))
            self.assertTrue(await self.login.idle())
            await shelf.play(self.request({"action":"pause"}))
            self.assertFalse(await self.login.idle())

    async def test_a_paused_story_can_close_without_its_queue_or_timer(self):
        shelf = self.remote.shelf
        shelf.current = {"sample": False, "id": "book"}
        shelf.bound_page, shelf.bound_url = self.page, self.page.url
        self.assertFalse(await self.login.idle())
        self.assertTrue(await self.login.idle(paused=True))
        shelf.sleep_until = time.time() + 900
        self.assertFalse(await self.login.idle(paused=True))
        shelf.sleep_until = None
        shelf.queue.items.append({"id": "next"})
        self.assertFalse(await self.login.idle(paused=True))
        shelf.queue.items.clear()
        shelf.link.bind(PLAYER)
        self.assertFalse(await self.login.idle(paused=True))
        shelf.link.bind(None)
        with patch("signin.player_state", return_value=dict(loaded=True, playing=True)):
            self.assertFalse(await self.login.idle(paused=True))

    async def test_cached_loans_are_not_proof_of_login(self):
        shelf = self.remote.shelf
        shelf.cache = {"example": {}}
        shelf.refresh_at = time.monotonic()
        shelf.guest_at = 0
        with patch.object(loans, "get_loans", side_effect=loans.LoanError("login")) as read:
            ticket = await self.ready("local")
            read.assert_awaited_once()
        await self.login.cancel("local", ticket)
        self.assertEqual(self.posts, 0)
        self.assertFalse(shelf.cache)

    async def test_local_confirmed_success_and_unknown_profile(self):
        ticket = await self.ready("local")
        self.assertEqual(await self.login.submit("local", ticket, fixture_fields()), "signed-in")
        self.assertFalse(self.login.incomplete.exists())
        self.assertEqual(self.posts, 1)
        with patch.object(self.remote.shelf, "library", side_effect=loans.LoanError("unmatched")):
            self.assertEqual(await self.login.prepare("local"), {"state":"unknown"})
        self.assertEqual(self.posts, 1)


if __name__ == "__main__":
    unittest.main()
