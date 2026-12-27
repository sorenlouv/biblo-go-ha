"""Fresh Speaker A selection, simulated monitor and HA bridge, offline Firefox and real bookmarks."""
import asyncio
import json
import sys
import time
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from playback import BOOK, MINI, NEST, OTHER, PlayerFixture
from startup import LISTEN
from rescue import Rescue
import volume_ui


class StagedBook(PlayerFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start()
        await self.move(610)
        await self.s.play(dict(action="stop"))
        self.remote.tabs = [self.page]
        self.sent = []
        self.match = True
        self.r = self.s.rescue = Rescue(self.s, self.send)
        self.addCleanup(self.s.intervene)

    def send(self, verb, key, value=""):
        self.sent.append((verb, key, value))
        if verb == "stage":
            self.r.message("listening", key)
        if verb == "playing":
            self.r.message("matched" if self.match else "unmatched", key)

    async def prepare(self, **kw):
        data = dict(action="prepare", intent="loan", output=NEST, id=BOOK["id"], stage=True)
        return json.loads((await self.s.play({**data, **kw})).body)

    async def redeem(self, reply):
        return await self.s.play(dict(action="loan", output=NEST, id=BOOK["id"], ticket=reply["ticket"]))

    async def pause(self, stamp):
        await self.s.speaker_event(dict(player=NEST, state="paused", before="playing", at=stamp))

    async def test_detached_until_verified_then_commit_once(self):
        self.s.sleep_until = deadline = time.time() + 30
        reply = await self.prepare()
        key = reply["stage"]
        self.assertRegex(key, "^[0-9a-f]{24}$")
        self.assertNotEqual(key, reply["ticket"])
        self.assertEqual(self.sent, [("stage", key, deadline)])
        request = asyncio.create_task(self.redeem(reply))
        await self.event("away", "playing")
        stamp = time.time()
        await self.pause(stamp)
        self.r.message("staging", key, stamp)
        self.assertEqual(self.sent[-1], ("proceed", key, ""))
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertFalse(request.done())
        self.assertEqual(self.saved(), 610)
        self.r.message("started", key)
        self.assertEqual((await request).status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.sleep_until, deadline)
        self.assertTrue(all(v == key for verb, _, v in self.sent if verb == "playing"))
        self.assertEqual(self.sent[-2], ("arm", self.r.key, NEST))
        self.assertNotEqual(self.r.key, key)
        self.assertEqual(self.sent[-1], ("title", self.r.key, [BOOK["title"], deadline]))
        self.assertEqual((await self.redeem(reply)).status, 409)

    async def test_fresh_book_can_preload_but_never_click_before_authorization(self):
        context = self.remote.context = await self.browser.new_context()
        async def route(req):
            await req.fulfill(content_type="text/html; charset=utf-8", body=LISTEN)
        await context.route("**/*", route)
        reply = await self.prepare(id=OTHER["id"])
        key, p = reply["stage"], self.s.prepared
        request = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"],
                                                       output=NEST, ticket=reply["ticket"])))
        await p.loading
        preload = p.page
        await preload.locator("button:visible").wait_for()
        self.assertEqual(await preload.evaluate("clicks"), 0)
        self.assertFalse(await self.playing())
        stamp = time.time()
        self.r.message("staging", key, stamp)
        await self.pause(stamp)
        self.assertEqual(await preload.evaluate("clicks"), 0)
        self.r.message("started", key)
        self.assertEqual((await request).status, 200)
        self.assertEqual(await preload.evaluate("clicks"), 1)
        self.assertEqual(await preload.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610)

    async def test_timing_follows_rewind_and_seek_not_pause_or_timer(self):
        feed = "d"*24
        def meter():
            return dict(updated_at=time.time(), offset=-17.5, feed=feed)
        def titles():
            return [value for verb, _, value in self.sent if verb == "title"]
        with patch("rescue.report", side_effect=meter):
            self.s.paused_at -= 90
            before = time.monotonic()
            await self.s.play(dict(action="resume", output=NEST))
            pos, duration, wire, tag = titles()[-1][-1]
            self.assertEqual((pos, duration, tag), (605, 7200, feed))
            self.assertEqual(self.saved(), 610)
            self.assertTrue(before <= wire+17.5 <= time.monotonic())
            await self.s.play(dict(action="timer", minutes=15))
            self.assertEqual(len(titles()), 1)
            await self.s.play(dict(action="seek", output=NEST, position=50,
                                   timelineId=self.s.timeline_id))
            self.assertEqual(titles()[-1][-1][:2], [50, 7200])
            await self.event("playing", "paused")
            await self.s.play(dict(action="seek", output=NEST, position=298,
                                   timelineId=self.s.timeline_id))
            self.assertEqual(len(titles()), 2)
            self.assertFalse(await self.playing())
            await self.event("paused", "playing")
            self.assertEqual(titles()[-1][-1][:2], [298, 7200])
            await self.event("playing", "paused")
            await self.event("paused", "playing")
            self.assertEqual(len(titles()), 3)

    async def test_stale_meter_preserves_title_without_extra_plays_on_seek(self):
        data = dict(updated_at=time.time()-5, feed="d"*24, offset=0)
        with patch("rescue.report", return_value=data):
            await self.s.play(dict(action="resume", output=NEST))
            await self.s.play(dict(action="seek", output=NEST, position=50,
                                   timelineId=self.s.timeline_id))
        self.assertEqual([v for verb, _, v in self.sent if verb == "title"], [[BOOK["title"], 0]])
        self.assertEqual(self.saved(), 50)
        self.assertTrue(await self.playing())

    async def test_expected_late_pause_only(self):
        reply = await self.prepare()
        key, stamp = reply["stage"], time.time()
        self.r.message("staging", key, stamp)
        self.r.message("started", key)
        await self.pause(stamp)
        self.assertEqual((await self.redeem(reply)).status, 200)
        await self.event("playing", "paused")
        self.assertFalse(await self.playing())

    async def test_no_proceed_or_go_after_intervention(self):
        for fault in ("stop", "timer", "cancel", "different", "away", "unverified", "stale"):
            reply = await self.prepare()
            key = reply["stage"]
            request = asyncio.create_task(self.redeem(reply))
            await asyncio.sleep(.01)
            stamp = time.time()
            if fault == "stop":
                await self.s.play(dict(action="stop"))
            elif fault == "timer":
                self.s.sleep_until = time.time() - 1
            elif fault == "cancel":
                self.r.message("cancel", key)
            elif fault == "different":
                await self.pause(stamp + .02)
            elif fault == "away":
                await self.event("playing", "away")
            elif fault == "unverified":
                self.r.message("started", key)
            else:
                stamp -= 20
            self.r.message("staging", key, stamp)
            self.r.message("started", key)
            self.assertEqual((await request).status, 409, fault)
            self.assertNotIn(("proceed", key, ""), self.sent, fault)
            self.assertIn(("cancel", key, ""), self.sent, fault)
            self.assertFalse(await self.playing(), fault)
            self.assertEqual(self.saved(), 610)
            self.s.sleep_until = None

    async def test_fail_closed_after_proceed(self):
        for fault in ("pause", "twice", "stop", "skip", "replace"):
            reply = await self.prepare()
            key, stamp = reply["stage"], time.time()
            self.r.message("staging", key, stamp)
            if fault == "pause":
                await self.pause(stamp + .001)
            elif fault == "twice":
                await self.pause(stamp)
                await self.event("playing", "paused")
            elif fault == "stop":
                await self.s.play(dict(action="stop"))
            elif fault == "skip":
                self.r.message("skip", key)
            else:
                self.match = False
            self.r.message("started", key)
            self.assertEqual((await self.redeem(reply)).status, 409, fault)
            self.assertFalse(await self.playing(), fault)
            self.assertEqual(self.saved(), 610)

    async def test_skip_only_before_any_pause(self):
        for early in (True, False):
            reply = await self.prepare()
            if early:
                await self.pause(time.time())
            self.r.message("skip", reply["stage"])
            if not early:
                await self.pause(time.time())
            self.assertEqual((await self.redeem(reply)).status, 409)
        reply = await self.prepare()
        self.r.message("skip", reply["stage"])
        self.assertEqual((await self.redeem(reply)).status, 200)

    async def test_sync_initial_source_before_play(self):
        reply = await self.prepare()
        key = reply["stage"]
        # Switching the source while idle produces away -> away.
        reports = [
            dict(player=NEST, before=before, state=state, at=time.time())
            for before, state in [("away", "away"), ("away", "playing"),
                                  ("playing", "paused"), ("paused", "playing")]
        ]
        await self.s.speaker_event(reports[0])
        self.r.message("staging", key, reports[2]["at"])
        self.assertIn(("proceed", key, ""), self.sent)
        self.r.message("started", key)
        for msg in reports[1:]:
            await self.s.speaker_event(msg)
        self.assertEqual((await self.redeem(reply)).status, 200)

    async def test_no_load_until_guard_is_registered_and_no_binding_after_stop(self):
        self.r.send = lambda *args: self.sent.append(args)
        task = asyncio.create_task(self.prepare())
        async with asyncio.timeout(1):
            while not self.sent:
                await asyncio.sleep(.005)
        self.assertFalse(task.done())
        key = self.sent[-1][1]
        self.r.message("listening", key)
        self.assertEqual((await task)["stage"], key)
        self.r.message("staging", key, time.time())
        self.r.message("started", key)
        self.assertEqual(self.r.binding[2], key)
        await self.s.play(dict(action="stop"))
        self.assertIsNone(self.r.binding)

    async def test_resume_open_sample_after_search_has_changed(self):
        self.s.current = dict(BOOK, sample=True)
        self.s.edition = None
        self.s.suggestions = {}
        reply = await self.prepare(intent="resume", id=None)
        key = reply["stage"]
        self.r.message("staging", key, time.time())
        self.r.message("started", key)
        result = await self.s.play(dict(action="resume", output=NEST, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual(self.saved(), 610)

    async def test_real_private_pipe_handoff_to_recovery(self):
        # Keep the actual shelf, timer, IPC and guard. Only the two external
        # reports and physical socket are fixtures. No network or library.
        import socket
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from channel import Channel
        from recovery_flow import FakeLink, Guard, NATIVE, URI, pair, source, until

        # macOS lacks Unix seqpacket. Keep packet boundaries there too.
        left, right = socket.socketpair(type=socket.SOCK_DGRAM if sys.platform == "darwin" else socket.SOCK_SEQPACKET)
        browser, monitor = Channel(left.detach()), Channel(right.detach())
        self.r = self.s.rescue = Rescue(self.s, browser.send)
        g = Guard(URI, monitor.send)
        readers = [asyncio.create_task(browser.read(self.r.message)),
                   asyncio.create_task(monitor.read(g.message))]
        actions = []
        def transmit(stage, verb, packet):
            packet["requestId"] = 91
            actions.append(verb)

        titles = []
        def publish(url, sid, title, current, section):
            if current():
                titles.append((url, sid, title))

        g.devices[NEST] = SimpleNamespace(transport=transmit, publish_title=publish,
                                          connection="connection", closed=False)
        link = FakeLink(g, NEST)
        g.report(NEST, "away", "", ())
        g.online(link, {NEST: {"state": "idle"}, NATIVE[NEST]: {"state": "off"}})
        url = link.url = source(NEST, "wav")
        sid = link.sid = ("connection", "app", "transport", 8)

        async def change(before, state, ack=None):
            stamp = datetime.now(timezone.utc)
            g.report(NEST, state, url, sid, None, time.monotonic() if before == "away" else None, ack)
            for name, row in pair(NEST, url, state).items():
                g.update(name, dict(row, last_updated=stamp.isoformat()), stamp.timestamp())
            await self.s.speaker_event(dict(player=NEST, before=before, state=state, at=stamp.timestamp()))

        try:
            self.s.sleep_until = deadline = time.time() + 60
            reply = await self.prepare()
            await until(lambda: g.stage is not None)
            g.command("play_media", {NEST}, False, time.time(), tag=reply["stage"])
            await change("away", "playing")
            redeem = asyncio.create_task(self.redeem(reply))
            await until(lambda: actions == ["PAUSE"])
            await change("playing", "paused", 91)
            await until(lambda: actions == ["PAUSE", "PLAY"])
            self.assertFalse(await self.playing())
            await change("paused", "playing")
            self.assertEqual((await redeem).status, 200)
            await until(lambda: g.session and g.session.original)
            self.assertEqual(g.session.original, (url, sid))
            await until(lambda: titles)
            self.assertEqual(titles, [(url, sid, "En bog - Biblo GO!")])
            self.assertTrue(await self.playing())
            self.assertEqual(self.s.sleep_until, deadline)
            # A real recovery arm must consume its own error and keep its
            # original budget even if the old startup cancellation is late.
            await self.move(640)
            g.message("cancel", reply["stage"])
            with patch("recovery.BACKOFF", (.05,)), patch("recovery.STABLE_PLAYBACK", .05):
                link.error()
                await self.event("playing", "away")
                await until(lambda: link.calls and not self.r.held)
            self.assertEqual([speaker for speaker, _ in link.calls], [NEST])
            self.assertEqual(await self.page.evaluate("played.at(-1)"), 635)
            self.assertEqual(self.s.sleep_until, deadline)
            url, sid = link.url, link.sid
            await until(lambda: len(titles) == 2)
            self.assertEqual(titles[1], (url, sid, "En bog - Biblo GO!"))
            await change("playing", "paused")
            self.assertFalse(await self.playing())
            self.assertEqual(self.saved(), 640)
            self.assertEqual(actions, ["PAUSE", "PLAY"])
        finally:
            self.s.intervene()
            g.offline()
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            browser.socket.close()
            monitor.socket.close()

    async def test_timeout_and_supersession(self):
        old = await self.prepare()
        reply = await self.prepare()
        self.r.message("staging", old["stage"], time.time())
        self.r.message("started", old["stage"])
        with patch("shelf.STAGE_TIMEOUT", .01):
            self.assertEqual((await self.redeem(reply)).status, 409)
        self.assertIn(("cancel", reply["stage"], ""), self.sent)
        self.assertNotIn(("proceed", old["stage"], ""), self.sent)
        self.assertFalse(await self.playing())

    async def test_explicit_idle_fast_output_request_only(self):
        for args in (dict(stage=False), dict(output=MINI), dict(stage=1)):
            self.assertNotIn("stage", await self.prepare(**args))
        self.s.rescue = None
        self.assertNotIn("stage", await self.prepare())
        self.assertFalse(self.sent)


class MobileStart(unittest.TestCase):
    def test_selected_fast_output_passes_guard_key_only_to_ma(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            calls = []
            key, ticket = "d" * 24, "e" * 24
            states = volume_ui.speakers()
            states[NEST]["state"] = "idle"
            states[volume_ui.AUDIO]["state"] = "off"
            state = dict(loaded=False, source=volume_ui.SOURCE)

            def handle(body):
                calls.append(body)
                if body["action"] == "prepare":
                    return dict(stage=key, ticket=ticket)
                return dict(state, loaded=True, playing=True, book=volume_ui.BOOK, output=NEST,
                            timelineId="book", duration=3600, playout="waiting", position=0)

            page, frame, errors = volume_ui.start(browser, 412, states, volume_ui.SOURCE,
                                                   playback=state, on_play=handle)
            frame.locator(".listen").tap()
            frame.get_by_role("button", name="Speaker A").tap()
            page.wait_for_function("calls.length === 1")
            self.assertTrue(calls[0]["stage"])
            self.assertEqual(page.evaluate("calls"), [["media_player", "play_media", dict(
                entity_id=NEST, media_content_type="music", media_content_id=volume_ui.SOURCE,
                extra=dict(biblo_start=key))]])
            page.evaluate("Object.values(hass.states).forEach(s => s.state = 'paused')")
            page.wait_for_timeout(150)
            self.assertEqual(len(calls), 1)
            self.assertTrue(frame.locator("#stop").is_enabled())
            page.evaluate("Object.values(hass.states).forEach(s => s.state = 'playing')")
            frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
            self.assertEqual([x["action"] for x in calls], ["prepare", "loan"])
            self.assertEqual(calls[1]["ticket"], ticket)
            self.assertNotIn("stage", calls[1])
            self.assertEqual(page.evaluate("calls.length"), 1)
            self.assertFalse(errors)
            browser.close()


if __name__ == "__main__":
    unittest.main()
