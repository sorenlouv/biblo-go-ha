"""GO! source recovery on an unchanged receiver. No house, network or audio."""
import asyncio
import time
import unittest
from unittest.mock import patch

TEST_TIMER = "timer.example"

import recovery_flow
from recovery_flow import MINI, NEST, NATIVE, until
from playback import PlayerFixture
import recovery
import timeline
from shelf import finished, player_state


class Freeze(PlayerFixture):
    setup_player = recovery_flow.Flow.setup_player
    set_external_timer = recovery_flow.Flow.set_external_timer
    race_settled = recovery_flow.Flow.race_settled

    async def prepare(self, player=NEST):
        await self.setup_player(player)
        self.deadline = self.s.sleep_until
        self.original = self.g.session.original
        self.g.session.active_since -= 10
        # Feed the very same observations used by the one-second timer.
        # Only the last tick, seek, confirmation and cancellation use wall time.
        now, tick = time.time()-.1, time.monotonic()-.1
        state = await player_state(self.page)
        for i in range(9):
            point = dict(state, position=610.25 - int(i == 0))
            self.meter = dict(updated_at=now-9+i, last_signal_at=now-9+min(i, 1),
                              dropped=0, packets=172*(i+1))
            self.assertFalse(self.r.progress.observe(point, self.meter, now-9+i, tick-9+i))
        self.meter.update(updated_at=now, packets=1720)
        self.enterContext(patch("rescue.report", side_effect=lambda: dict(self.meter)))

    async def freeze(self):
        await self.s.check_timer()
        await until(lambda: self.r.held and self.s.paused_at)
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def clicked(self):
        await until(lambda: self.g.session and self.g.session.phase == "resuming")
        async with asyncio.timeout(2):
            while not await self.playing():
                await asyncio.sleep(.01)

    async def test_source_only_recovers_after_fresh_audio_and_progress(self):
        await self.prepare()
        await self.freeze()
        await self.clicked()
        await self.move(606.5)
        await asyncio.sleep(.30)
        self.assertTrue(self.r.held, "an advancing clock alone is insufficient")
        now = time.time()
        self.meter.update(packets=2000, last_signal_at=now, updated_at=now)
        await until(lambda: not self.r.held)
        self.assertTrue(await self.playing())
        self.assertEqual(self.g.session.original, self.original)
        self.assertEqual(self.g.session.phase, "armed")
        self.assertEqual(self.g.session.calls, 1)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(self.s.link.player, NEST)
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.page.evaluate("played"), [0, 605.25])
        self.assertFalse(self.link.calls)
        # A later real Cast error can still use the ordinary reconnect path.
        with patch.object(recovery, "BACKOFF", (.1,)), patch.object(recovery, "STABLE_PLAYBACK", .025):
            self.link.error()
            await until(lambda: len(self.link.calls) == 1 and not self.r.held)
        self.assertEqual(self.g.session.calls, 2)
        self.assertEqual(self.link.calls[0][0], NEST)
        self.assertEqual(self.saved(), 610.25)

    async def test_receiver_rebuffer_restarts_eight_second_window(self):
        await self.prepare()
        self.link.cast_state("buffering")
        self.link.cast_state("playing")
        await self.s.check_timer()
        await until(lambda: not self.r.pending_stall)
        self.assertTrue(await self.playing())
        self.assertIsNotNone(self.r.key)
        self.assertFalse(self.r.held)
        self.assertEqual(self.g.session.calls, 0)
        self.assertFalse(self.link.calls)

    async def test_sound_returns_before_pause_without_resetting_guards(self):
        await self.prepare()
        original = self.g.session
        original.calls = 2
        send = self.g.send
        def healthy(verb, key, value=""):
            if verb == "stalled":
                now = time.time()
                self.meter.update(packets=1800, updated_at=now, last_signal_at=now)
            send(verb, key, value)
        self.g.send = healthy
        await self.s.check_timer()
        await until(lambda: not self.r.pending_stall and self.g.session and self.g.session.phase == "armed")
        self.assertIs(self.g.session, original)
        self.assertEqual(self.g.session.calls, 2)
        self.assertEqual(self.s.link.player, NEST)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls)

    async def test_late_clear_cannot_rearm_after_external_finished(self):
        await self.prepare(MINI)
        send, reply = self.g.send, self.r.send
        def healthy(verb, key, value=""):
            if verb == "stalled":
                now = time.time()
                self.meter.update(packets=1800, updated_at=now, last_signal_at=now)
            send(verb, key, value)
        def retire(verb, key, value=""):
            if verb == "cleared":
                self.g.timer_finished(TEST_TIMER)
            reply(verb, key, value)
        self.g.send, self.r.send = healthy, retire
        await self.s.check_timer()
        await until(lambda: self.r.key is None)
        self.assertIsNone(self.g.session)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls)

    async def test_brief_browser_lock_wait_does_not_lose_the_freeze(self):
        await self.prepare()
        send = self.g.send
        def delay(verb, key, value=""):
            if verb == "stalled":
                self.r.progress.last -= 1.2
            send(verb, key, value)
        self.g.send = delay
        await self.freeze()
        await self.s.play({"action":"pause"})
        await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_audio_alone_timeout_holds_bookmark(self):
        await self.prepare()
        with patch("rescue.VERIFY_AUDIO", .55):
            await self.freeze()
            await self.clicked()
            now = time.time()
            self.meter.update(packets=2000, last_signal_at=now, updated_at=now)
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)
        self.assertIsNone(self.s.link.player)

    async def test_silent_clock_past_bookmark_does_not_replace_it_on_shutdown(self):
        await self.prepare()
        with patch("rescue.VERIFY_AUDIO", .55):
            await self.freeze()
            await self.clicked()
            await self.move(611.75)
            await self.race_settled()
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)
        await self.s.play({"action":"resume", "output":NEST})
        self.assertEqual(await self.page.evaluate("played"), [0, 605.25, 605.25])
        self.assertFalse(self.s.replay_pending)

    async def test_tap_during_confirmation_immediately_pauses(self):
        await self.prepare()
        await self.freeze()
        await self.clicked()
        await asyncio.wait_for(self.event("playing", "paused"), 1.5)
        await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_tap_from_before_play_delivered_after_click_still_wins(self):
        await self.prepare()
        await self.freeze()
        stamp = time.time()
        await self.clicked()
        await asyncio.wait_for(self.s.speaker_event(dict(player=NEST, at=stamp, before="playing",
                                                        state="paused")), 1.5)
        await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_expired_relay_during_rewind_is_not_refreshed_by_play(self):
        await self.prepare()
        original = timeline.seek
        async def late(*args, **kwargs):
            result = await original(*args, **kwargs)
            self.s.link.confirmed -= 51
            return result
        with patch("timeline.seek", late):
            await self.freeze()
            await self.race_settled()
        self.assertTrue(self.s.sync_error)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610.25)

    async def test_snap_forward_and_one_sound_without_progress_do_not_confirm(self):
        await self.prepare()
        original = timeline.seek
        async def snapped(*args, **kwargs):
            result = await original(*args, **kwargs)
            await self.move(605.91)
            return result
        with patch("timeline.seek", snapped), patch("rescue.VERIFY_AUDIO", .6):
            await self.freeze()
            await self.clicked()
            now = time.time()
            self.meter.update(packets=2100, last_signal_at=now, updated_at=now)
            await self.race_settled()
        self.assertEqual(self.saved(), 610.25)
        self.assertEqual(await self.page.evaluate("played"), [0, 605.91])

    async def test_drop_during_seek_does_not_invalidate_later_sound(self):
        await self.prepare()
        await self.freeze()
        self.meter["dropped"] = 1
        await self.clicked()
        now = time.time()
        self.meter.update(packets=2000, last_signal_at=now, updated_at=now)
        await self.move(606.5)
        await until(lambda: not self.r.held)
        self.assertTrue(await self.playing())
        self.assertEqual(self.g.session.phase, "armed")
        self.assertFalse(self.link.calls)

    async def test_user_stop_after_pause_overrides_source_repair(self):
        await self.prepare()
        await self.freeze()
        await self.s.play({"action":"stop"})
        await self.race_settled()
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls)

    async def test_earlier_timer_ends_confirmation(self):
        await self.prepare(MINI)
        self.set_external_timer(time.time()+1.3)
        await self.freeze()
        await self.clicked()
        await self.race_settled()
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_no_resume_after_speaker_change_during_repair(self):
        await self.prepare()
        await self.freeze()
        self.g.report(NEST, "playing", self.link.url, (99, 99))
        await self.race_settled()
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_no_resume_if_guard_budget_exhausted(self):
        await self.prepare()
        self.g.attempts.extend([time.monotonic()] * recovery.BUDGET)
        await self.s.check_timer()
        await self.race_settled()
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610.25)
        self.assertFalse(self.link.calls)

    async def test_natural_completion_retires_both_paths_and_ignores_taps(self):
        await self.prepare()
        await self.move(7200)
        await self.page.evaluate("toggle.click()")
        self.assertTrue(finished(await player_state(self.page)))
        await self.s.check_timer()
        await until(lambda: self.g.session is None)
        self.assertIsNone(self.s.last_point)
        self.assertIsNone(self.s.link.player)
        await self.event("playing", "paused")
        await self.event("paused", "playing")
        self.link.error()
        self.assertFalse(self.link.calls)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(await self.playing())

    async def test_reset_to_zero_completion_between_saves_cannot_resume_on_tap(self):
        await self.setup_player(NEST)
        await self.s.check_timer()
        await self.move(7198)
        await self.s.check_timer()
        self.assertEqual(self.saved(), 610.25)
        await self.page.evaluate("toggle.click()")
        await self.move(0)
        await self.s.check_timer()
        await until(lambda: self.g.session is None)
        self.assertIsNone(self.s.last_point)
        self.assertIsNone(self.s.sleep_until)
        self.assertTrue(self.s.at_end(await player_state(self.page)))
        await self.event("playing", "paused")
        await self.event("paused", "playing")
        self.assertEqual(await self.page.evaluate("played"), [0])
        await self.s.play({"action":"resume", "output":NEST})
        self.assertFalse(self.s.completed)
        self.assertTrue(await self.playing())

    async def test_sample_reset_to_zero_disarms_without_a_saved_point(self):
        await self.setup_player(NEST)
        self.s.current["sample"] = True
        await self.move(7199.5)
        await self.s.check_timer()
        await self.page.evaluate("toggle.click()")
        await self.move(0)
        await self.s.check_timer()
        self.assertIsNone(self.s.link.player)
        self.assertTrue(self.s.at_end(await player_state(self.page)))
        self.assertFalse(self.r.key)
        self.assertIsNone(self.s.sleep_until)

    async def test_pause_before_last_tick_is_never_an_error(self):
        await self.prepare()
        await self.page.evaluate("toggle.click()")
        await self.s.check_timer()
        self.assertFalse(finished(await player_state(self.page)))
        self.assertFalse(self.r.pending_stall)
        self.assertFalse(self.r.held)
        self.assertFalse(self.link.calls)


if __name__ == "__main__":
    unittest.main()
