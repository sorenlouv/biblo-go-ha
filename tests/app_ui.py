"""The whole app in a phone's browser: HA's panel and ingress, the real page and server, and an offline GO!.

The other page suites script the server's replies. Here the page and the server have only each other.
"""
import asyncio
from collections import Counter
import json
import re
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, DummyCookieJar, web
from aiohttp.test_utils import TestServer
from playwright.async_api import expect
from go import NAME
from player import BOOK, NEST, GuardedFixture, Shared, until
from recovery import NATIVE
import main
from settings import PROFILES, SOURCE
from volume_ui import OPTIONS, PANEL, PARENT

INGRESS = "/api/hassio_ingress/secret/"
CAST = NATIVE[NEST]
THIRD = {"id": "work-of:870970-basis:1003", "title": "En ny bog", "edition": "870970-basis:1005"}
PIXEL = '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240"/>'


class AppUI(GuardedFixture):
    async def asyncSetUp(self):
        self.enterContext(patch.object(main, "authorized", side_effect=lambda ip, user, users: user in users))
        await super().asyncSetUp()

        async def read(request):
            # Commands of the test itself come without a request around them.
            return request if isinstance(request, dict) else await main.Remote.input_data(request)

        self.remote.input_data = read
        self.profile = main.Player(PROFILES[0], self.catalogue)
        self.profile.remote = self.remote
        self.app = TestServer(main.application([self.profile]))
        await self.app.start_server()
        self.addAsyncCleanup(self.app.close)
        self.forward = await self.enterAsyncContext(ClientSession(cookie_jar=DummyCookieJar()))
        self.asked, self.waiting = [], {}
        ha = web.Application()
        ha.router.add_get(PANEL, self.panel)
        ha.router.add_route("*", INGRESS + "{path:.*}", self.ingress)
        self.ha = TestServer(ha)
        await self.ha.start_server()
        self.addAsyncCleanup(self.ha.close)
        # Covers come from a test address, and nothing may leave the machine.
        chromium = await Shared.playwright.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        self.addAsyncCleanup(chromium.close)
        self.phone = await chromium.new_context(viewport={"width": 390, "height": 740}, is_mobile=True, has_touch=True)
        self.calls, self.problems = [], []

    # Home Assistant.

    async def panel(self, request):
        registry = {}
        for s in OPTIONS["speakers"]:
            for field, platform, uid in (("player", "music_assistant", "ma_id"), ("cast", "cast", "cast_uuid")):
                registry[s[field]] = dict(entity_id=s[field], platform=platform, unique_id=s[uid])
        page = PARENT.replace("/remote/1/", INGRESS).replace("</script>", f"""
            window.registry = {json.dumps(registry)};
            hass.states = {json.dumps(self.states)};
            hass.callService = (...args) => house(args);
            </script>""", 1)
        return web.Response(text=page, content_type="text/html")

    async def ingress(self, request):
        path = request.match_info["path"]
        self.asked.append(path + ("?" + request.query_string if request.query_string else ""))
        if path in self.waiting:
            await self.waiting[path].wait()
        headers = {k: v for k, v in request.headers.items() if k in ("X-Biblo", "Content-Type", "Origin", "Sec-Fetch-Site")}
        headers.update({"X-Remote-User-Name": "demo", "X-Forwarded-Host": request.host, "X-Forwarded-Proto": "http"})
        async with self.forward.request(request.method, self.app.make_url("/" + path).with_query(request.query_string),
                                        headers=headers, data=await request.read(), allow_redirects=False) as reply:
            kept = {k: v for k, v in reply.headers.items() if k not in ("Content-Length", "Transfer-Encoding", "Date")}
            return web.Response(status=reply.status, headers=kept, body=await reply.read())

    async def house(self, call):
        """What HA does when the page asks the speaker for something."""
        self.calls.append(call)
        _, service, _ = call
        if service == "play_media":
            self.link.replace()
            await self.show("playing")
        elif service in ("media_pause", "media_play"):
            state = "paused" if service == "media_pause" else "playing"
            before = "playing" if state == "paused" else "paused"
            self.link.state(state)
            self.link.cast_state(state)
            await self.show(state)
            await self.event(before, state)
        elif service == "media_stop":
            self.link.state("idle")
            await self.show("idle")

    states = {NEST: dict(state="idle", attributes={}),
              CAST: dict(state="off", attributes=dict(supported_features=152461))}

    async def show(self, state):
        """Let the page see the same speaker as the monitor does."""
        cast = dict(app_name="Music Assistant", app_id="C35B0678", media_title="Biblo GO!", media_content_id=self.link.url,
                    supported_features=20 | 16384, volume_level=.35, is_volume_muted=False)
        states = self.states if state == "idle" else {
            NEST: dict(state=state, attributes=dict(source="Biblo GO!", media_content_id=SOURCE, group_members=[])),
            CAST: dict(state=state, attributes=cast)}
        await self.view.evaluate("states => { hass.states = states; }", states)

    # The phone.

    async def visit(self):
        self.asked.clear()
        self.view = page = await self.phone.new_page()
        page.set_default_timeout(4000)
        page.on("pageerror", lambda error: self.problems.append(str(error)))
        # The page may never ask for something that its own rules forbid.
        page.on("console", lambda line: "Content Security Policy" in line.text and self.problems.append(line.text))
        await page.expose_function("house", self.house)
        await page.goto(str(self.ha.make_url(PANEL)))
        self.ui = page.frame_locator("iframe")
        return page

    async def titles(self, *titles):
        await expect(self.ui.locator("#cards strong")).to_have_text(titles)

    def hold_reply(self, path):
        gate = self.waiting[path] = asyncio.Event()
        self.addCleanup(gate.set)
        return gate

    async def asyncTearDown(self):
        self.assertEqual(self.problems, [])

    async def test_the_first_view_waits_for_nothing(self):
        self.marks.save(BOOK["id"], BOOK["edition"], dict(position=754, duration=7200))
        gate = self.hold_reply("1/status")
        self.hold_reply("1/books")
        await self.visit()
        await self.titles("En bog", "En anden bog")
        await expect(self.ui.locator(".saved").first).to_have_text("Fortsæt fra 12:34")
        await expect(self.ui.get_by_role("group", name="Vælg profil")).to_be_hidden()  # There is only one.
        await until(lambda: "1/status" in self.asked)
        # One address of its own for the page, its versioned files, and the poll that keeps it up to date.
        self.assertEqual(Counter(path.split("?")[0] for path in self.asked),
                         Counter(["", "1/", "1/status", *main.ASSETS]))
        # Tapping a book works before that reply, too.
        await self.ui.get_by_role("button", name="Afspil · En bog").tap()
        await expect(self.ui.locator("#picker")).to_be_visible()
        gate.set()

    async def test_the_next_visit_only_fetches_the_page(self):
        await self.visit()
        await self.titles("En bog", "En anden bog")
        await self.view.close()
        await self.visit()
        await self.titles("En bog", "En anden bog")
        await until(lambda: "1/status" in self.asked)
        self.assertEqual(self.asked, ["", "1/", "1/status"])

    async def test_an_older_list_is_shown_until_the_new_one_is_here(self):
        self.s.refresh_at -= 600
        self.go.lend(THIRD)
        gate = self.hold_reply("1/books")
        await self.visit()
        await self.titles("En bog", "En anden bog")
        await expect(self.ui.locator("#refresh")).to_be_disabled()
        await until(lambda: "1/books?refresh=1" in self.asked)
        await self.ui.locator("#cards").evaluate("cards => { window.first = cards.firstElementChild; }")
        gate.set()
        await self.titles("En bog", "En anden bog", "En ny bog")
        self.assertTrue(await self.ui.locator("#cards").evaluate("cards => first === cards.firstElementChild"))
        self.assertEqual(sum(path.startswith("1/books") for path in self.asked), 1)

    async def test_covers_load_once(self):
        covers = Counter()

        async def cover(route):
            covers[route.request.url] += 1
            await route.fulfill(content_type="image/svg+xml", body=PIXEL)

        for number, book in enumerate(self.s.cache.values()):
            book["cover"] = f"https://fbiinfo-present.dbc.dk/images/{number}/240px!test"
        await self.phone.route("https://fbiinfo-present.dbc.dk/**", cover)
        await self.visit()
        await expect(self.ui.locator("#cards img")).to_have_count(2)
        await self.ui.get_by_role("button", name="Afspil · En bog").tap()
        await self.ui.get_by_role("button", name="Speaker A").tap()
        await expect(self.ui.locator("#toggle")).to_have_attribute("aria-label", "Pause")
        for _ in range(2):
            await self.ui.get_by_role("button", name="Søg", exact=True).tap()
            await self.ui.locator("#mine").tap()
        await expect(self.ui.locator("#cards img")).to_have_count(2)
        # The browser asks at most once more for the cover beside the controls.
        self.assertEqual(len(covers), 2)
        self.assertLessEqual(sum(covers.values()), 3)

    async def test_a_tap_plays_the_story_and_the_page_follows_the_speaker(self):
        self.marks.save(BOOK["id"], BOOK["edition"], dict(position=754, duration=7200))
        await self.visit()
        await self.ui.get_by_role("button", name="Afspil · En bog").tap()
        await self.ui.get_by_role("button", name="Speaker A").tap()
        await expect(self.ui.locator("#playback")).to_have_text(re.compile("Åbner|Venter på lyd"))
        await expect(self.ui.locator("#toggle")).to_have_attribute("aria-label", "Pause")
        service, = self.calls
        self.assertEqual(service[:2], ["media_player", "play_media"])
        self.assertEqual((service[2]["entity_id"], service[2]["media_content_id"]), (NEST, SOURCE))
        self.assertEqual(await self.played(), [749])
        self.assertEqual(self.s.link.player, NEST)

        await self.ui.locator("#toggle").tap()
        await expect(self.ui.locator("#playback")).to_have_text("På pause")
        self.assertFalse(await self.playing())
        self.assertEqual(self.calls[-1][1], "media_pause")
        await self.ui.locator("#stop").tap()
        await until(lambda: not self.s.link.player and self.calls[-1][1] == "media_stop")

    async def test_a_book_that_cannot_open_leaves_the_shelf_as_it_was(self):
        await self.visit()
        for status, text in ((403, "GO! afviser at afspille her"), (409, "GO! afventer en bekræftelse")):
            with self.subTest(status):
                self.go.answers["checkoutId="] = status
                await self.ui.get_by_role("button", name="Afspil · En bog").tap()
                if status == 403:  # The page then remembers the speaker.
                    await self.ui.get_by_role("button", name="Speaker A").tap()
                await expect(self.ui.locator("#notice span")).to_contain_text(text)
                await expect(self.ui.get_by_role("button", name="Afspil · En bog")).to_be_enabled()
                self.assertIsNone(self.s.current)
                # Nothing keeps the speaker busy with silence.
                self.assertEqual(self.calls[-1][1], "media_stop")

    async def test_the_first_tap_works_while_firefox_is_still_on_its_way(self):
        self.hold("/read?")
        await self.visit()
        self.assertTrue(self.remote.browser)
        await self.ui.get_by_role("button", name="Afspil · En bog").tap()
        await self.ui.get_by_role("button", name="Speaker A").tap()
        await expect(self.ui.locator("#playback")).to_have_text(re.compile("Åbner"))
        await until(lambda: self.calls)
        self.assertFalse(self.go.opened)
        self.release("/read?")
        await expect(self.ui.locator("#toggle")).to_have_attribute("aria-label", "Pause")
        self.assertTrue(await self.playing())

    async def test_a_story_whose_player_has_ended_still_shows_its_place_and_plays_on(self):
        await self.start()
        await self.move(754)
        await self.play("pause")
        await self.event("paused", "away")
        await self.remote.sleep()
        await self.visit()
        await expect(self.ui.locator("#playback")).to_have_text("På pause")
        await expect(self.ui.locator("footer")).to_contain_text("12:34")
        await self.ui.locator("#toggle").tap()
        await self.ui.get_by_role("button", name="Speaker A").tap()
        await expect(self.ui.locator("#toggle")).to_have_attribute("aria-label", "Pause")
        self.assertEqual(await self.played(), [749])

    async def test_a_profile_that_is_starting_shows_its_books_when_it_is_ready(self):
        ready = asyncio.Event()
        self.addCleanup(ready.set)
        self.profile.remote = None

        async def start():
            await ready.wait()
            self.profile.remote = self.remote

        with patch.object(self.profile, "start", side_effect=start):
            await self.visit()
            await expect(self.ui.locator("#feedback")).to_have_text("Henter dine lån…")
            ready.set()
            await self.titles("En bog", "En anden bog")

    async def test_a_guest_can_sign_in_from_the_page(self):
        self.s.clear_library()
        self.go.patrons.clear()
        self.go.sessions.clear()
        await self.visit()
        await expect(self.ui.locator("#empty h2")).to_have_text("Log ind på biblioteket")
        await self.ui.locator("#library-action").tap()
        await expect(self.ui.locator("#branch")).to_have_text("Testby")
        await self.ui.locator("#borrower").fill("fixture-id")
        await self.ui.locator("#pin").fill("fixture-code")
        await self.ui.locator("#signin [type=submit]").tap()
        await self.titles("En bog", "En anden bog")
        self.assertEqual((self.go.logins, main.Account(PROFILES[0].home).load()["name"]), (1, NAME))
        self.assertNotIn("fixture", json.dumps(self.asked))


if __name__ == "__main__":
    unittest.main()
