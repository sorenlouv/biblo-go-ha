"""Actual GO! control path with offline synthetic loan pages and simulated HA/Cast."""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from playback import BOOK, EDITION, OTHER, PLAYER, NEST, PlayerFixture, library
from recovery_flow import FakeLink, Guard, URI, until
from main import Remote
from catalogue import work_url
from loans import edition_url
from shelf import player_state

LISTEN = """<button data-cy="work-page-button-logged-in" aria-label="Lyt til lydbog"
    onclick="window.clicks++; document.querySelector('#player').hidden=false">Lyt</button>
<script>window.clicks=0</script>""" + PLAYER.replace('id="player"', 'id="player" hidden')
# The test mounts this player itself, once its Stop is waiting.
SAMPLE = """<button aria-label="Prøv lydbog" onclick="window.clicks++">Prøv</button>
<script>window.clicks=0</script>""" + PLAYER.replace('id="player"', 'id="player" hidden')


class StartupFixture(PlayerFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.page.close()
        context = await self.browser.new_context()
        self.page = await context.new_page()
        self.remote = Remote(self.page.context, lambda *args: self.g.message(*args))
        self.remote.input_data = AsyncMock(side_effect=lambda body: body)
        self.s = self.remote.shelf
        self.s.marks = self.marks
        self.s.cache = library()
        self.s.refresh_at = time.monotonic()
        self.requests = []
        self.ready = asyncio.Event()
        self.ready.set()

        async def route(req):
            self.requests.append(req.request.url)
            await self.ready.wait()
            if not req.request.frame.page.is_closed():
                await req.fulfill(content_type="text/html; charset=utf-8", body=LISTEN)
        await self.page.context.route("**/*", route)
        self.g = Guard(lambda *args: self.s.rescue.message(*args))
        self.link = FakeLink(self.g, NEST)
        self.addAsyncCleanup(self.cleanup)

    async def cleanup(self):
        self.ready.set()
        self.s.intervene()
        self.g.offline()

    async def prepare(self, book=BOOK, **extra):
        data = dict(action="prepare", intent="loan", output=NEST, id=book["id"])
        response = await self.s.play({**data, **extra})
        return json.loads(response.body)

    async def redeem(self, reply, book=BOOK):
        return await self.s.play(dict(action="loan", id=book["id"], output=NEST, ticket=reply["ticket"]))

    async def paused(self):
        await self.start()
        await self.move(610)
        self.link.state("paused")
        self.link.cast_state("paused")
        await self.event("playing", "paused")
        self.assertEqual(self.saved(), 610)


class Startup(StartupFixture):
    async def test_stop_while_switching_books_prevents_late_listen_click(self):
        await self.start()
        self.ready.clear()
        starting = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
        await until(lambda: self.requests)
        stop = asyncio.create_task(self.s.play(dict(action="stop")))
        await until(lambda: self.s.cancelled)
        self.ready.set()
        result, stopped = await asyncio.gather(starting, stop)
        self.assertEqual((result.status, stopped.status), (409, 200))
        self.assertEqual(await self.page.evaluate("clicks"), 0)
        self.assertEqual(await self.page.evaluate("played"), [])

    async def interrupt_mounted_loan(self, command):
        import loans
        self.marks.save(BOOK["id"], EDITION, {"position": 610, "duration": 7200})
        reply = await self.prepare()
        mount, later = loans.open_loan, []

        async def mounted(*args, **kwargs):
            await mount(*args, **kwargs)
            serial = self.s.serial
            later.append(asyncio.create_task(self.s.play(command)))
            await until(lambda: self.s.serial != serial)
        with patch("loans.open_loan", side_effect=mounted):
            result = await self.redeem(reply)
        self.assertEqual(json.loads(result.body), {"error": "changed"})
        answer = json.loads((await later[0]).body)
        self.page = self.remote.page
        state = json.loads((await self.remote.status(None)).body)
        self.assertFalse(state["restoreError"])
        self.assertEqual((state["book"]["id"], state["playing"], state["point"]["position"]),
                         (BOOK["id"], False, 610))
        # GO! can load its own place into the player that was never moved.
        await self.move(42)
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 610)
        return answer

    async def test_stop_after_player_mounts_is_no_restore_error(self):
        await self.interrupt_mounted_loan(dict(action="stop", output=NEST))
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [605])
        self.assertEqual(self.saved(), 610)

    async def test_newer_choice_after_player_mounts_is_no_restore_error(self):
        reply = await self.interrupt_mounted_loan(
            dict(action="prepare", intent="loan", output=NEST, id=BOOK["id"]))
        self.assertEqual((await self.redeem(reply)).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [605])
        self.assertEqual(self.saved(), 610)

    async def test_stop_while_sample_mounts_is_no_restore_error(self):
        async def sample(req):
            await req.fulfill(content_type="text/html; charset=utf-8", body=SAMPLE)
        url = edition_url(BOOK["id"], None)
        await self.page.context.route(lambda address: address == url, sample)
        self.s.suggestions[BOOK["id"]] = BOOK
        request = dict(action="preview", id=BOOK["id"], output=NEST)
        reply = await self.prepare(intent="preview")
        await self.s.prepared.loading
        page = self.s.prepared.page
        starting = asyncio.create_task(self.s.play(dict(request, ticket=reply["ticket"])))
        async with asyncio.timeout(5):
            while not await page.evaluate("clicks"):
                await asyncio.sleep(.01)
        stop = asyncio.create_task(self.s.play(dict(action="stop", output=NEST)))
        await until(lambda: self.s.cancelled)
        await page.evaluate("document.querySelector('#player').hidden = false")
        result, stopped = await asyncio.gather(starting, stop)
        self.assertEqual((json.loads(result.body), stopped.status), ({"error": "changed"}, 200))
        state = json.loads(stopped.body)
        self.assertFalse(state["restoreError"])
        self.assertEqual((state["book"]["sample"], state["loaded"], state["playing"]), (True, True, False))
        reply = await self.prepare(intent="preview")
        self.assertEqual((await self.s.play(dict(request, ticket=reply["ticket"]))).status, 200)
        self.assertEqual(await page.evaluate("played"), [0])

    async def test_sample_starts_although_its_page_needs_a_moment(self):
        async def slow(req):
            await req.fulfill(content_type="text/html; charset=utf-8", body=LISTEN.replace(
                'aria-label="Lyt til lydbog"', 'aria-label="Prøv lydbog" disabled') +
                "<script>setTimeout(() => { document.querySelector('button').disabled = false; }, 1500)</script>")
        await self.page.context.route(work_url(BOOK["id"]), slow)
        self.s.suggestions[BOOK["id"]] = BOOK
        reply = await self.prepare(intent="preview")
        shown = json.loads((await self.s.play(
            dict(action="preview", id=BOOK["id"], output=NEST, ticket=reply["ticket"]))).body)
        self.assertEqual((shown["book"]["sample"], shown["playing"]), (True, True))
        self.assertEqual(await self.remote.page.evaluate("clicks"), 1)

    async def test_unreachable_saved_point_still_reports_restore_error(self):
        self.marks.save(BOOK["id"], EDITION, {"position": 610, "duration": 2500})
        result = await self.redeem(await self.prepare())
        self.assertEqual(json.loads(result.body), {"error": "restore"})
        state = json.loads((await self.remote.status(None)).body)
        self.assertTrue(state["restoreError"])
        self.assertFalse(state["playing"])
        self.assertEqual(self.saved(), 610)

    async def test_preload_during_cast_never_plays_or_changes_active_page(self):
        self.ready.clear()
        reply = await self.prepare()
        self.assertFalse(reply["reuse"])
        await until(lambda: self.requests)
        self.assertEqual(self.requests, [edition_url(BOOK["id"], EDITION)])
        self.assertIs(self.remote.page, self.page)
        self.assertFalse(self.s.current)
        self.ready.set()
        await self.s.prepared.loading
        preload = self.s.prepared.page
        await preload.locator("button:visible").wait_for()
        self.assertEqual(await preload.evaluate("clicks"), 0)
        self.assertIs(self.remote.page, self.page)
        result = await self.redeem(reply)
        self.assertEqual(result.status, 200)
        self.assertEqual(await preload.evaluate("clicks"), 1)
        self.assertTrue((await player_state(self.remote.page))["playing"])
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.page.is_closed())
        self.assertEqual(self.remote.tabs, [preload])
        self.assertEqual((await self.redeem(reply)).status, 409)

    async def test_receiver_time_and_source_time_stay_separate_through_status(self):
        response = await self.start()
        self.assertEqual(json.loads(response.body)["playout"], "waiting")
        # A short PLAYING burst does not establish a stable receiver.
        self.g.report(NEST, "playing", self.link.url, self.link.sid, 0)
        view = self.s.rescue.playout
        start = view.started

        async def sample(tick):
            await self.move(300+tick)
            now = 1000+tick
            meter = dict(updated_at=now, last_signal_at=now-.2, packets=172*tick, dropped=0,
                         feed=self.g.feed[3], offset=0)
            with patch("rescue.time") as clock, patch("rescue.report", return_value=meter):
                clock.time.return_value = now
                clock.monotonic.return_value = start + tick
                await self.s.check_timer()
                return json.loads((await self.remote.status(None)).body)

        self.assertEqual((await sample(1))["playout"], "waiting")
        self.link.cast_state("buffering")
        self.assertEqual((await sample(2))["playout"], "waiting")
        self.link.cast_state("playing")
        self.g.report(NEST, "playing", self.link.url, self.link.sid, 23.1)
        self.g.session.active_since -= 2
        self.g.flow_since = self.g.session.active_since
        for tick in range(3, 25):
            state = await sample(tick)
            self.assertTrue(state["playing"])  # Pause is still the correct action.
            self.assertEqual(state["playout"], "waiting")
            self.assertIsNone(state["listenPosition"])
        state = await sample(25)
        self.assertEqual(state["position"], 325)
        self.assertEqual(state["listenPosition"], 301)
        self.assertEqual(state["playout"], "ready")
        self.assertNotIn(self.link.url, json.dumps(state))
        self.g.report(NEST, "playing", self.link.url, self.link.sid)
        self.assertEqual((await sample(26))["playout"], "unknown")
        self.assertFalse(self.link.calls)

    async def test_display_reply_cannot_cross_book_bindings_or_authorize_play(self):
        await self.start()
        monitor = self.s.rescue
        with patch.object(monitor, "send"):
            await self.s.check_timer()
            old = monitor.output_probe
        self.assertTrue(old)
        await self.start(OTHER)
        monitor.message("delay", old, 0)
        self.assertIsNone(monitor.playout.output)
        self.assertEqual(monitor.display(), ("waiting", None))
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls)

    async def test_replace_paused_book_without_echoing_old_book(self):
        await self.paused()
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        self.assertTrue(reply["reuse"])
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing")
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(await self.playing())
        result = await self.redeem(reply, OTHER)
        self.assertEqual(result.status, 200)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(self.saved(), 610)
        self.assertEqual(await self.remote.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls)
        self.assertEqual(self.g.session.original, (self.link.url, self.link.sid))

    async def test_two_taps_cannot_claim_one_selection_twice(self):
        reply = await self.prepare()
        await self.s.prepared.loading
        async with self.remote.lock:
            requests = [asyncio.create_task(self.redeem(reply)) for _ in range(2)]
            await asyncio.sleep(.025)
        responses = await asyncio.gather(*requests)
        self.assertEqual(sorted(r.status for r in responses), [200, 409])
        self.assertEqual(await self.remote.page.evaluate("clicks"), 1)
        self.assertEqual(await self.remote.page.evaluate("played"), [0])

    async def test_timer_expiry_cancels_waiting_switch(self):
        await self.paused()
        self.s.sleep_until = time.time() + 30
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id, sleepUntil=self.s.sleep_until)
        self.assertTrue(reply["reuse"])
        await self.s.prepared.loading
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertEqual((await self.redeem(reply, OTHER)).status, 409)
        await until(lambda: not self.s.hidden)
        self.assertFalse(await self.playing())
        self.assertIs(self.remote.page, self.page)
        self.assertEqual(self.saved(), 610)

    async def test_timer_follows_ticketed_switch_sample_and_failed_open(self):
        await self.paused()
        self.s.sleep_until = deadline = time.time() + 900
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id, sleepUntil=deadline)
        self.assertEqual((reply["reuse"], reply["sleepUntil"]), (True, deadline))
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing")
        shown = json.loads((await self.redeem(reply, OTHER)).body)
        self.assertEqual((shown["book"]["id"], shown["playing"], shown["sleepUntil"]),
                         (OTHER["id"], True, deadline))
        # The observer learns the same bedtime for the new book's recovery.
        self.assertEqual(self.g.session.title[1], deadline)

        async def page(req, body):
            await req.fulfill(content_type="text/html; charset=utf-8", body=body)
        sample, loan = work_url(BOOK["id"]), edition_url(BOOK["id"], EDITION)
        await self.remote.context.route(lambda url: url == sample, lambda req: page(
            req, LISTEN.replace("Lyt til lydbog", "Prøv lydbog")))
        await self.remote.context.route(lambda url: url == loan, lambda req: page(
            req, "<dialog open>Login</dialog>"))
        self.s.suggestions[BOOK["id"]] = BOOK
        shown = json.loads((await self.s.play(dict(action="preview", id=BOOK["id"], output=NEST))).body)
        self.assertEqual((shown["book"]["sample"], shown["playing"], shown["sleepUntil"]),
                         (True, True, deadline))
        failed = await self.s.play(dict(action="loan", id=BOOK["id"], output=NEST))
        self.assertEqual(json.loads(failed.body), {"error": "session"})
        shown = json.loads((await self.remote.status(None)).body)
        self.assertEqual((shown["book"], shown["playing"], shown["sleepUntil"]), (None, False, deadline))
        self.s.sleep_until -= 901
        await self.s.check_timer()
        self.assertIsNone(json.loads((await self.remote.status(None)).body)["sleepUntil"])
        self.assertEqual(self.saved(), 610)

    async def test_changed_cast_cannot_authorize_reuse(self):
        await self.paused()
        self.link.sid = (2,1)
        self.link.cast_state("paused")
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        self.assertFalse(reply["reuse"])
        await self.s.prepared.loading
        self.assertFalse(await self.playing())

    async def test_stop_during_navigation_does_not_replace_paused_player(self):
        await self.paused()
        self.ready.clear()
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        await until(lambda: self.requests)
        starting = asyncio.create_task(self.redeem(reply, OTHER))
        await asyncio.sleep(.025)
        await self.s.play(dict(action="stop", output=NEST))
        self.ready.set()
        self.assertEqual((await starting).status, 409)
        await until(lambda: not self.s.hidden)
        self.assertEqual(self.remote.tabs, [self.page])
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610)

    async def test_edition_change_or_takeover_during_load_cannot_click(self):
        for fault in ("edition", "takeover", "login", "expiry"):
            self.s.cache = library()
            reply = await self.prepare()
            p = self.s.prepared
            await p.loading
            await p.page.locator("button:visible").wait_for()
            if fault == "edition":
                self.s.cache[BOOK["id"]]["edition"] = "other"
            elif fault == "login":
                self.s.clear_library()
            elif fault == "takeover":
                await p.page.evaluate("document.body.insertAdjacentHTML('beforeend','<dialog open>Login</dialog>')")
            else:
                self.s.discard(p)
            self.assertEqual((await self.redeem(reply)).status, 409, fault)
            self.assertFalse((await player_state(self.remote.page))["playing"])
            await until(lambda: not self.s.hidden)
            self.assertEqual(len(self.remote.tabs), 1)

    async def test_five_second_rewind_does_not_reload_current_loan(self):
        await self.paused()
        self.s.paused_at -= 231
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.assertTrue(reply["reuse"])
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing")
        self.assertEqual((await self.redeem(reply)).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0, 605])
        self.assertEqual(self.saved(), 610)
        self.assertFalse(self.requests)

    async def test_replacement_during_rewind_never_plays(self):
        import timeline
        await self.paused()
        self.s.paused_at -= 90
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.link.state("playing")
        self.link.cast_state("playing")
        real = timeline.seek

        async def replace(*args, **kwargs):
            result = await real(*args, **kwargs)
            self.link.sid = (2,1)
            self.link.cast_state("playing")
            return result
        with patch.object(timeline, "seek", replace):
            self.assertEqual((await self.redeem(reply)).status, 409)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610)

    async def test_away_while_claim_waits_for_browser_lock(self):
        await self.paused()
        self.s.paused_at -= 90
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.link.state("playing")
        self.link.cast_state("playing")
        async with self.remote.lock:
            pending = asyncio.create_task(self.redeem(reply))
            await asyncio.sleep(.025)
            away = asyncio.create_task(self.event("playing", "away"))
            await asyncio.sleep(.025)
        self.assertEqual((await pending).status, 409)
        await away
        self.assertEqual(await self.page.evaluate("played"), [0])

    async def test_no_preload_on_browse_missing_book_or_stale_session(self):
        await self.paused()
        self.s.paused_at -= 301
        status = await self.s.books(type("Req", (), {"query": {}})())
        self.assertEqual(json.loads(status.body)["source"], URI)
        self.assertIn("error", await self.prepare({"id": "unavailable"}))
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.assertFalse(reply["reuse"])
        self.assertFalse(self.requests)


if __name__ == "__main__":
    unittest.main()
