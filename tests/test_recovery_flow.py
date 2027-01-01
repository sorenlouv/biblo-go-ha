"""HA/Cast failures against an actual Firefox DOM, SQLite and private message pipe.

No HA, Cast, login or audio. A new MA stream arrives only via the fake below.
"""
import asyncio
from datetime import datetime, timezone
import json
import socket
import sys
import time
import unittest
from unittest.mock import Mock, patch

from player import (BOOK, FakeLink, Guard, MINI, NATIVE, NEST, OTHER, PlayerFixture, SOURCE, TIMER, pair, source,
                    until)
from channel import Channel
from main import listen
import recovery
from rescue import Rescue
from speaker_sync import Reports


class Flow(PlayerFixture):
    async def setup_player(self, player=MINI):
        # Exercise the app's actual transport on Linux. macOS lacks Unix seqpacket sockets.
        kind = socket.SOCK_SEQPACKET if sys.platform == "linux" else socket.SOCK_DGRAM
        one, two = socket.socketpair(type=kind)
        browser, monitor = Channel(one.detach()), Channel(two.detach())
        self.g = Guard(monitor.send)
        self.reports = Reports(monitor.send)
        self.r = self.s.rescue = Rescue(self.s, browser.send)
        self.link = FakeLink(self.g, player)
        self.player = player
        listeners = [asyncio.create_task(listen(browser, self.s, Mock())),
                     asyncio.create_task(monitor.read(self.g.message))]

        async def shutdown():
            self.r.cancel()
            self.g.offline()
            for t in listeners:
                t.cancel()
            await asyncio.gather(*listeners, return_exceptions=True)
            browser.socket.close()
            monitor.socket.close()
        self.addAsyncCleanup(shutdown)
        self.assertEqual((await self.start(output=player)).status, 200)
        await self.move(610.25)
        self.s.sleep_until = time.time() + 120
        await until(lambda: self.g.session and self.g.session.original)
        self.assertTrue(await self.playing())

    async def failure(self, early=False):
        if early:
            await self.event("playing", "away", self.player)
            await asyncio.sleep(.1)
        self.failed = time.monotonic()
        self.link.error()
        if not early:
            await asyncio.sleep(.04)
            await self.event("playing", "away", self.player)
        await until(lambda: self.s.paused_at)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def assert_held(self):
        await until(lambda: self.g.session is None and not self.r.held)
        await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.s.sync_error)

    def set_external_timer(self, deadline):
        self.g.states[TIMER] = {"state": "active", "attributes": {
            "finishes_at": datetime.fromtimestamp(deadline, timezone.utc).isoformat()}}

    async def hold_speaker(self):
        await self.s.play(dict(action="pause", output=self.player))
        self.link.state("paused")
        self.link.cast_state("paused")
        await self.event("playing", "paused", self.player)
        await until(lambda: not self.g.session)

    def tap(self, before, state):
        self.reports.send(self.player, before, state, time.time())

    async def prepare_resume(self, **fields):
        request = dict(action="prepare", intent="resume", output=self.player,
                       pausedId=self.s.timeline_id, sleepUntil=self.s.sleep_until)
        return json.loads((await self.s.play({**request, **fields})).body)

    async def test_physical_tap_keeps_queued_history_only_across_brief_unchanged_pause(self):
        await self.setup_player(NEST)
        deadline = self.s.sleep_until
        view = self.r.playout
        for long_pause in (False, True):
            self.link.state("paused")
            self.link.cast_state("paused")
            await self.event("playing", "paused", NEST)
            self.assertFalse(await self.playing())
            self.assertEqual(self.saved(), 610.25)
            if long_pause:
                self.s.paused_at -= 65
            self.link.cast_state("playing")
            self.link.state("playing")
            await self.event("paused", "playing", NEST)
            self.assertTrue(await self.playing())
            self.assertEqual(self.r.playout is view, not long_pause)
            self.assertFalse(self.r.playout.confirmed)
            self.assertEqual(self.s.sleep_until, deadline)
            self.assertFalse(self.link.calls)
        self.assertEqual(await self.played(), [0, 610.25, 605.25])

    async def test_native_play_reuses_exact_session_then_recovers_cast_error(self):
        await self.setup_player(NEST)
        deadline = self.s.sleep_until
        for i in range(3):
            await self.hold_speaker()
            prepare = await self.prepare_resume(**(dict(intent="loan", id=BOOK["id"]) if i else {}))
            self.assertEqual(prepare, {"native": True, "sleepUntil": deadline})
            self.assertEqual((await self.prepare_resume())["error"], "changed")
            await self.event("snapshot", "paused", self.player)
            self.assertFalse(await self.playing())
            if i:
                await self.event("paused", "buffering", self.player)
            # The queued MA relay can arrive before either independent view.
            self.link.state("playing")
            resume = asyncio.create_task(self.event("buffering" if i else "paused", "playing", NEST))
            await asyncio.sleep(.075)
            self.assertFalse(await self.playing())
            self.link.cast_state("playing")
            await resume
            await self.event("paused", "playing", NEST)
            await until(lambda: self.g.session and self.g.session.original)
            self.assertEqual(self.g.session.original, (self.link.url, self.link.sid))
            self.assertEqual(await self.played(), [0] + [610.25]*(i+1))
            self.assertEqual(self.saved(), 610.25)
            self.assertEqual(self.s.sleep_until, deadline)
            self.assertEqual(self.link.calls, [])
        with patch.object(recovery, "BACKOFF", (.05,)), patch.object(recovery, "STABLE_PLAYBACK", .05):
            await self.failure()
            await until(lambda: self.link.calls and not self.r.held)
            self.assertEqual((await self.played())[-1], 605.25)

    async def test_speaker_play_can_await_confirmation_on_the_same_channel(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")
        self.reports.send(self.player, "paused", "playing", time.time())
        await until(lambda: self.g.session and self.g.session.original)
        self.assertEqual(await self.played(), [0, 610.25])
        self.assertFalse(self.link.calls)

    async def test_newer_pause_invalidates_native_echo(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        await self.s.play(dict(action="pause", output=MINI))
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing", MINI)
        self.assertEqual(await self.played(), [0])
        self.assertEqual(self.saved(), 610.25)

    async def test_stop_during_native_player_read_prevents_click(self):
        import shelf
        await self.setup_player(NEST)
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")
        reading, release = asyncio.Event(), asyncio.Event()
        real = shelf.player_state
        async def blocked(page):
            reading.set()
            await release.wait()
            return await real(page)
        with patch.object(shelf, "player_state", blocked):
            echo = asyncio.create_task(self.event("paused", "playing", NEST))
            await asyncio.wait_for(reading.wait(), 1)
            serial = self.s.serial
            stop = asyncio.create_task(self.s.play(dict(action="stop", output=NEST)))
            await until(lambda: self.s.serial != serial)
            release.set()
            await asyncio.gather(echo, stop)
        self.assertEqual(await self.played(), [0])
        self.assertFalse(await self.playing())

    async def test_unconfirmed_play_only_reconnects_on_another_explicit_request(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.s.native = self.s.serial, time.monotonic()-1
        self.assertFalse(await self.playing())
        self.assertIn("ticket", await self.prepare_resume())
        self.assertFalse(self.link.calls)

    async def test_cancelled_native_play_rejects_late_speaker_event(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.s.intervene()
        await self.event("paused", "playing", MINI)
        self.assertFalse(await self.playing())

    async def test_native_external_finish_during_dom_click_undoes_play(self):
        import shelf
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")
        real = shelf.play_if_current
        async def late(*args):
            await real(*args)
            self.g.timer_finished(TIMER)
        with patch.object(shelf, "play_if_current", late):
            await self.event("paused", "playing", MINI)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_native_play_waits_for_a_busy_firefox(self):
        import shelf
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")
        real = shelf.play_if_current
        async def late(*args):
            await self.busy(1)
            await real(*args)
        with patch.object(shelf, "play_if_current", late):
            await self.event("paused", "playing", MINI)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 610.25])

    async def test_only_the_press_of_native_play_has_to_be_in_time(self):
        for press in (True, False):
            with self.subTest(press=press):
                await self.fresh()
                await self.setup_player()
                await self.hold_speaker()
                self.assertTrue((await self.prepare_resume())["native"])
                self.s.native = self.s.serial, time.monotonic() + .6
                self.link.state("playing")
                self.link.cast_state("playing")
                confirm = self.r.confirm

                async def busy(*args, **kwargs):
                    await self.busy(1, press=press)
                    return await confirm(*args, **kwargs)
                with patch.object(self.r, "confirm", busy):
                    await self.event("paused", "playing", MINI)
                self.assertEqual(len(await self.played()), 1 + press)
                self.assertEqual(await self.playing(), press)

    async def test_native_play_is_never_pressed_after_its_limit(self):
        import shelf
        play = shelf.play_if_current

        async def late(page, *args):
            await self.busy(.6)  # Just as the press is on its way.
            await play(page, *args)
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.s.native = self.s.serial, time.monotonic() + .4
        self.link.state("playing")
        self.link.cast_state("playing")
        with patch("shelf.play_if_current", late):
            await self.event("paused", "playing", MINI)
        self.assertEqual(len(await self.played()), 1)
        self.assertFalse(await self.playing())

    async def test_a_late_pause_does_not_take_back_play_on_the_phone(self):
        await self.setup_player()
        await self.hold_speaker()
        await self.busy(.4)
        # Two taps at the speaker, and then one on the phone.
        self.tap("paused", "playing")
        await until(self.remote.lock.locked)
        self.tap("playing", "paused")
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")
        self.tap("paused", "playing")
        await until(lambda: self.s.was_playing and not self.s.paused_at)
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.link.player, MINI)

    async def test_two_taps_at_the_speaker_during_a_native_play_leave_it_playing(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.state("playing")
        self.link.cast_state("playing")

        async def tapped(*_, **__):
            # The monitor has seen the Pause in between.
            before = self.s.link.latest
            self.tap("playing", "paused")
            self.tap("paused", "playing")
            await until(lambda: self.s.link.latest["at"] > before["at"] and not self.s.link.silent())
            return False
        with patch.object(self.r, "confirm", tapped):
            self.tap("paused", "playing")
            await until(lambda: not self.s.paused_at or self.s.need_pause)
        await self.s.check_timer()
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.link.player, self.s.sync_error), (MINI, False))

    async def test_native_ignores_replacement_after_prepare(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertTrue((await self.prepare_resume())["native"])
        self.link.sid = (2, 1)
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing", MINI)
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.link.calls)

    async def test_native_after_quick_tap_waits_for_relay_and_guard(self):
        await self.setup_player()
        await self.s.play(dict(action="pause", output=MINI))
        self.link.state("paused")
        pending = asyncio.create_task(self.prepare_resume())
        await asyncio.sleep(.05)
        await self.event("playing", "paused", MINI)
        await asyncio.sleep(.05)
        self.link.cast_state("paused")
        self.assertTrue((await pending)["native"])
        self.s.sleep_until = time.time() - 1
        self.link.state("playing")
        self.link.cast_state("playing")
        await self.event("paused", "playing", MINI)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def test_long_pause_uses_reconnect_then_rewinds_once(self):
        await self.setup_player()
        await self.hold_speaker()
        self.s.paused_at -= 61
        ticket = (await self.prepare_resume())["ticket"]
        await self.event("paused", "away", MINI)
        await self.event("away", "playing", MINI)
        self.assertFalse(await self.playing())
        play = dict(action="resume", output=MINI, ticket=ticket)
        self.assertEqual((await self.s.play(play)).status, 200)
        self.assertEqual((await self.s.play(play)).status, 409)
        self.assertEqual(await self.played(), [0, 605.25])

    async def test_native_rejects_stale_timeline_and_changed_position(self):
        await self.setup_player()
        await self.hold_speaker()
        self.assertEqual((await self.prepare_resume(pausedId="stale"))["error"], "changed")
        await self.move(800)
        await self.s.checkpoint()
        self.assertIn("ticket", await self.prepare_resume())
        self.assertFalse(await self.playing())

    async def test_picker_does_not_offer_resume_after_external_timer_finished(self):
        await self.setup_player()
        self.set_external_timer(time.time() + 30)
        await self.hold_speaker()
        self.assertTrue((await self.remote.room())["canResume"])
        self.g.states[TIMER] = {"state":"idle"}
        self.g.timer_finished(TIMER)
        self.assertFalse((await self.remote.room())["canResume"])
        self.assertTrue(self.s.link.held)
        self.assertFalse(await self.playing())
        self.assertFalse(self.link.calls)

    async def test_external_expiry_while_idle_without_a_pause_command(self):
        await self.setup_player()
        self.set_external_timer(time.time() + .35)
        original = self.s.sleep_until
        await self.failure()
        await self.assert_held()
        self.assertEqual(self.s.sleep_until, original)
        self.assertFalse(self.link.calls)

    async def test_earlier_external_deadline_reaches_browser_without_changing_biblo_timer(self):
        import rescue
        await self.setup_player()
        original = self.s.sleep_until
        self.set_external_timer(time.time() + 30)
        expected = recovery.timer_deadline(self.g.states[TIMER])
        with (patch.object(recovery, "BACKOFF", (.12,)),
              patch("rescue.play_if_current", wraps=rescue.play_if_current) as play):
            await self.failure()
            await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
            play.assert_awaited_once_with(self.page, expected)
        self.assertEqual(self.s.sleep_until, original)
        self.assertTrue(await self.playing())

    def override_resume_deadline(self, seconds):
        send = self.g.send
        def inject(verb, key, value=""):
            if verb == "resume":
                value = time.time() + seconds
            send(verb, key, value)
        self.g.send = inject

    async def test_monitor_cannot_extend_local_deadline(self):
        import rescue
        await self.setup_player()
        original = self.s.sleep_until
        self.override_resume_deadline(3600)
        with (patch.object(recovery, "BACKOFF", (.12,)),
              patch("rescue.play_if_current", wraps=rescue.play_if_current) as play):
            await self.failure()
            await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
            play.assert_awaited_once_with(self.page, original)
        self.assertEqual(self.s.sleep_until, original)
        self.assertTrue(await self.playing())

    async def test_expired_permission_while_waiting_for_browser_never_clicks_or_undoes(self):
        await self.setup_player()
        self.override_resume_deadline(.12)
        original = self.r.expect
        async def late(key, verb, timeout):
            result = await original(key, verb, timeout)
            if verb == "resume":
                await asyncio.sleep(.2)
            return result
        with (patch.object(recovery, "BACKOFF", (.12,)),
              patch.object(self.r, "expect", late), patch("rescue.play_if_current") as play,
              patch("rescue.undo_play") as undo):
            await self.failure()
            await self.assert_held()
            self.assertEqual(len(self.link.calls), 1)
            play.assert_not_awaited()
            undo.assert_not_awaited()

    async def test_browser_undoes_play_at_expiry_without_monitor_cancellation(self):
        await self.setup_player()
        self.override_resume_deadline(.35)
        clicked = asyncio.Event()
        async def stalled(page, deadline):
            await page.evaluate("toggle.click()")
            clicked.set()
            await asyncio.sleep(10)
        with (patch.object(recovery, "BACKOFF", (.12,)),
              patch("rescue.play_if_current", stalled),
              patch.object(self.r, "send", wraps=self.r.send) as sent):
            await self.failure()
            await asyncio.wait_for(clicked.wait(), 3)
            await asyncio.wait_for(self.race_settled(), 1.8)
            self.assertNotIn("done", [call.args[0] for call in sent.call_args_list])
        self.assertIsNone(self.s.link.player)
        self.assertEqual(self.saved(), 610.25)

    async def test_external_timer_cancel_during_inflight_play(self):
        await self.setup_player()
        clicked = asyncio.Event()
        async def late(page, deadline):
            await page.evaluate("toggle.click()")
            clicked.set()
            await asyncio.sleep(10)
        self.set_external_timer(time.time()+60)
        with patch.object(recovery, "BACKOFF", (.12,)), patch("rescue.play_if_current", late):
            await self.failure()
            await asyncio.wait_for(clicked.wait(), 3)
            self.g.update(TIMER, {"state": "idle"}, time.time())
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertIsNone(self.s.link.player)

    async def test_cancel_between_done_and_commit(self):
        await self.setup_player()
        done = asyncio.Event()
        send = self.r.send
        def delay_done(verb, *args):
            if verb == "done":
                done.set()
            else:
                send(verb, *args)
        self.r.send = delay_done
        with patch.object(recovery, "BACKOFF", (.12,)):
            await self.failure()
            await asyncio.wait_for(done.wait(), 3)
            self.assertTrue(self.r.held)
            self.g.command("media_stop", {MINI}, False, time.time())
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertIsNone(self.s.link.player)
        self.assertFalse(self.s.sync_error)

    async def test_delayed_relay_tap_from_inside_play_is_not_stale(self):
        import rescue
        await self.setup_player()
        original = rescue.play_if_current
        stamp = None
        async def watch_click(*args):
            nonlocal stamp
            stamp = time.time()
            await original(*args)
        with patch.object(recovery, "BACKOFF", (.12,)), patch("rescue.play_if_current", watch_click):
            await self.failure()
            await until(lambda: stamp and not self.r.held)
            await self.speaker_event(dict(player=MINI, before="playing", state="paused", at=stamp))
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def test_stop_before_delayed_dom_change(self):
        await self.setup_player()
        clicked = asyncio.Event()
        async def delayed(page, deadline):
            await page.evaluate("() => { setTimeout(() => toggle.click(), 180) }")
            clicked.set()
            await asyncio.sleep(10)
        with patch.object(recovery, "BACKOFF", (.1,)), patch("rescue.play_if_current", delayed):
            await self.failure()
            await asyncio.wait_for(clicked.wait(), 3)
            self.g.command("media_stop", {MINI}, False, time.time())
            await self.race_settled()
            await asyncio.sleep(.25)
            self.assertFalse(await self.playing())
            self.assertEqual(self.saved(), 610.25)
            self.assertFalse(self.s.sync_error)

    async def test_no_spurious_fault_after_ordinary_takeover(self):
        await self.setup_player()
        await self.event("playing", "away", MINI)
        self.g.report(MINI,"away","",())
        await self.race_settled()
        self.assertFalse(self.s.sync_error)
        self.assertFalse(self.s.cleanup_pause)
        self.assertFalse(self.link.calls)

    async def test_success_real_delay_duplicates_volume_and_deadline(self):
        await self.setup_player()
        self.g.command("volume_set", {MINI}, False, time.time())
        deadline = self.s.sleep_until
        await self.failure()
        self.link.error()
        await until(lambda: not self.r.held and self.g.session and self.g.session.original[1] == (1, 2), 8)
        self.assertEqual(len(self.link.calls), 1)
        player, stamp = self.link.calls[0]
        self.assertEqual(player, MINI)
        self.assertGreaterEqual(stamp-self.failed, 1.99)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 605.25])
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(self.s.link.player, MINI)
        self.assertEqual(self.s.sleep_until, deadline)
        await self.event("playing", "paused", MINI)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def test_a_loan_that_ends_during_recovery_stays_paused(self):
        await self.setup_player()
        with patch.object(recovery, "BACKOFF", (.1,)), patch.object(recovery, "STABLE_PLAYBACK", .05):
            await self.failure()
            self.s.cache[BOOK["id"]]["end"] = time.time() - 1
            await self.assert_held()

    async def outage(self):
        self.link.state("idle")
        await self.event("playing", "away", self.player)
        for entity in (self.player, NATIVE[self.player]):
            self.g.update(entity, {"state": "unavailable", "attributes": {}}, time.time())
        self.g.report(self.player, "disconnected", "", ())
        await until(lambda: self.s.paused_at and self.g.session and self.g.session.phase == "waiting")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    def speaker_returns(self):
        self.g.devices[self.player] = Mock(connection="c", closed=False)
        self.link.state("idle")
        self.g.report(self.player, "away", "", ())

    async def test_speaker_outage_resumes_further_back_when_the_speaker_returns(self):
        await self.setup_player()
        deadline = self.s.sleep_until
        with patch.object(recovery, "QUIET", .05):
            await self.outage()
            # The speaker's own reports while it rejoins never start the book.
            await self.event("away", "playing", MINI)
            await self.event("playing", "away", MINI)
            await asyncio.sleep(2.2)
            self.assertTrue(self.r.held)
            self.assertEqual(self.link.calls, [])
            self.assertFalse(await self.playing())
            self.speaker_returns()
            await until(lambda: not self.r.held and self.g.session and self.g.session.original[1] == (1, 2), 8)
        self.assertEqual(len(self.link.calls), 1)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 585.25])
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(self.s.link.player, MINI)
        self.assertEqual(self.s.sleep_until, deadline)
        # The longer recap must not erode the bookmark either.
        self.s.last_write = 0
        await self.move(590)
        await self.s.check_timer()
        self.assertEqual(self.saved(), 610.25)
        self.s.last_write = 0
        await self.move(612)
        await self.s.check_timer()
        self.assertEqual(self.saved(), 612)

    async def outage_vetoed(self, veto):
        await self.setup_player()
        with patch.object(recovery, "QUIET", .05):
            await self.outage()
            await veto()
            await until(lambda: self.g.session is None and not self.r.held)
            self.speaker_returns()
            await asyncio.sleep(.4)
        self.assertEqual(self.link.calls, [])
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0])

    async def test_stop_during_an_outage_keeps_the_book_paused(self):
        await self.outage_vetoed(lambda: self.s.play(dict(action="stop", output=MINI)))

    async def test_sleep_timer_expiring_during_an_outage_keeps_the_book_paused(self):
        async def expire():
            self.s.sleep_until = time.time() - 1
            await self.s.check_timer()
        await self.outage_vetoed(expire)
        self.assertIsNone(self.s.sleep_until)

    async def slow_go(self, outage, delay, busy=0):
        # Recover up to the click on a GO! that shows its Pause control late.
        self.enterContext(patch.multiple(recovery, QUIET=.05, BACKOFF=(.1,), STABLE_PLAYBACK=.05))
        await self.fresh()
        await self.setup_player()
        await (self.outage() if outage else self.failure())
        # Only starting is slow. A visible Pause control reacts at once.
        await self.page.evaluate("""([delay, busy]) => {
            const flip = toggle.onclick;
            toggle.onclick = () => {
                if (toggle.ariaLabel !== "Afspil") return flip();
                window.clicked = true;
                setTimeout(() => { flip(); window.started = true; }, delay);
                for (const end = Date.now() + busy; Date.now() < end;);
            };
        }""", [delay * 1000, busy])
        if outage:
            self.speaker_returns()

    async def clicked(self):
        await self.page.wait_for_function("window.clicked", timeout=10000)

    async def accepted(self, action):
        self.assertEqual((await self.s.play(dict(action=action, output=MINI))).status, 200)

    async def assert_paused_once_go_reacts(self):
        # The app's own tick can find the browser free before GO! has reacted.
        await self.s.check_timer()
        await self.page.wait_for_function("window.started", timeout=5000)
        await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertIsNone(self.s.link.player)

    async def intervention_after_the_click(self, outage, delay):
        for action in ("stop", "pause", "speaker"):
            with self.subTest(action=action):
                await self.slow_go(outage, delay)
                await self.clicked()
                if action == "speaker":
                    self.link.state("paused")
                    self.link.cast_state("paused")
                    self.reports.send(self.player, "playing", "paused", time.time())
                else:
                    await self.accepted(action)
                await self.assert_paused_once_go_reacts()

    async def test_stop_or_pause_after_the_outage_click_pauses_a_go_that_takes_900_ms(self):
        await self.intervention_after_the_click(True, .9)

    async def test_stop_or_pause_after_the_outage_click_pauses_a_go_that_takes_1500_ms(self):
        await self.intervention_after_the_click(True, 1.5)

    async def test_stop_or_pause_after_the_outage_click_pauses_a_go_that_takes_2400_ms(self):
        await self.intervention_after_the_click(True, 2.4)

    async def test_stop_or_pause_after_the_cast_error_click_pauses_a_go_that_takes_900_ms(self):
        await self.intervention_after_the_click(False, .9)

    async def test_stop_or_pause_after_the_cast_error_click_pauses_a_go_that_takes_1500_ms(self):
        await self.intervention_after_the_click(False, 1.5)

    async def test_stop_or_pause_after_the_cast_error_click_pauses_a_go_that_takes_2400_ms(self):
        await self.intervention_after_the_click(False, 2.4)

    async def test_stop_while_the_click_is_on_its_way_pauses_a_slow_go(self):
        import rescue
        real, entered = rescue.play_if_current, asyncio.Event()
        async def watched(*args):
            entered.set()
            await real(*args)
        with patch("rescue.play_if_current", watched):
            # The click keeps its browser turn busy, so Stop lands before it returns.
            await self.slow_go(False, 1.5, busy=300)
            await asyncio.wait_for(entered.wait(), 10)
            await asyncio.sleep(.1)
            await self.accepted("stop")
            await self.assert_paused_once_go_reacts()

    async def test_stop_before_a_busy_browser_dispatches_the_click_pauses_a_slow_go(self):
        import rescue
        real, entered = rescue.play_if_current, asyncio.Event()
        async def watched(*args):
            # The browser is busy, so the click goes out late. GO! counts from there.
            await self.page.evaluate("setTimeout(() => { for (const end = Date.now() + 400; Date.now() < end;); })")
            entered.set()
            await real(*args)
        with patch("rescue.play_if_current", watched):
            await self.slow_go(False, 2.4)
            await asyncio.wait_for(entered.wait(), 10)
            await asyncio.sleep(.1)
            await self.accepted("stop")
            await self.assert_paused_once_go_reacts()

    async def test_recovery_running_out_of_time_after_the_click_pauses_a_slow_go(self):
        for stop in (False, True):
            with self.subTest(stop=stop), patch("rescue.RECOVERY_TIMEOUT", 2):
                await self.slow_go(False, 2.2)
                await self.clicked()
                if stop:
                    # The time then runs out while Stop waits for the undo of the click.
                    await self.accepted("stop")
                else:
                    await until(lambda: self.r.key is None, 8)
                # The undo itself must pause the book. After Stop no timer tick would.
                await self.page.wait_for_function("window.started", timeout=5000)
                self.assertFalse(await self.playing())
                self.assertEqual(self.saved(), 610.25)

    async def test_sleep_timer_expiring_after_the_click_pauses_a_slow_go(self):
        expect = Rescue.expect
        async def expiring(rescue, key, verb, timeout):
            value = await expect(rescue, key, verb, timeout)
            if verb == "resume":
                self.s.sleep_until = time.time() + .3
            return value
        import rescue
        undo, undoing = rescue.undo_play, asyncio.Event()
        async def watched(page):
            undoing.set()
            await undo(page)
        for stop in (False, True):
            with self.subTest(stop=stop), patch.object(Rescue, "expect", expiring), patch("rescue.undo_play", watched):
                undoing.clear()
                await self.slow_go(False, 1.5)
                await self.clicked()
                if stop:
                    # A Stop that finds the undo under way waits for it.
                    await asyncio.wait_for(undoing.wait(), 5)
                    await self.accepted("stop")
                await self.assert_paused_once_go_reacts()
                self.assertIsNone(self.s.sleep_until)

    async def test_fast_output_startup_burst_does_not_authorize_seek(self):
        await self.setup_player(NEST)
        deadline = self.s.sleep_until
        self.link.ready = False
        with patch.object(recovery, "BACKOFF", (.10,)):
            await self.failure()
            await until(lambda: self.link.calls)
            await asyncio.sleep(1.8)
            self.link.replace()
            await until(lambda: self.g.session.phase == "settling")
            # First PLAYING interval on a new WAV stream, followed
            # by a longer buffer and an extra quarter second of HA lag.
            await asyncio.sleep(.955)
            self.link.cast_state("buffering")
            await asyncio.sleep(8)
            self.assertEqual(self.saved(), 610.25)
            self.assertEqual(await self.played(), [0])
            self.assertIsNone(self.s.protect_until)
            self.g.report(NEST, "playing", self.link.url, self.link.sid)
            await asyncio.sleep(.25)
            self.link.cast_state("playing")
            await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
        self.assertEqual(len(self.link.calls), 1)
        self.assertEqual(await self.played(), [0, 605.25])
        self.assertEqual(self.s.sleep_until, deadline)

    async def test_rebuffer_during_seek_waits_once_and_preserves_bookmark(self):
        import timeline
        await self.setup_player(NEST)
        seek = timeline.seek
        async def buffering(*args, **kwargs):
            self.link.cast_state("buffering")
            return await seek(*args, **kwargs)

        with (patch.object(recovery, "BACKOFF", (.10,)),
              patch("timeline.seek", side_effect=buffering) as seek_call):
            await self.failure()
            await until(lambda: self.s.protect_until and not self.s.restore_error)
            self.assertFalse(await self.playing())
            self.assertEqual(self.saved(), 610.25)
            self.link.cast_state("playing")
            await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
            seek_call.assert_awaited_once()
        self.assertEqual(len(self.link.calls), 1)
        self.assertEqual(await self.played(), [0, 605.25])
        self.assertEqual(self.saved(), 610.25)

    async def test_pause_while_rebuffering_wins_over_later_readiness(self):
        await self.setup_player(NEST)
        with patch.object(recovery, "BACKOFF", (.10,)):
            await self.failure()
            await until(lambda: self.g.session.phase == "settling")
            self.link.cast_state("buffering")
            await self.event("playing", "paused", NEST)
            self.link.cast_state("playing")
            await self.assert_held()

    async def test_away_first_and_rejection_then_fresh_load(self):
        await self.setup_player(NEST)
        self.link.answers = [False, True]
        with patch.object(recovery, "BACKOFF", (.12, .2)):
            await self.failure(early=True)
            await until(lambda: not self.r.held and self.g.session and self.g.session.original[1] == (1, 3))
        self.assertEqual([x[0] for x in self.link.calls], [NEST, NEST])
        self.assertGreaterEqual(self.link.calls[1][1] - self.link.calls[0][1], .2)
        self.assertEqual(await self.played(), [0, 605.25])

    async def test_ordinary_away_and_racing_cancellation_must_pause(self):
        await self.setup_player()
        await self.event("playing", "away", MINI)
        self.g.report(MINI, "idle", self.link.url, self.link.sid)
        await self.race_settled()
        self.assertEqual(self.link.calls, [])
        self.assertEqual(self.saved(), 610.25)

    async def race_settled(self):
        await until(lambda: self.r.key is None)
        await self.s.check_timer()
        self.assertFalse(await self.playing())

    async def test_user_stop_during_backoff(self):
        await self.setup_player()
        await self.failure()
        await self.s.play({"action":"stop"})
        await self.assert_held()
        self.assertEqual(self.link.calls, [])
        self.assertIsNone(self.s.sleep_until)

    async def test_refused_request_cancels_neither_monitoring_nor_recovery(self):
        await self.setup_player()
        session, view, deadline = self.g.session, self.r.playout, self.s.sleep_until
        beyond = dict(action="seek", timelineId=self.s.timeline_id, output=MINI, position=7201)
        for body in (beyond, dict(action="timer", minutes=7), dict(action="loan", id="nope", output=MINI)):
            key = self.r.key
            self.assertEqual((await self.s.play(body)).status, 400)
            self.assertEqual(self.r.key, key)
            self.assertTrue(self.r.tracking())
        await asyncio.sleep(.05)
        self.assertIs(self.g.session, session)
        self.assertIs(self.r.playout, view)
        with patch.object(recovery, "BACKOFF", (.3,)):
            await self.failure()
            key = self.r.key
            self.assertTrue(self.r.held)
            self.assertEqual((await self.s.play(beyond)).status, 400)
            self.assertEqual((self.r.key, self.r.held), (key, True))
            await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
        self.assertEqual(len(self.link.calls), 1)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 605.25])
        self.assertEqual(self.s.sleep_until, deadline)

    async def test_valid_seek_during_backoff_still_cancels_recovery(self):
        await self.setup_player()
        await self.failure()
        valid = dict(action="seek", timelineId=self.s.timeline_id, output=MINI, position=900)
        self.assertEqual((await self.s.play(valid)).status, 200)
        await until(lambda: self.g.session is None and not self.r.held)
        await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 900)
        self.assertEqual(await self.played(), [0])
        self.assertEqual(self.link.calls, [])

    async def test_intervention_during_seek(self):
        await self.setup_player()
        entered = asyncio.Event()
        async def seek(*args, **kw):
            entered.set()
            await asyncio.sleep(10)
        with patch.object(recovery, "BACKOFF", (.12,)), patch("timeline.seek", seek):
            await self.failure()
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(self.s.play({"action":"pause"}), 1)
            await self.assert_held()
        # The tap is no failed seek. A later Play finds the same point again.
        self.assertFalse(self.s.restore_error)
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual((await self.start(output=MINI)).status, 200)
        self.assertEqual(await self.played(), [0, 605.25])

    async def seek_during_recoverys_own_seek(self, hidden, position=900, slow_reading=False, then=None, queued=False):
        import shelf
        import timeline
        seek, read = timeline.seek, shelf.player_state
        entered, release, moving, shown = asyncio.Event(), asyncio.Event(), False, 0
        await self.setup_player()
        async def slow(*args, **kw):
            nonlocal moving, shown
            if entered.is_set():
                return await seek(*args, **kw)
            entered.set()
            moving = True
            try:
                await release.wait()
                return await seek(*args, **kw)
            except asyncio.CancelledError:
                # The time bar of an abandoned move comes back a moment later.
                shown = time.monotonic() + (30 if then else .4)
                raise
            finally:
                moving = False
        async def reading(page):
            # GO! can hide its time bar while recovery moves it.
            state = await read(page)
            if slow_reading and moving:
                await asyncio.sleep(1)  # Longer than a refusal waits for it.
            return {**state, "duration": 0} if hidden and (moving or time.monotonic() < shown) else state
        with (patch.object(recovery, "BACKOFF", (.12,)), patch("timeline.seek", slow),
              patch.object(shelf, "player_state", reading)):
            await self.failure()
            await asyncio.wait_for(entered.wait(), 5)
            # Recovery's own move marks the place unrestored until it lands.
            self.assertTrue(self.s.restore_error and self.r.held)
            key = self.r.key
            free = asyncio.Event()
            async def busy():
                async with self.s.remote.lock:
                    await free.wait()
            if queued:
                # Something else is next in line for the browser.
                asyncio.create_task(busy())
                await asyncio.sleep(0)
            tapped = asyncio.create_task(self.s.play(dict(
                action="seek", timelineId=self.s.timeline_id, output=self.player, position=position)))
            if then:
                await until(lambda: not self.r.held if queued else self.s.loading)
                await asyncio.sleep(.2)
                started = time.monotonic()
                later = asyncio.create_task(then())
                await asyncio.sleep(.05)
                free.set()
                await later
                self.assertLess(time.monotonic() - started, 1)
                self.assertEqual((await tapped).status, 409)
                await until(lambda: self.g.session is None and not self.r.held)
                self.assertFalse(await self.playing())
                self.assertEqual(self.saved(), 610.25)
                self.assertEqual(await self.played(), [0])
                return
            response = await asyncio.wait_for(tapped, 5)
            if position > 7200:
                # Refused on the length the shelf already knows. Recovery carries on.
                self.assertEqual(response.status, 400)
                self.assertEqual((self.r.key, self.r.held), (key, True))
                release.set()
                await until(lambda: not self.r.held and self.g.session and self.g.session.phase == "armed")
                self.assertTrue(await self.playing())
                self.assertEqual(await self.played(), [0, 605.25])
                self.assertEqual(self.saved(), 610.25)
                return
            self.assertEqual(response.status, 200)
            await until(lambda: self.g.session is None and not self.r.held)
        await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertFalse(self.s.restore_error)
        self.assertEqual(self.saved(), 900)
        self.assertEqual(await self.played(), [0])
        self.assertEqual(len(self.link.calls), 1)

    async def test_seek_during_recoverys_own_seek_is_honoured_and_ends_recovery(self):
        await self.seek_during_recoverys_own_seek(hidden=False)

    async def test_seek_while_recovery_hides_the_time_bar_is_honoured_and_ends_recovery(self):
        await self.seek_during_recoverys_own_seek(hidden=True)

    async def test_seek_beyond_the_end_while_recovery_hides_the_time_bar_changes_nothing(self):
        await self.seek_during_recoverys_own_seek(hidden=True, position=7201)

    async def test_seek_beyond_the_end_is_refused_even_when_go_answers_too_slowly(self):
        await self.seek_during_recoverys_own_seek(hidden=False, position=7201, slow_reading=True)

    async def stop(self):
        self.assertEqual((await self.s.play({"action": "stop"})).status, 200)

    async def test_stop_never_waits_for_a_time_bar_that_stays_hidden(self):
        await self.seek_during_recoverys_own_seek(hidden=True, then=self.stop)

    async def test_stop_behind_a_waiting_seek_never_waits_for_a_hidden_time_bar(self):
        await self.seek_during_recoverys_own_seek(hidden=True, then=self.stop, queued=True)

    async def play_now(self):
        # "Afspil nu" on another loan, in a choice dialog opened before the failure.
        key = self.r.key
        response = await self.start(OTHER, self.player, fromTimeline=self.s.timeline_id)
        self.assertEqual(response.status, 200)
        self.assertFalse(self.r.held)
        await until(lambda: self.g.session and self.g.session.key == self.r.key != key)
        # Nothing of the recovery it ended touches either book afterwards.
        await asyncio.sleep(.2)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(await self.played(), [0])
        self.assertTrue(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def test_play_now_during_recoverys_own_seek_is_honoured_and_ends_recovery(self):
        await self.setup_player()
        entered = asyncio.Event()
        async def seek(*args, **kw):
            await self.move(12)
            entered.set()
            await asyncio.sleep(10)
        with patch.object(recovery, "BACKOFF", (.12,)), patch("timeline.seek", seek):
            await self.failure()
            await asyncio.wait_for(entered.wait(), 5)
            # Recovery has released the speaker and its own move is under way.
            self.assertTrue(self.r.held and self.s.restore_error and not self.s.link.player)
            await self.play_now()
        self.assertEqual(len(self.link.calls), 1)

    async def test_play_now_before_recovery_commits_is_honoured_and_ends_recovery(self):
        await self.setup_player()
        done = asyncio.Event()
        send = self.r.send
        def delay_done(verb, *args):
            if verb == "done":
                done.set()
            else:
                send(verb, *args)
        self.r.send = delay_done
        with patch.object(recovery, "BACKOFF", (.12,)):
            await self.failure()
            await asyncio.wait_for(done.wait(), 3)
            # Recovery has bound the speaker again. Ending it releases the speaker once more.
            self.assertTrue(self.r.held and self.s.link.player == MINI)
            await self.play_now()
        self.assertEqual(len(self.link.calls), 1)

    async def test_request_behind_the_tick_that_finishes_recoverys_pause_is_honoured(self):
        import timeline
        seek = timeline.seek
        for action in ("resume", "prepare"):
            with self.subTest(action=action), patch.object(recovery, "BACKOFF", (.12,)):
                await self.fresh()
                self.marks.clear(BOOK)
                await self.setup_player()
                entered = asyncio.Event()
                async def slow(*args, **kw):
                    if entered.is_set():
                        return await seek(*args, **kw)
                    entered.set()
                    await asyncio.sleep(10)
                with patch("timeline.seek", slow):
                    await self.failure()
                    await asyncio.wait_for(entered.wait(), 5)
                    # The app's own tick waits for the browser when the tap arrives.
                    tick = asyncio.create_task(self.s.check_timer())
                    await asyncio.sleep(.05)
                    self.assertFalse(tick.done())
                    body = dict(action="resume", sample=False, output=self.player)
                    if action == "prepare":
                        body = dict(action="prepare", intent="resume", output=self.player,
                                    sleepUntil=self.s.sleep_until)
                    response = await asyncio.wait_for(self.s.play(body), 8)
                    await tick
                self.assertEqual(response.status, 200)
                if action == "prepare":
                    self.assertIn("ticket", json.loads(response.body))
                    self.assertFalse(await self.playing())
                    self.s.intervene()
                    continue
                # The accepted Play is watched like any other.
                self.assertTrue(await self.playing())
                await until(lambda: self.g.session and self.g.session.key == self.r.key)
                self.assertTrue(self.r.tracking())

    async def test_timer_during_delay(self):
        await self.setup_player()
        self.s.sleep_until = time.time()+.25
        await self.failure()
        await asyncio.sleep(.3)
        await self.s.check_timer()
        await self.assert_held()
        self.assertIsNone(self.s.sleep_until)
        self.assertEqual(self.link.calls, [])

    async def test_next_error_immediately_after_commit_without_away(self):
        await self.setup_player(NEST)
        self.link.answers = [True, True]
        send = self.g.send
        def consecutive(verb, key, value=""):
            send(verb, key, value)
            if verb == "committed" and len(self.link.calls) == 1:
                self.link.error()
        self.g.send = consecutive
        with patch.object(recovery, "BACKOFF", (.10,)), patch.object(recovery, "STABLE_PLAYBACK", .025):
            self.link.error()
            await until(lambda: len(self.link.calls) == 2 and not self.r.held and self.g.session
                        and self.g.session.phase == "armed")
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0, 605.25, 605.25])

    async def test_pause_after_seek_while_rebuffering(self):
        await self.setup_player(NEST)
        send = self.r.send
        def buffering(verb, key, value=""):
            if verb == "seeked":
                self.link.cast_state("buffering")
            send(verb, key, value)
        with patch.object(recovery, "BACKOFF", (.10,)), patch.object(self.r, "send", buffering):
            await self.failure()
            await until(lambda: self.g.session.phase == "rechecking")
            self.g.command("media_pause", {NATIVE[NEST]}, False, time.time())
            self.link.cast_state("playing")
            await self.assert_held()
            await self.s.checkpoint()
        self.assertFalse(self.s.restore_error)
        self.assertEqual(self.saved(), 610.25)

    async def test_rebuffer_during_play_undoes_click(self):
        await self.setup_player(NEST)
        async def late(page, deadline):
            await page.evaluate("toggle.click()")
            self.link.cast_state("buffering")
            await asyncio.sleep(10)
        with patch.object(recovery, "BACKOFF", (.10,)), patch("rescue.play_if_current", late):
            await self.failure()
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0, 605.25])

    async def test_speaker_tap_during_startup(self):
        await self.setup_player()
        self.link.ready = False
        with patch.object(recovery, "BACKOFF", (.15,)):
            await self.failure()
            await until(lambda: self.link.calls)
            self.g.report(MINI, "paused", self.link.url, self.link.sid)
            self.link.replace()
            await self.assert_held()

    async def test_complete_book_never_rewinds(self):
        await self.setup_player()
        await self.move(7200)
        self.link.error()
        await self.race_settled()
        self.assertFalse(self.link.calls)

    async def test_book_change(self):
        await self.setup_player()
        await self.failure()
        await self.start(OTHER, MINI)
        await asyncio.sleep(.1)
        self.assertFalse(self.link.calls)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0])

    async def test_seek_failure_retains_position(self):
        await self.setup_player()
        with patch.object(recovery, "BACKOFF", (.1,)), patch("timeline.seek", return_value=False):
            await self.failure()
            await self.assert_held()
        self.assertTrue(self.s.restore_error)

    async def test_browser_refuses_play_after_deadline(self):
        from rescue import play_if_current
        await self.setup_player()
        await self.page.evaluate("toggle.click()")
        with self.assertRaises(InterruptedError):
            await play_if_current(self.page, time.time()-.1)
        self.assertFalse(await self.playing())
        # Only a start that is checked again may wait for a busy Firefox.
        await self.busy(1)
        with self.assertRaises(InterruptedError):
            await play_if_current(self.page, None)
        self.assertFalse(await self.playing())
        self.assertEqual(await self.played(), [0])

    async def test_cancel_during_inflight_play_does_not_restart_the_book(self):
        await self.setup_player()
        started = asyncio.Event()
        async def late(page, deadline):
            await page.evaluate("toggle.click()")
            started.set()
            await asyncio.sleep(10)
        with patch.object(recovery, "BACKOFF", (.12,)), patch("rescue.play_if_current", late):
            await self.failure()
            await asyncio.wait_for(started.wait(), 3)
            self.g.command("media_stop", {MINI}, False, time.time())
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertIsNone(self.s.link.player)

    async def test_opening_the_library_does_not_disable_recovery(self):
        await self.setup_player()
        self.s.clear_library()
        with patch.object(recovery, "BACKOFF", (.10,)), patch.object(recovery, "STABLE_PLAYBACK", .025):
            await self.failure()
            await until(lambda: not self.r.held)
        self.assertEqual(len(self.link.calls), 1)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 605.25])

    async def test_position_changes_between_pause_and_second_read(self):
        await self.setup_player()
        pause = self.s.pause

        async def change_after_save(page):
            await pause(page)
            if self.r.held:
                self.assertEqual(self.saved(), 610.25)
                await self.move(800)

        with patch.object(self.s, "pause", change_after_save):
            await self.failure()
            await until(lambda: not self.r.held)
        self.assertFalse(self.link.calls)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610.25)

    async def test_timeline_changes_while_waiting(self):
        await self.setup_player()
        with patch.object(recovery, "BACKOFF", (.35,)):
            await self.failure()
            await self.move(800)
            await until(lambda: not self.r.held)
        self.assertFalse(self.link.calls)
        self.assertFalse(await self.playing())

    async def test_failed_save_does_not_reconnect(self):
        await self.setup_player()
        await self.s.check_timer()
        await self.move(615)
        with patch.object(self.s.marks, "save", return_value=False):
            self.link.error()
            await self.race_settled()
            self.assertTrue(self.s.save_error)
            self.assertFalse(self.link.calls)
            self.assertEqual(self.saved(), 610.25)

    async def test_first_failure_during_recap_does_not_erode_bookmark(self):
        await self.setup_player()
        self.link.answers = [True, True]
        with patch.object(recovery, "BACKOFF", (.1,)):
            await self.failure()
            await until(lambda: not self.r.held and self.g.session and self.g.session.original[1] == (1, 2))
            await self.move(607.5)
            await self.failure()
            await until(lambda: not self.r.held and self.g.session and self.g.session.original[1] == (1, 3))
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.played(), [0, 605.25, 605.25])

    async def test_timer_expiry_while_native_player_is_buffering(self):
        await self.setup_player()
        self.link.ready = False
        with patch.object(recovery, "BACKOFF", (.1,)):
            await self.failure()
            await until(lambda: self.link.calls)
            self.s.sleep_until = time.time() - .1
            await self.s.check_timer()
            self.link.replace()
            await self.assert_held()
        self.assertIsNone(self.s.sleep_until)

    async def test_awake_speaker_and_manually_paused_go_never_restarts(self):
        await self.setup_player()
        await self.page.evaluate("toggle.click()")
        self.link.error()
        await self.assert_held()
        self.assertFalse(self.link.calls)

    async def test_real_cast_handler_and_ha_client_via_in_memory_protocol(self):
        from types import SimpleNamespace
        import cast_watch
        import ha_link
        from test_ha_link import Socket

        await self.setup_player()
        self.g.offline()
        await until(lambda: self.r.key is None)
        observer = cast_watch.Observer(MINI, self.g.report)
        observer.new_connection_status(SimpleNamespace(status="CONNECTED"))
        observer.new_cast_status(SimpleNamespace(app_id=cast_watch.MA_APP, session_id="app", transport_id="cast"))

        def packet(mid, state, **kw):
            observer.receive_message(SimpleNamespace(source_id="cast"), {"type":"MEDIA_STATUS",
                "status":[dict(playerState=state,mediaSessionId=mid,**kw)]})

        def stamp():
            return datetime.now(timezone.utc).isoformat()

        def view(token, state):
            return {k:dict(v, entity_id=k, last_updated=stamp())
                    for k,v in pair(MINI,source(token=token),state).items()}

        def media(token):
            return {"contentId":source(token=token), "metadata":{"title":"Biblo GO!"}}

        sock = Socket()
        sock.queue.get_nowait()  # the test begins just after WS auth
        states = view("a","playing")
        states[TIMER] = dict(entity_id=TIMER, state="idle", last_updated=stamp(), attributes={})
        sent = []

        def event(kind, data):
            sock.incoming(dict(id=2 if kind == "state_changed" else 3,type="event",
                event=dict(event_type=kind,time_fired=stamp(),data=data,context=dict(user_id="actor"))))

        def transition(token, state):
            states.update(view(token, state))
            for entity, item in states.items():
                event("state_changed",dict(entity_id=entity,new_state=item))

        async def send(msg):
            result = None
            if msg["type"] == "get_states":
                result = list(states.values())
            elif msg["type"] == "auth/current_user":
                result = {"id":"actor"}
            elif msg["type"] == "config/entity_registry/get":
                owner, uid = cast_watch.TARGETS[MINI]
                ma = msg["entity_id"] == MINI
                result = dict(entity_id=msg["entity_id"], unique_id=owner if ma else uid,
                              platform="music_assistant" if ma else "cast")
            elif msg["type"] == "call_service":
                sent.append(msg)
                event("call_service",msg)
                packet(2,"BUFFERING", media=media("b"))
                transition("b","playing")
                packet(2,"PLAYING")
            sock.reply(msg["id"], result)
        sock.send_json = send
        link = ha_link.Link(sock, self.g, self.reports)
        reader = asyncio.create_task(link.read())
        try:
            await link.start()
            packet(1,"PLAYING",media=media("a"))
            await asyncio.sleep(.02)
            self.r.arm()
            await until(lambda: self.g.session and self.g.session.original)
            with patch.object(recovery,"BACKOFF",(.15,)):
                transition("a","idle")
                packet(1,"IDLE", idleReason="ERROR")
                await until(lambda: self.g.session and self.g.session.original and
                            self.g.session.original[0] == source(token="b"))
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]["service_data"]["media_content_id"], SOURCE)
                self.assertEqual(sent[0]["service_data"]["entity_id"], MINI)
                self.assertEqual(await self.played(), [0,605.25])
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def test_restart_after_failed_recovery(self):
        await self.setup_player()
        self.link.answers = [False, False]
        with patch.object(recovery, "BACKOFF", (.1, .2)):
            await self.failure()
            await self.assert_held()
        self.assertEqual(len(self.link.calls), 2)
        await self.fresh()
        await self.start()
        self.assertEqual(await self.played(), [605.25])


if __name__ == "__main__":
    unittest.main()
