"""Model HA/Cast interleavings. Only an in-memory sink is available."""
import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import itertools
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

TEST_TIMER = "timer.example"

from recovery_flow import FakeLink, Guard, MINI, NEST, NATIVE, URI, pair, source, until
from test_cast_watch import MSG, RECEIVER, item
import cast_watch
import recovery
from channel import PACING

KEY = "a"*24
TITLES = ("Biblo GO!", "En bog - Biblo GO!")


class Feed(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.g = Guard(lambda *args: self.out.append(args))
        self.url = source(NEST, "wav")
        self.sid = (1, 2)
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.g.online(object(), pair(NEST, self.url, "buffering"))

    def change(self, state):
        for entity, item in pair(NEST, self.url, state).items():
            self.g.update(entity, item, time.time())

    def test_exact_receiver_only_no_play_permission(self):
        stamp = time.monotonic()
        self.g.report(NEST, "buffering", self.url, self.sid, None, stamp)
        self.g.report(NEST, "playing", self.url, self.sid, .05)
        self.assertFalse(self.out)
        self.change("playing")
        key = self.out[0][1]
        self.assertEqual(self.out, [("lead_pcm", key, stamp)])
        self.change("paused")
        self.assertEqual(len(self.out), 1)
        self.g.report(NEST, "paused", self.url, self.sid)
        self.g.renew_pause()
        self.assertEqual(self.out[1:], [("hold_pcm", key)]*2)
        self.g.report(NEST, "playing", self.url, self.sid, 10)
        self.change("playing")
        self.assertEqual(self.out[3:], [("flow_pcm", key)])
        self.g.report(NEST, "idle", "", ())
        self.assertEqual(self.out[-1], ("end_pcm", key))
        self.g.report(NEST, "playing", self.url, (2, 1), 0, time.monotonic())
        self.assertEqual(self.out[-1][0], "begin_pcm")
        self.assertIsNone(self.g.session)
        self.assertNotIn(self.url, str(self.out) + self.logs.getvalue())

    def test_ambiguity_releases_heartbeat_without_authorizing_reconnect(self):
        self.change("playing")
        self.g.report(NEST, "playing", self.url, self.sid)
        self.assertEqual(self.out[0][0], "begin_pcm")
        self.change("paused")
        self.g.report(NEST, "paused", self.url, self.sid)
        self.assertEqual(self.out[-1][0], "hold_pcm")
        self.g.update(NEST, None, time.time())
        self.assertEqual(self.out[-1][0], "flow_pcm")
        self.g.offline()
        self.g.renew_pause()
        self.assertEqual(self.out[-1][0], "end_pcm")

    def test_no_reserve_for_mini_compressed_or_late_join(self):
        for player, fmt in ((MINI, "wav"), (NEST, "mp3"), (MINI, "mp3"), (NEST, "flac/index.m3u8")):
            url = source(player, fmt)
            self.g.cast.clear()
            self.g.online(object(), pair(player, url, "playing"))
            self.g.report(player, "playing", url, self.sid, 0, time.monotonic())
            self.assertEqual(self.out[-1][0], "begin_pcm")
            for entity, item in pair(player, url, "paused").items():
                self.g.update(entity, item, time.time())
            self.g.report(player, "paused", url, self.sid)
            self.g.renew_pause()
            self.assertEqual(self.out[-1][0], "hold_mp3" if fmt == "mp3" else "begin_pcm")

    def test_online_observes_cast_and_unrelated_group_change_ends_hold_immediately(self):
        self.g.offline()
        self.g.report(NEST, "playing", self.url, self.sid, 0)
        self.g.online(object(), pair(NEST, self.url, "playing"))
        self.assertEqual(self.out[-1][0], "begin_pcm")
        self.change("paused")
        self.g.report(NEST, "paused", self.url, self.sid)
        self.assertEqual(self.out[-1][0], "hold_pcm")
        group = "media_player.test_group"
        self.g.update(group, {"state":"idle", "attributes":{"group_members":[group, NEST]}}, time.time())
        self.assertEqual(self.out[-1][0], "flow_pcm")


class Conditions(unittest.IsolatedAsyncioTestCase):
    async def test_ha_rejoin_does_not_combine_old_delay_with_new_feed(self):
        sent = []
        g = Guard(lambda *args: sent.append(args))
        self.addCleanup(g.offline)
        url = source(NEST, "wav")
        g.online(object(), pair(NEST, url, "playing"))
        g.report(NEST, "playing", url, (1, 2), 20)
        for expected in ("delay", "unmeasured"):
            g.message("arm", KEY, NEST)
            await asyncio.sleep(.04)
            g.message("output", "b"*24, KEY)
            self.assertEqual(sent[-1][0], expected)
            g.offline()
            g.online(object(), pair(NEST, url, "playing"))

    async def asyncSetUp(self):
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(recovery, "BACKOFF", (.015, .03)))
        self.enterContext(patch.object(recovery, "READY_TIMEOUT", .16))
        self.enterContext(patch.object(recovery, "STABLE_PLAYBACK", .025))
        self.init()

    def init(self):
        self.received = []
        self.g = Guard(self.receive)
        self.link = FakeLink(self.g)
        self.g.message("arm", KEY, MINI)
        self.deadline = 0

    def receive(self, verb, key, value=""):
        if verb in PACING:
            return  # Feed signals are checked separately in Feed.
        self.received.append(verb)
        reply = dict(error="held", outage="held", stalled="held", check="checked", seek="seeked",
                     resume="done").get(verb)
        if reply:
            self.g.message(reply, key, self.deadline if reply == "held" else "")

    async def asyncTearDown(self):
        self.g.offline()
        self.assertNotIn("http", self.logs.getvalue())
        self.assertNotIn(URI, self.logs.getvalue())
        self.assertNotIn(KEY, self.logs.getvalue())

    async def test_manual_early_finish_while_buffering_disarms_even_a_late_error(self):
        self.link.state("buffering")
        self.g.report(MINI, "buffering", self.link.url, self.link.sid)
        self.g.timer_finished(TEST_TIMER)
        self.assertIsNone(self.g.session)
        self.link.error()
        self.assertFalse(self.link.calls)
        self.assertNotIn("error", self.received)

    async def test_mini_title_waits_for_the_original_stream_and_obeys_both_timers(self):
        from types import SimpleNamespace

        for fault in ("none", "mini", "book", "unknown", "finished", "group", "other", "replacement"):
            self.init()
            attempts = []
            def publish(url, sid, title, current, section):
                if current():
                    attempts.append((url, sid, title))

            self.g.devices[MINI] = SimpleNamespace(publish_title=publish)
            self.link.cast_state("buffering")
            self.g.message("arm", KEY, MINI)
            if fault == "mini":
                end = datetime.fromtimestamp(time.time() + .5, timezone.utc).isoformat()
                self.g.states[TEST_TIMER] = {"state":"active", "attributes":{"finishes_at":end}}
            if fault == "unknown":
                del self.g.states[TEST_TIMER]
            self.g.message("title", KEY, ["Ny lydbog", time.time() + .5 if fault == "book" else 0, None])
            self.assertFalse(self.g.session.original)
            self.assertFalse(self.g.session.title_task)
            if fault == "finished":
                self.g.timer_finished(TEST_TIMER)
            if fault == "replacement":
                self.link.sid = (2, 2)
            if fault == "group":
                self.g.states[MINI]["attributes"]["group_members"] = [MINI, NEST]
            if fault == "other":
                self.g.states[NATIVE[NEST]] = {"state":"paused", "attributes":{
                    "app_name":"Music Assistant", "media_album_name":"Biblo GO!",
                    "media_title":"En anden bog - Biblo GO!"}}
            self.link.cast_state("playing")
            if self.g.session and self.g.session.title_task:
                await self.g.session.title_task
            expected = [(self.link.url, self.link.sid, "Ny lydbog - Biblo GO!")]
            self.assertEqual(attempts, expected if fault == "none" else [], fault)
            self.assertFalse(self.link.calls)
            self.g.offline()

    async def test_metadata_loss_during_retry_backoff_cancels(self):
        self.link.answers = [False, True]
        with patch.object(recovery, "BACKOFF", (.01, .5)):
            self.link.error()
            await until(lambda: self.link.calls)
            s = self.g.session
            self.assertEqual((s.phase, s.sent, s.own), ("waiting", False, False))
            row = pair(MINI, self.link.url, "idle")[MINI]
            row["attributes"].pop("media_content_id")
            self.g.update(MINI, row, time.time())
            self.link.state("idle")
            self.assertIsNone(self.g.session)
            self.assertEqual(len(self.link.calls), 1)
            self.assertNotIn("resume", self.received)

    async def test_external_unknown_expired_and_unavailable(self):
        for timer in (None, {"state":"unavailable"}, {"state":"paused"}, {"state":"active"},
                      {"state":"active","attributes":{"finishes_at":"invalid"}},
                      {"state":"active","attributes":{"finishes_at":"2020-01-01T22:00:00+01:00"}}):
            self.init()
            if timer:
                self.g.states[TEST_TIMER] = timer
            else:
                self.g.states.pop(TEST_TIMER)
            self.link.error()
            await until(lambda: self.g.session is None)
            self.assertFalse(self.link.calls)
            self.assertNotIn("resume", self.received)

    async def test_external_expiry_before_during_and_after_idle_transition(self):
        for stage in ("first", "idle", "backoff", "loading"):
            self.init()
            self.link.ready = False
            if stage == "idle":
                self.link.state("idle")
            if stage in ("backoff", "loading"):
                self.link.error()
            if stage == "loading":
                await until(lambda: self.link.calls)
            self.g.update(TEST_TIMER, {"state":"idle"}, time.time())
            if stage in ("first", "idle"):
                self.link.error()
            await until(lambda: self.g.session is None)
            self.assertEqual(len(self.link.calls), int(stage == "loading"))
            self.assertNotIn("resume", self.received)

    async def test_external_earliest_deadline_and_cancelled_timeout_after_commit(self):
        cutoff = time.time() + .75
        self.g.states[TEST_TIMER] = {"state":"active","attributes":{
            "finishes_at":datetime.fromtimestamp(cutoff,timezone.utc).isoformat()}}
        self.deadline = time.time()+30
        self.link.error()
        self.assertAlmostEqual(self.g.session.deadline, cutoff, places=4)
        await until(lambda: "committed" in self.received)
        self.assertTrue(self.g.session.expiry.cancelled())
        self.link.answers = [True]
        self.deadline = time.time()+.03
        self.link.error()
        self.assertEqual(self.g.session.deadline, self.deadline)
        await until(lambda: self.g.session is None)
        self.assertEqual(self.received.count("resume"), 1)

    async def test_external_expiry_disarms_even_a_late_error(self):
        for remaining in (-5, 120):
            self.init()
            cutoff = datetime.fromtimestamp(time.time()+remaining, timezone.utc).isoformat()
            self.g.states[TEST_TIMER] = {"state":"active","attributes":{"finishes_at":cutoff}}
            self.g.update(TEST_TIMER, {"state":"idle"}, time.time())
            if remaining < 0:
                self.assertIsNone(self.g.session)
                self.link.error()
                self.assertFalse(self.link.calls)
            else:
                self.assertIsNotNone(self.g.session)
                self.g.session.timer_changed -= recovery.MAX_SKEW+1
                self.link.error()
                await until(lambda: "committed" in self.received)

    async def test_duplicate_held_cannot_replace_deadline_or_cancel_a_future_session(self):
        self.deadline = time.time() + .2
        self.link.error()
        s = self.g.session
        original = s.task
        self.g.message("held", KEY, 0)
        self.assertEqual(self.g.session.deadline, self.deadline)
        self.g.message("cancel", KEY)
        self.init()
        self.g.expire_recovery(s, original)
        self.assertIsNotNone(self.g.session)

    async def test_external_timer_never_controls_fast_output(self):
        self.g.offline()
        self.link = FakeLink(self.g, NEST)
        self.g.message("arm", KEY, NEST)
        self.link.error()
        self.g.timer_finished(TEST_TIMER)
        self.g.update(TEST_TIMER, None, time.time())
        await until(lambda: "committed" in self.received)
        self.assertEqual([x[0] for x in self.link.calls], [NEST])

    async def test_cast_rejoin_rebinds_only_the_same_playing_session(self):
        self.g.report(MINI, "disconnected", "", ())
        self.assertIsNone(self.g.verified)
        self.assertIsNone(self.g.session.active_since)
        self.g.report(MINI, "playing", self.link.url, (2, 1))
        self.assertEqual(self.g.session.original, (self.link.url, (2, 1)))
        self.assertEqual(self.g.verified, (KEY, MINI, self.g.session.original))
        self.assertFalse(self.link.calls or self.received)
        self.g.report(MINI, "error", self.link.url, (2, 1))
        self.assertIn("error", self.received)
        self.g.report(MINI, "disconnected", "", ())
        self.assertIsNone(self.g.session)

    async def test_rejoin_waits_for_both_playing_reports_after_buffering(self):
        self.g.report(MINI, "disconnected", "", ())
        self.g.report(MINI, "buffering", self.link.url, (2, 1))
        self.link.state("buffering")
        self.g.report(MINI, "playing", self.link.url, (2, 1))
        self.assertIsNone(self.g.verified)
        self.link.state("playing")
        self.assertEqual(self.g.verified, (KEY, MINI, (self.link.url, (2, 1))))
        self.assertFalse(self.link.calls or self.received)

    async def test_cast_disconnect_never_preserves_an_intervention_or_old_error(self):
        for change in ("other", "pause", "error", "away"):
            self.init()
            self.g.report(MINI, "disconnected", "", ())
            if change == "pause":
                self.link.state("paused")
            elif change == "other":
                self.g.report(MINI, "playing", self.link.url, (2, 2))
            else:
                self.g.report(MINI, change, self.link.url, self.link.sid)
            self.assertIsNone(self.g.session)
            self.assertFalse(self.link.calls)
            self.assertNotIn("error", self.received)

    async def test_unmatched_and_old_errors(self):
        for url, sid in ((self.link.url, (2,1)), (source(token="b"),(1,1)), ("",())):
            self.init()
            self.g.report(MINI, "error", url, sid)
            self.link.state("idle")
            await asyncio.sleep(.035)
            self.assertFalse(self.link.calls)
        self.init()
        self.g.report(NEST, "error", source(NEST), (1,1))
        self.link.state("idle")
        self.g.session.idle_at -= 2
        self.link.error()
        self.assertFalse(self.g.session)
        self.assertNotIn("error", self.received)

    async def test_source_stall_vetoes_before_seek(self):
        for fault in ("pause", "stop", "volume", "timer", "finish", "takeover", "offline",
                      "buffer", "unknown", "group", "other", "cast_error", "replaced"):
            self.init()
            self.g.session.active_since -= 10
            self.g.message("stall", KEY)
            self.assertIn("stalled", self.received)
            if fault in ("pause", "stop", "volume"):
                service = "volume_set" if fault == "volume" else "media_" + fault
                self.g.command(service, {NATIVE[MINI]}, False, time.time())
            elif fault == "timer":
                self.g.update(TEST_TIMER, {"state":"idle"}, time.time())
            elif fault == "finish":
                self.g.timer_finished(TEST_TIMER)
            elif fault == "offline":
                self.g.offline()
            elif fault == "buffer":
                self.link.cast_state("buffering")
            elif fault == "unknown":
                self.g.update(MINI, None, time.time())
            elif fault == "cast_error":
                self.link.error()
            elif fault == "replaced":
                self.g.report(MINI, "playing", source(token="d"), (1, 3))
            elif fault == "other":
                self.g.update(NEST, pair(NEST, source(NEST), "playing")[NEST], time.time())
            else:
                row = pair(MINI, self.link.url, "playing")[MINI]
                row["attributes"].update({"source":"Radio"} if fault == "takeover"
                                         else {"group_members":[MINI, NEST]})
                self.g.update(MINI, row, time.time())
            await asyncio.sleep(.01)
            self.assertIsNone(self.g.session, fault)
            self.assertFalse(self.link.calls)
            self.assertNotIn("seek", self.received)
            self.assertNotIn("resume", self.received)

    async def test_stale_and_duplicate_source_alerts_never_recast(self):
        self.g.session.active_since -= 10
        self.g.message("stall", "b"*24)
        self.assertFalse(self.received)
        self.g.message("stall", KEY)
        self.g.message("stall", KEY)
        await until(lambda: "committed" in self.received)
        self.g.message("stall", KEY)
        self.assertIn("defer", self.received)
        self.assertEqual(self.received.count("resume"), 1)
        self.assertEqual(self.g.session.calls, 1)
        self.assertEqual(self.g.session.original, (self.link.url, self.link.sid))
        self.assertFalse(self.link.calls)

    async def test_freeze_report_between_idle_and_cast_error_keeps_cast_armed(self):
        self.g.session.active_since -= 10
        self.link.state("idle")
        self.g.message("stall", KEY)
        self.assertEqual(self.received, ["defer"])
        self.link.error()
        await until(lambda: "committed" in self.received)
        self.assertEqual(len(self.link.calls), 1)
        self.assertEqual(self.received.count("resume"), 1)

    async def test_arm_during_long_startup_buffer_or_intervention(self):
        for event in ("playing", "paused", "error"):
            self.init()
            self.g.message("cancel", KEY)
            self.link.cast_state("buffering")
            self.g.message("arm", KEY, MINI)
            session = self.g.session
            session.started -= 9
            self.assertFalse(session.original)
            self.link.cast_state(event)
            if event == "playing":
                self.assertEqual(session.original, (self.link.url, self.link.sid))
                self.assertIs(self.g.session, session)
            else:
                self.assertIsNone(self.g.session)
            self.assertFalse(self.link.calls)

    async def test_ha_takeover_before_own_command_never_authorizes_play(self):
        async def play(player):
            self.link.calls.append((player, time.monotonic()))
            self.link.replace()
            self.g.command("play_media", {player}, True, time.time())
            self.g.update(NEST, {"state":"idle"}, time.time())
            return True
        self.link.play = play
        self.link.error()
        await until(lambda: self.g.session is None)
        self.assertNotIn("seek", self.received)
        self.assertNotIn("resume", self.received)
        self.assertIn("before command", self.logs.getvalue())

    async def test_direct_cast_can_arrive_before_ha_command(self):
        async def play(player):
            self.link.url, self.link.sid = source(token="c"), (1, 2)
            self.g.report(MINI, "playing", self.link.url, self.link.sid)
            self.g.command("play_media", {player}, True, time.time())
            self.link.state("playing")
            return True
        self.link.play = play
        self.link.error()
        await until(lambda: "committed" in self.received)

    async def test_duplicate_replies_and_consecutive_starts(self):
        timestamps = []
        def duplicate(verb, key, value=""):
            self.receive(verb, key, value)
            if verb == "seek":
                timestamps.append(time.monotonic())
            if reply := dict(check="checked", seek="seeked", resume="done").get(verb):
                self.g.message(reply, key, "")
        self.g.send = duplicate
        self.link.answers = [True, True]
        for n in (1, 2):
            self.link.error()
            await until(lambda: self.received.count("committed") == n)
            self.assertGreaterEqual(timestamps[-1] - self.link.calls[-1][1], recovery.STABLE_PLAYBACK)
            self.assertFalse(self.g.session.own)
            self.assertTrue(self.g.session.signals.empty())
            self.assertIsNone(self.g.session.playing_since)
            self.assertEqual(self.received.count("resume"), n)

    async def test_native_lag_and_metadata_or_timer_loss_during_rebuffer(self):
        for event in ("ready", "title", "url", "stale", "timer", "finish"):
            self.init()
            old_url = self.link.url
            self.link.error()
            await until(lambda: self.g.session.phase == "settling")
            entity = NATIVE[MINI]
            row = pair(MINI, self.link.url, "buffering")[entity]
            self.g.update(entity, row, time.time())
            self.assertIsNone(self.g.session.playing_since)
            if event == "ready":
                await asyncio.sleep(.035)
                self.assertNotIn("seek", self.received)
                self.link.state("playing")
                await until(lambda: "committed" in self.received)
                continue
            if event == "finish":
                self.g.timer_finished(TEST_TIMER)
            elif event == "timer":
                self.g.update(TEST_TIMER, {"state": "paused"}, time.time())
            else:
                if event == "stale":
                    row["attributes"]["media_content_id"] = old_url
                else:
                    row["attributes"].pop("media_title" if event == "title" else "media_content_id")
                self.g.update(entity, row, time.time())
            self.assertIsNone(self.g.session)
            self.assertNotIn("resume", self.received)

    async def test_never_armed(self):
        for event in ("paused", "away", "idle"):
            self.init()
            self.g.report(MINI, event, self.link.url, self.link.sid)
            self.link.error()
            self.assertFalse(self.g.session)
            self.assertNotIn("error", self.received)
        self.init()
        self.g.message("cancel", KEY)
        self.g.message("arm", KEY, "media_player.unrelated")
        self.link.error()
        self.assertNotIn("error", self.received)

    async def test_arm_not_verified_or_offline_expires_without_events(self):
        self.g.offline()
        self.received.clear()
        self.g.message("arm", KEY, MINI)
        self.assertEqual(self.received, ["cancel"])
        self.g.online(self.link, {})
        with patch.object(recovery, "ARM_WINDOW", .025):
            self.g.message("arm", KEY, MINI)
            await until(lambda: self.g.session is None)
        self.assertEqual(self.received, ["cancel","cancel"])

    async def test_bad_deadline_never_grants_recovery(self):
        for value in (float("nan"), -1, None, "1337", {}):
            self.init()
            self.deadline = value
            self.link.error()
            self.assertIsNone(self.g.session)
            self.assertFalse(self.link.calls)

    async def test_empty_metadata_while_loading_cannot_establish_readiness(self):
        self.link.ready = False
        self.link.error()
        await until(lambda: self.link.calls)
        for entity, state in pair(MINI,self.link.url,"idle").items():
            state["attributes"].pop("media_content_id")
            state["attributes"].pop("media_title",None)
            self.g.update(entity,state,time.time())
        self.assertIsNotNone(self.g.session)
        self.assertFalse(self.g.ready(self.g.session))
        self.link.replace()
        await until(lambda: "committed" in self.received)
        self.assertEqual(len(self.link.calls),1)

    async def test_partial_identity_before_dispatch_refuses_reconnect(self):
        self.link.error()
        row = pair(MINI,self.link.url,"idle")[MINI]
        row["attributes"].pop("media_content_id")
        self.g.update(MINI,row,time.time())
        self.assertIsNone(self.g.session)
        self.assertFalse(self.link.calls)

    async def test_idle_alone_or_missing_second_confirmation(self):
        self.link.state("idle")
        await asyncio.sleep(.04)
        self.assertFalse(self.received)
        self.init()
        self.g.report(MINI, "error", self.link.url, self.link.sid)
        await until(lambda: not self.g.session)
        self.assertFalse(self.link.calls)

    async def test_all_interventions_before_dispatch(self):
        for service in ("media_pause","media_play_pause","media_stop","select_source",
                        "turn_off","join","volume_set","play_media"):
            for target in (MINI, NATIVE[MINI], None):
                self.init()
                self.link.error()
                self.g.command(service, {target} if target else set(), False, time.time())
                self.assertIsNone(self.g.session)
                self.assertNotIn("resume", self.received)
                self.assertFalse(self.link.calls)

    async def test_changes_competing_with_reconnect(self):
        for entity, state, attrs in (
                (MINI,"unavailable",{}),(NATIVE[MINI],"off",{}),(MINI,"paused",{}),
                (MINI,"idle",dict(source="Radio")), (MINI,"idle",dict(media_content_id="other")),
                (MINI,"idle",dict(group_members=[MINI,NEST])),
                (NEST,"playing",dict(group_members=[NEST,MINI])),
                (NEST,"playing",dict(source="Biblo GO!")),
                (NATIVE[MINI],"idle",dict(media_title="another")),
                (NATIVE[MINI],"idle",dict(app_name="Spotify")),
                (NATIVE[MINI],"idle",dict(volume_level=.8)),
                (NATIVE[MINI],"idle",dict(is_volume_muted=True)),
                (NATIVE[MINI],"idle",dict(media_content_id=source(NEST)))):
            self.init()
            self.link.error()
            row = self.g.states.get(entity, {"attributes": {}})
            self.g.update(entity, dict(state=state,attributes={**row["attributes"],**attrs}), time.time())
            self.assertIsNone(self.g.session, (entity,attrs))
            self.assertFalse(self.link.calls)

    async def test_disconnect_and_stale_state(self):
        self.link.error()
        self.g.offline()
        self.assertIsNone(self.g.session)
        self.init()
        self.link.error()
        self.g.update(MINI, self.g.states[MINI], time.time()-10)
        self.assertIsNone(self.g.session)

    async def test_ambiguous_dispatch_not_repeated(self):
        self.link.answers = [None]
        self.link.error()
        await until(lambda: not self.g.session)
        self.assertEqual(len(self.link.calls), 1)
        self.assertNotIn("resume", self.received)

    async def test_no_ready_on_buffering_or_same_stream(self):
        for repeat in (True, False):
            self.init()
            self.link.ready = False
            self.link.error()
            await until(lambda: self.link.calls)
            if not repeat:
                self.g.report(MINI, "buffering", source(token="b"), (1,2))
                self.link.url = source(token="b")
            self.link.state("playing")
            await until(lambda: not self.g.session)
            self.assertNotIn("seek", self.received)
            self.assertNotIn("resume", self.received)

    def replacement_status(self, state):
        self.g.report(MINI, state, self.link.url, self.link.sid)

    async def test_short_buffer_even_between_polls_restarts_the_wait(self):
        self.link.error()
        await until(lambda: self.g.session.phase == "settling")
        previous = self.g.session.playing_since
        self.replacement_status("buffering")
        self.assertIsNone(self.g.session.playing_since)
        self.replacement_status("playing")
        self.assertGreater(self.g.session.playing_since, previous)
        self.assertFalse(self.g.stable(self.g.session))
        await until(lambda: "committed" in self.received)
        self.assertEqual(self.received.count("resume"), 1)

    async def test_buffering_does_not_buy_time_or_permit_new_receiver(self):
        for fault in ("timeout", "stop", "timer", "pause", "new", "volume", "away", "idle", "metadata"):
            self.init()
            if fault == "timer":
                self.deadline = time.time() + .10
            self.link.error()
            await until(lambda: self.g.session.phase == "settling")
            self.replacement_status("buffering")
            if fault == "stop":
                self.g.command("media_stop", {MINI}, False, time.time())
            elif fault == "pause":
                self.replacement_status("paused")
            elif fault == "new":
                self.g.report(MINI, "buffering", self.link.url, (1, 3))
            elif fault == "volume":
                self.g.command("volume_set", {NATIVE[MINI]}, False, time.time())
            elif fault == "away":
                self.g.report(MINI, "away", "", ())
            elif fault == "idle":
                self.link.state("idle")
            elif fault == "metadata":
                row = pair(MINI, self.link.url, "buffering")[MINI]
                del row["attributes"]["media_content_id"]
                self.g.update(MINI, row, time.time())
            if fault not in ("timer", "timeout"):
                self.assertIsNone(self.g.session, fault)
            await until(lambda: self.g.session is None, .5)
            self.replacement_status("playing")
            self.assertNotIn("seek", self.received, fault)
            self.assertNotIn("resume", self.received, fault)
            self.assertEqual(len(self.link.calls), 1)

    async def test_buffer_during_last_ha_refresh_requires_new_agreement(self):
        timestamps = []
        async def refresh():
            if self.g.session.phase == "rechecking":
                timestamps.append(time.monotonic())
                if len(timestamps) == 1:
                    self.replacement_status("buffering")
                    self.replacement_status("playing")
            return True

        self.link.refresh = refresh
        self.link.error()
        await until(lambda: "committed" in self.received)
        self.assertEqual(len(timestamps), 2)
        self.assertGreaterEqual(timestamps[1] - timestamps[0], recovery.STABLE_PLAYBACK)
        self.assertEqual(self.received.count("seek"), 1)
        self.assertEqual(len(self.link.calls), 1)

    async def test_different_source_after_ha_accepted(self):
        self.link.error()
        await until(lambda: self.link.calls)
        self.g.report(MINI, "playing", source(token="c"), (1,3))
        self.assertIsNone(self.g.session)
        self.assertNotIn("resume", self.received)

    async def test_refresh_cannot_grant_a_late_rebuffer_more_time(self):
        async def refresh():
            if self.g.session.phase == "rechecking":
                self.replacement_status("buffering")
                await asyncio.sleep(recovery.READY_TIMEOUT)
                self.replacement_status("playing")
                await asyncio.sleep(recovery.STABLE_PLAYBACK + .01)
            return True

        self.link.refresh = refresh
        self.link.error()
        await until(lambda: self.g.session is None, 1)
        self.assertNotIn("resume", self.received)
        self.assertEqual(self.received.count("seek"), 1)
        self.assertEqual(len(self.link.calls), 1)

    async def test_budget_even_across_rearms(self):
        for i in range(recovery.BUDGET+1):
            self.link.answers = [True]
            self.link.error()
            await until(lambda: not self.g.session or self.g.session.phase == "armed")
        self.assertEqual(len(self.link.calls), recovery.BUDGET)
        self.assertIsNone(self.g.session)
        self.assertIn("retry budget exhausted", self.logs.getvalue())

    async def test_slow_failures_also_hit_a_hard_limit(self):
        for i in range(recovery.SESSION_LIMIT+1):
            self.link.answers = [True]
            self.g.attempts.clear()  # simulate more than ten minutes of playback
            self.link.error()
            await until(lambda: not self.g.session or self.g.session.phase == "armed")
        self.assertEqual(len(self.link.calls), recovery.SESSION_LIMIT)
        self.assertIsNone(self.g.session)

    async def test_reassigned_entity_never_gets_a_command(self):
        async def changed(*args):
            return False
        self.link.identity = changed
        self.link.error()
        await until(lambda: not self.g.session)
        self.assertFalse(self.link.calls)
        self.assertIn("identity changed", self.logs.getvalue())

    async def test_previous_error_after_success(self):
        old = self.link.url, self.link.sid
        self.link.error()
        await until(lambda: self.g.session and self.g.session.phase == "armed")
        self.g.report(MINI, "error", *old)
        self.assertEqual(len(self.link.calls), 1)
        self.assertEqual(self.received.count("resume"), 1)

    def lose(self, *, idle=True):
        if idle:
            self.link.state("idle")
        for entity in (MINI, NATIVE[MINI]):
            self.g.update(entity, {"state": "unavailable", "attributes": {}}, time.time())
        self.g.report(MINI, "disconnected", "", ())

    def back(self, state="idle", *, linked=True, cast="away", ours=False, reason=None, **attributes):
        self.g.devices[MINI] = Mock(connection="c" if linked else None, closed=False)
        states = pair(MINI, self.link.url, state)
        states[NATIVE[MINI]]["attributes"].update(attributes)
        for entity, item in states.items():
            self.g.update(entity, item, time.time())
        self.again(cast, ours, reason)

    def again(self, cast, ours=True, reason=None):
        # The lost Cast session, seen again through a new connection.
        self.g.report(MINI, cast, *((self.link.url, (9, *self.link.sid[1:])) if ours else ("", ())),
                      **({"reason": reason} if reason else {}))

    def clear_logs(self):
        self.logs.seek(0)
        self.logs.truncate()

    async def wire(self, title=TITLES[0]):
        # The real observer, reporting to the Guard as guard.py connects them.
        self.g.message("cancel", KEY)
        self.watch = self.g.devices[MINI] = cast_watch.Observer(MINI, self.g.report)
        self.connect()
        await self.packet("PLAYING", media=item(self.link.url))
        # The shelf publishes the book's title on the stream it started.
        self.old = item(self.link.url, title)
        self.old["metadata"]["albumName"] = "Biblo GO!"
        await self.packet("PLAYING", media=self.old)
        self.g.message("arm", KEY, MINI)
        self.assertTrue(self.g.session.original)
        self.link.ready = False
        self.received.clear()

    def connect(self):
        self.watch.new_connection_status(SimpleNamespace(status="CONNECTED"))
        self.watch.new_cast_status(SimpleNamespace(**RECEIVER))

    async def packet(self, state, mid=1, **fields):
        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": [
            {"playerState": state, "mediaSessionId": mid, **fields}]})
        await asyncio.sleep(0)

    def lost(self):
        self.link.state("idle")
        for entity in (MINI, NATIVE[MINI]):
            self.g.update(entity, {"state": "unavailable", "attributes": {}}, time.time())

    async def drop(self):
        # HA loses the speaker, then PyChromecast closes our channel and reports the loss.
        self.lost()
        self.watch.channel_disconnected()
        self.watch.new_connection_status(SimpleNamespace(status="LOST"))
        await asyncio.sleep(0)
        self.assertEqual(self.received, ["outage"])

    async def loading(self, reason="ERROR"):
        # MA's replacement. The outer row is the item it replaces.
        self.fresh = source(token="b")
        await self.packet("IDLE", idleReason=reason, extendedStatus={
            "playerState": "LOADING", "mediaSessionId": 2, "media": item(self.fresh)})

    async def started(self):
        self.link.url = self.fresh
        self.link.state("playing")
        await self.packet("PLAYING", 2)

    async def test_outage_holds_until_the_same_speaker_returns_idle(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.lose()
        self.assertEqual(self.received, ["outage"])
        self.assertEqual(self.g.session.phase, "waiting")
        await asyncio.sleep(.08)
        # HA shows the dead stream playing for a few seconds on return.
        self.back("playing", linked=False)
        await asyncio.sleep(.08)
        self.back("idle", linked=False)
        await asyncio.sleep(.08)
        self.assertEqual(self.link.calls, [])
        self.back()
        await until(lambda: "committed" in self.received)
        self.assertEqual(self.received, ["outage", "check", "seek", "resume", "committed"])
        self.assertEqual(len(self.link.calls), 1)
        s = self.g.session
        self.assertEqual((s.phase, s.outage, s.original), ("armed", False, (self.link.url, (1, 2))))
        for line in ("GO! lost output 2. Holding the story.", "GO! output 2 returned.", "GO! recovery complete."):
            self.assertIn(line, self.logs.getvalue())
        # The replacement stream is covered like any other.
        self.link.answers = [True]
        self.link.error()
        await until(lambda: self.received.count("committed") == 2)

    async def test_cast_link_lost_before_ha_notices(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.g.report(MINI, "disconnected", "", ())
        self.link.state("idle")
        self.assertEqual(self.received, [])
        self.assertIsNotNone(self.g.session)
        self.lose(idle=False)
        self.assertEqual(self.received, ["outage"])
        # The reconnected receiver may not have reported its media yet.
        self.back(cast="disconnected")
        await until(lambda: "committed" in self.received)

    async def test_outage_gives_up_on_a_busy_changed_or_unobserved_speaker(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.enterContext(patch.object(recovery, "OUTAGE_LIMIT", .25))
        for returned, reason in (
                (dict(state="playing"), "speaker did not return: speaker"),
                (dict(app_name="Spotify"), "speaker did not return: speaker"),
                (dict(volume_level=.8), "speaker did not return: volume"),
                (dict(volume_level=0), "speaker did not return: volume"),
                (dict(linked=False), "speaker did not return: Cast link"),
                (dict(cast="idle"), "speaker did not return: Cast session"),
                (dict(cast="error"), "speaker did not return: Cast session"),
                (None, "speaker did not return: speaker"),
                (dict(cast="playing"), "another stream on the speaker"),
                (dict(state="playing", app_name="Spotify"), "another stream on the speaker"),
                (dict(state="playing", media_content_id="other"), "another stream on the speaker"),
                (dict(is_volume_muted=True), "speaker muted"),
                (dict(state="paused"), "paused on the speaker"),
                (dict(cast="paused", ours=True), "paused on the speaker")):
            with self.subTest(returned=returned):
                self.init()
                self.clear_logs()
                self.lose()
                if returned:
                    self.back(**returned)
                await until(lambda: self.g.session is None)
                self.assertEqual(self.link.calls, [])
                self.assertEqual(self.received, ["outage", "cancel"])
                self.assertIn("GO! recovery cancelled: " + reason, self.logs.getvalue())

    async def test_a_stop_on_the_returned_speaker_is_not_a_failed_stream(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # The lost stream plays on from the speaker's buffer, then ends.
        for seen, ends, resumes in (
                ("playing", [("idle", True)], False),
                ("playing", [("away", False)], False),
                ("playing", [("buffering", True), ("idle", True)], False),
                ("playing", [("error", True)], True),
                ("playing", [("error", True), ("away", False)], True),
                ("playing", [("disconnected", False)], True),
                # Nobody can finish a live stream, so that is no Stop either.
                ("playing", [("idle", True, "FINISHED")], True),
                ("playing", [("idle", True, "FINISHED"), ("away", False)], True),
                ("playing", [("idle", True, "FINISHED"), ("idle", True)], False),
                ("playing", [("idle", True, "CANCELLED")], False),
                ("playing", [("idle", True, "ERROR")], False),
                # An error on a stream never seen playing arrives as idle.
                ("buffering", [("idle", True)], True),
                ("buffering", [("idle", True, "ERROR")], True),
                ("buffering", [("idle", True, "FINISHED")], True),
                # Cast names a Stop even there.
                ("buffering", [("idle", True, "CANCELLED")], False),
                ("buffering", [("idle", True, "INTERRUPTED")], False),
                # A report heard too late vouches for no stream, but a person's act still counts.
                ("buffering", [("away", False)], True),
                ("buffering", [("away", False, "ERROR")], True),
                ("buffering", [("away", False, "CANCELLED")], False),
                ("buffering", [("away", False, "INTERRUPTED")], False),
                ("buffering", [("away", False, "PAUSED")], False)):
            with self.subTest(seen=seen, ends=ends):
                self.init()
                self.clear_logs()
                self.lose()
                self.back("playing", cast=seen, ours=True)
                await asyncio.sleep(.08)
                self.assertEqual(self.received, ["outage"])
                for end in ends[:-1]:
                    self.again(*end)
                self.back(**dict(zip(("cast", "ours", "reason"), ends[-1])))
                if resumes:
                    await until(lambda: "committed" in self.received)
                    continue
                self.assertIsNone(self.g.session)
                await asyncio.sleep(.1)
                self.assertEqual(self.link.calls, [])
                self.assertIn("GO! recovery cancelled: stopped on the speaker", self.logs.getvalue())

    async def test_cast_tells_a_stop_from_a_lost_stream_that_ended_by_itself(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # The first status our returned connection gets for the lost stream,
        # and the reason that stream then goes idle with.
        for title, (first, reason, resumes) in itertools.product(TITLES, (
                ("BUFFERING", "CANCELLED", False), ("BUFFERING", "INTERRUPTED", False),
                ("BUFFERING", "ERROR", True), ("BUFFERING", "FINISHED", True), ("BUFFERING", None, True),
                # The stream had already ended when our connection returned.
                (None, "CANCELLED", False), (None, "INTERRUPTED", False),
                (None, "ERROR", True), (None, "FINISHED", True), (None, None, True),
                ("PLAYING", "CANCELLED", False), ("PLAYING", "INTERRUPTED", False), ("PLAYING", None, False),
                ("PLAYING", "ERROR", True), ("PLAYING", "FINISHED", True))):
            with self.subTest(title=title, first=first, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                await self.drop()
                self.connect()
                if first:
                    self.link.state("playing")
                    await self.packet(first, media=self.old)
                    await self.packet("IDLE", idleReason=reason)
                else:
                    await self.packet("IDLE", idleReason=reason, media=self.old)
                self.link.state("idle")
                # The log names how Cast said the stream ended, and nothing else about it.
                # An error on a stream our own connection saw playing is a confirmed one.
                ending = "Cast error" if (first, reason) == ("PLAYING", "ERROR") else f"Cast idle, {reason or 'unnamed'}"
                if resumes:
                    await until(lambda: self.link.calls)
                    await self.loading(reason)
                    await self.started()
                    await until(lambda: "committed" in self.received)
                    self.assertIn(f"GO! output 2 returned. {ending}\n", self.logs.getvalue())
                    continue
                self.assertIsNone(self.g.session)
                await asyncio.sleep(.1)
                self.assertEqual(self.link.calls, [])
                self.assertIn(f"GO! recovery cancelled: stopped on the speaker ({ending})\n", self.logs.getvalue())

    async def ended(self, reason, resumes, ending=None):
        # HA shows the returned speaker idle. A stream that ended by itself is replaced.
        self.link.state("idle")
        if resumes:
            await until(lambda: self.link.calls)
            await self.loading(reason)
            await self.started()
            await until(lambda: "committed" in self.received)
            return
        self.assertIsNone(self.g.session)
        await asyncio.sleep(.1)
        self.assertEqual(self.link.calls, [])
        ending = ending or f"Cast idle, {reason or 'unnamed'}"
        self.assertIn(f"GO! recovery cancelled: stopped on the speaker ({ending})\n", self.logs.getvalue())

    async def test_a_stop_is_seen_after_the_cast_channel_is_lost_a_second_time(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # The returned connection finds the lost stream buffering and is lost again
        # before it plays. The channel alone goes, or the whole connection.
        for title, lost, (reason, resumes) in itertools.product(
                TITLES, (False, True), (("CANCELLED", False), ("INTERRUPTED", False), ("ERROR", True), (None, True))):
            with self.subTest(title=title, lost=lost, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                await self.drop()
                self.connect()
                await self.packet("BUFFERING", media=self.old)
                self.watch.channel_disconnected()
                if lost:
                    self.watch.new_connection_status(SimpleNamespace(status="LOST"))
                self.connect()
                await self.packet("IDLE", idleReason=reason, media=self.old)
                await self.ended(reason, resumes)

    async def test_a_connection_rejoined_before_ha_lost_the_speaker_still_sees_a_stop(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # What the rejoined connection saw of the stream before HA lost the
        # speaker, and the reason the stream then goes idle with.
        for title, (seen, reason, resumes) in itertools.product(TITLES, (
                (("PLAYING",), None, False), (("PLAYING", "BUFFERING"), None, False),
                (("PLAYING",), "CANCELLED", False), (("PLAYING",), "ERROR", True),
                # A connection that never saw the stream play reports its failure as idle.
                (("BUFFERING",), None, True), (("BUFFERING",), "ERROR", True),
                (("BUFFERING",), "CANCELLED", False))):
            with self.subTest(title=title, seen=seen, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                # HA is behind: it shows the speaker buffering, so the rejoin is not complete.
                self.link.state("buffering")
                self.watch.channel_disconnected()
                self.connect()
                await self.packet(seen[0], media=self.old)
                for state in seen[1:]:
                    await self.packet(state)
                self.assertTrue(self.g.session.rejoining)
                self.g.update(MINI, {"state": "unavailable", "attributes": {}}, time.time())
                # Known at once: the Stop may be the next report, before the wait first looks.
                self.assertEqual(self.g.session.watched, "active" if seen[0] == "PLAYING" else "")
                self.g.update(NATIVE[MINI], {"state": "unavailable", "attributes": {}}, time.time())
                self.assertEqual(self.received, ["outage"])
                await self.packet("IDLE", idleReason=reason)
                await self.ended(reason, resumes)

    async def test_a_delta_ahead_of_the_full_status_does_not_hide_a_stop(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # The returned connection first gets a delta, which names no media.
        for title, delta, (reason, resumes) in itertools.product(
                TITLES, ("PLAYING", "BUFFERING", "IDLE"), (("CANCELLED", False), ("ERROR", True), (None, True))):
            with self.subTest(title=title, delta=delta, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                await self.drop()
                self.connect()
                await self.packet(delta)
                await self.packet("IDLE", idleReason=reason, media=self.old)
                await self.ended(reason, resumes)

    async def test_a_delta_ahead_of_the_full_status_still_disarms_outside_an_outage(self):
        # It may be a pause that no full status ever confirms.
        for title, delta in itertools.product(TITLES, ("PLAYING", "PAUSED", "IDLE")):
            with self.subTest(title=title, delta=delta):
                self.init()
                await self.wire(title)
                self.watch.channel_disconnected()
                self.connect()
                await self.packet(delta)
                self.assertIsNone(self.g.session)
                # The stream itself is still recognised, like one without a book title.
                await self.packet("PLAYING", media=self.old)
                self.assertEqual(self.g.cast[MINI], ("playing", self.link.url, self.watch.session))
                self.assertIsNone(self.g.session)
                self.assertEqual(self.link.calls, [])

    async def test_a_stop_heard_just_before_the_cast_link_went_is_still_a_stop(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        for title, how in itertools.product(TITLES, ("empty status", "app closed", "app reopened")):
            with self.subTest(title=title, how=how):
                self.init()
                self.clear_logs()
                await self.wire(title)
                # HA loses the speaker while our own connection still plays the stream.
                for entity in (MINI, NATIVE[MINI]):
                    self.g.update(entity, {"state": "unavailable", "attributes": {}}, time.time())
                self.assertEqual(self.received, ["outage"])
                # Somebody stops it. Our connection is gone before the loop hears of it.
                if how == "empty status":
                    self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
                else:
                    self.watch.channel_disconnected()
                    self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, **(
                        {"app_id": None} if how == "app closed" else {"session_id": "new"})}))
                self.watch.new_connection_status(SimpleNamespace(status="LOST"))
                await asyncio.sleep(0)
                self.connect()
                await self.ended(None, False, "Cast away")

    async def test_an_app_that_did_not_survive_the_outage_is_not_a_stop(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        await self.wire()
        await self.drop()
        self.watch.new_connection_status(SimpleNamespace(status="CONNECTED"))
        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "app_id": None}))
        await asyncio.sleep(0)
        self.assertEqual(self.g.cast[MINI], ("away", "", ()))
        self.assertIsNotNone(self.g.session)
        self.link.state("idle")
        await until(lambda: self.link.calls)

    async def test_losing_the_cast_link_is_never_taken_for_a_stop(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # What our connection last saw of the stream, and the reason it is back idle with.
        for title, (last, fields), (reason, resumes) in itertools.product(
                TITLES, (("PLAYING", {}), ("BUFFERING", {"loadingItemId": 2})),
                (("ERROR", True), ("CANCELLED", False))):
            with self.subTest(title=title, last=last, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                await self.packet(last, **fields)
                self.lost()
                # The channel alone goes. Our connection is up again before the loop hears of it.
                self.watch.channel_disconnected()
                self.assertTrue(self.g.linked(MINI))
                await asyncio.sleep(0)
                self.assertEqual(self.g.cast[MINI], ("disconnected", "", ()))
                self.assertEqual(self.received, ["outage"])
                self.connect()
                await self.packet("IDLE", idleReason=reason, media=self.old)
                await self.ended(reason, resumes)

    async def test_losing_the_cast_link_again_before_ha_notices_is_still_an_outage(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # The connection that came back finds the stream buffering, or gets no answer at all.
        for title, seen, (reason, resumes) in itertools.product(
                TITLES, (True, False), (("ERROR", True), ("CANCELLED", False))):
            with self.subTest(title=title, seen=seen, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                self.watch.channel_disconnected()
                self.connect()
                if seen:
                    await self.packet("BUFFERING", media=self.old)
                self.watch.new_connection_status(SimpleNamespace(status="LOST"))
                await asyncio.sleep(0)
                self.lost()
                self.assertEqual(self.received, ["outage"])
                self.connect()
                await self.packet("IDLE", idleReason=reason, media=self.old)
                await self.ended(reason, resumes)

    async def test_cast_naming_a_stop_during_the_reconnect_is_final(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        await self.wire()
        await self.drop()
        self.connect()
        await self.packet("IDLE", idleReason="ERROR", media=self.old)
        self.link.state("idle")
        await until(lambda: self.link.calls)
        await self.packet("IDLE", idleReason="CANCELLED")
        self.assertIsNone(self.g.session)
        await self.loading()
        await self.started()
        await asyncio.sleep(.1)
        self.assertEqual(len(self.link.calls), 1)
        self.assertNotIn("seek", self.received)
        self.assertIn("GO! recovery cancelled: source or speaker changed", self.logs.getvalue())

    async def test_a_stop_or_pause_heard_late_is_final_before_and_during_the_reconnect(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        for sent, (state, reason) in itertools.product((False, True), (("IDLE", "CANCELLED"), ("PAUSED", None))):
            with self.subTest(sent=sent, state=state):
                self.init()
                self.clear_logs()
                await self.wire()
                await self.drop()
                self.connect()
                await self.packet("BUFFERING", media=self.old)
                if sent:
                    await self.packet("IDLE", idleReason="ERROR")
                    self.link.state("idle")
                    await until(lambda: self.link.calls)
                # A busy loop hears of it more than a second later.
                with patch.object(cast_watch, "time", monotonic=lambda: 0):
                    self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": [
                        {"playerState": state, "mediaSessionId": 1, "idleReason": reason}]})
                await asyncio.sleep(0)
                self.assertIsNone(self.g.session)
                self.link.state("idle")
                await asyncio.sleep(.1)
                self.assertEqual(len(self.link.calls), sent)
                self.assertNotIn("seek", self.received)

    async def test_a_reload_after_an_outage_ignores_the_replaced_stream_repeating_its_end(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        # test_fresh_load_after_failure on a connection that never saw the old stream fail:
        # the first status it gets there, and the old row the receiver sends once more.
        # The reload's outer row names how the old stream ended, or nothing at all.
        for title, first, late, (outer, reason) in itertools.product(
                TITLES, ("none", "empty", "idle"), ("full", "delta"),
                (("ERROR", "ERROR"), ("ERROR", "CANCELLED"), (None, "ERROR"), (None, None),
                 (None, "CANCELLED"), ("FINISHED", "ERROR"), ("CANCELLED", "CANCELLED"),
                 ("INTERRUPTED", "INTERRUPTED"), ("CANCELLED", "ERROR"))):
            repeat = outer not in recovery.STOPPED and reason in (outer, "ERROR")
            with self.subTest(title=title, first=first, late=late, outer=outer, reason=reason):
                self.init()
                self.clear_logs()
                await self.wire(title)
                await self.drop()
                self.connect()
                if first == "empty":
                    self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
                elif first == "idle":
                    await self.packet("IDLE", idleReason="ERROR", media=self.old)
                self.link.state("idle")
                await until(lambda: self.link.calls)
                await self.loading(outer)
                again = dict(idleReason=reason, **({"media": self.old} if late == "full" else {}))
                await self.packet("IDLE", **again)
                # Any other end of the replaced stream may be a Stop, and so
                # may any end of one that Cast says was stopped.
                self.assertEqual(self.g.session is None, not repeat)
                if not repeat:
                    await self.started()
                    await asyncio.sleep(.1)
                    self.assertNotIn("seek", self.received)
                    continue
                await self.started()
                await self.packet("IDLE", **again)
                await until(lambda: "committed" in self.received)
                await self.packet("IDLE", **again)
                self.assertEqual(self.g.session.phase, "armed")
                self.assertEqual(len(self.link.calls), 1)
                # The new stream's own error still counts.
                await self.packet("IDLE", 2, idleReason="ERROR")
                self.assertEqual(self.received[-1], "error")
                self.g.offline()

    async def test_an_idle_reason_grants_nothing_outside_an_outage(self):
        for reason in ("FINISHED", "ERROR", "CANCELLED", "INTERRUPTED"):
            with self.subTest(reason=reason):
                self.init()
                self.g.report(MINI, "idle", self.link.url, self.link.sid, reason=reason)
                self.link.state("idle")
                await asyncio.sleep(.04)
                self.assertIsNone(self.g.session)
                self.assertEqual(self.link.calls, [])
                self.assertEqual(self.received, ["cancel"])

    async def test_a_stop_seen_on_our_own_connection_right_after_the_loss(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.enterContext(patch.object(recovery, "OUTAGE_LIMIT", .3))
        ours = lambda state: self.g.report(MINI, state, self.link.url, self.link.sid)
        empty = lambda: self.g.report(MINI, "away", "", ())
        for seen, (name, stop, cancelled) in itertools.product(("playing", "buffering"), (
                ("idle", lambda: ours("idle"), True),
                ("empty status", empty, True),
                # Only the lost stream's own error makes its empty status harmless.
                ("another stream's error", lambda: (self.g.report(MINI, "error", source(token="d"), (1, 3)),
                                                    empty()), True),
                ("error", lambda: (ours("error"), empty()), False),
                # The receiver said so before our connection went, whenever the loop hears it.
                ("empty status heard late", lambda: (self.g.devices.pop(MINI), empty()), True),
                # mDNS retired the speaker: our connection is gone, nobody stopped.
                ("retired", lambda: (self.g.devices.pop(MINI),
                                     self.g.report(MINI, "disconnected", "", ())), False))):
            with self.subTest(seen=seen, stop=name):
                self.init()
                self.clear_logs()
                self.g.devices[MINI] = Mock(connection="c", closed=False)
                # HA loses the speaker while our own Cast connection still plays or rebuffers.
                ours(seen)
                for entity in (MINI, NATIVE[MINI]):
                    self.g.update(entity, {"state": "unavailable", "attributes": {}}, time.time())
                self.assertEqual(self.received, ["outage"])
                stop()
                if cancelled:
                    self.assertIsNone(self.g.session)
                    self.back()
                    await asyncio.sleep(.1)
                    self.assertEqual(self.link.calls, [])
                    self.assertIn("GO! recovery cancelled: stopped on the speaker", self.logs.getvalue())
                else:
                    self.assertIsNotNone(self.g.session)
                    self.back()
                    await until(lambda: "committed" in self.received)

    async def test_a_stop_during_the_reconnect_after_a_watched_error_is_final(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        for answer in (True, False):
            with self.subTest(answer=answer):
                self.init()
                self.clear_logs()
                async def play(player):
                    self.link.calls.append((player, time.monotonic()))
                    self.g.command("play_media", {player}, True, time.time())
                    # A Stop on the speaker, then its empty status.
                    self.g.report(MINI, "idle", self.link.url, (9, *self.link.sid[1:]))
                    self.g.report(MINI, "away", "", ())
                    return answer
                self.link.play = play
                self.lose()
                self.back("playing", cast="playing", ours=True)
                self.back(cast="error", ours=True)
                await until(lambda: self.g.session is None)
                await asyncio.sleep(.1)
                self.assertEqual(len(self.link.calls), 1)
                self.assertNotIn("seek", self.received)
                self.assertIn("GO! recovery cancelled: source or speaker changed", self.logs.getvalue())

    async def test_a_change_after_the_speaker_returned_cancels_before_play(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        changes = dict(
            gone=lambda: self.g.update(MINI, {"state": "unavailable", "attributes": {}}, time.time()),
            volume=lambda: self.back(volume_level=.8),
            metadata=lambda: self.back(media_title=None),
            playing=lambda: self.back(cast="playing", ours=True),
            unlinked=lambda: self.back(linked=False))
        for name, change in changes.items():
            with self.subTest(change=name):
                self.init()
                self.clear_logs()
                checking = asyncio.Event()
                async def identity(*_):
                    checking.set()
                    await asyncio.sleep(.05)
                    return True
                self.link.identity = identity
                self.lose()
                self.back()
                await checking.wait()
                change()
                self.assertIsNone(self.g.session)
                await asyncio.sleep(.1)
                self.assertEqual(self.link.calls, [])
                self.assertIn("GO! recovery cancelled: speaker changed after it returned", self.logs.getvalue())

    async def test_a_failed_or_stopped_replacement_after_an_outage_is_final(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        for end, url in (("error", "new"), ("idle", "new"), ("away", ""), ("idle", "other"), ("error", "other")):
            with self.subTest(end=end, url=url):
                self.init()
                self.clear_logs()
                self.link.ready = False
                self.lose()
                self.back()
                await until(lambda: self.link.calls)
                await asyncio.sleep(.02)
                fresh = source(token="c")
                if url != "other":
                    self.g.report(MINI, "buffering", fresh, (9, 2))
                    self.assertIsNotNone(self.g.session)
                self.g.report(MINI, end, dict(new=fresh, other=source(token="d")).get(url, ""),
                              (9, 2) if url else ())
                self.assertIsNone(self.g.session)
                self.assertEqual(len(self.link.calls), 1)
                self.assertNotIn("seek", self.received)

    async def test_every_intervention_during_an_outage_wins(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        soon = datetime.fromtimestamp(time.time() + 60, timezone.utc).isoformat()
        vetoes = dict(
            command=lambda: self.g.command("media_stop", {MINI}, False, time.time()),
            volume=lambda: self.g.command("volume_set", {MINI}, False, time.time()),
            tap=lambda: self.g.message("cancel", KEY),
            timer=lambda: self.g.update(TEST_TIMER, {"state": "active", "attributes": {"finishes_at": soon}},
                                        time.time()),
            finished=lambda: self.g.timer_finished(TEST_TIMER),
            offline=None)
        for name in vetoes:
            with self.subTest(veto=name):
                self.init()
                self.lose()
                await asyncio.sleep(.02)
                dict(vetoes, offline=self.g.offline)[name]()
                self.assertIsNone(self.g.session)
                if name != "offline":
                    self.back()
                await asyncio.sleep(.1)
                self.assertEqual(self.link.calls, [])
                self.assertNotIn("check", self.received)

    async def test_outage_obeys_the_sleep_deadline(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.deadline = time.time() + .1
        self.lose()
        await until(lambda: self.g.session is None)
        self.back()
        await asyncio.sleep(.1)
        self.assertEqual(self.link.calls, [])
        self.assertIn("sleep deadline", self.logs.getvalue())

    async def test_unavailable_after_a_stop_or_timer_change_is_not_an_outage(self):
        self.enterContext(patch.object(recovery, "MAX_SKEW", .03))
        for name in ("idle", "timer"):
            with self.subTest(before=name):
                self.init()
                self.clear_logs()
                if name == "idle":
                    self.link.state("idle")
                    await asyncio.sleep(.06)
                else:
                    self.g.session.timer_changed = time.monotonic()
                self.lose(idle=False)
                self.assertIsNone(self.g.session)
                self.assertEqual(self.received, ["cancel"])
                self.assertIn("GO! recovery disarmed: speaker unavailable", self.logs.getvalue())

    async def test_no_second_try_on_a_lost_stream_and_no_outage_during_recovery(self):
        self.enterContext(patch.object(recovery, "QUIET", .03))
        self.link.answers = [None]
        self.lose()
        self.back()
        await until(lambda: self.g.session is None)
        self.assertEqual(len(self.link.calls), 1)
        self.assertNotIn("seek", self.received)
        # The stream that was lost can never arm recovery again.
        self.g.message("arm", KEY, MINI)
        self.link.state("playing")
        self.g.report(MINI, "playing", self.link.url, self.link.sid)
        self.assertFalse(self.g.session.original)
        self.init()
        self.link.error()
        self.lose(idle=False)
        self.assertIsNone(self.g.session)
        self.assertNotIn("outage", self.received)

    async def test_expired_deadline_and_late_message(self):
        self.deadline = time.time()-.1
        s = self.g.session
        self.link.error()
        self.assertIsNone(self.g.session)
        self.assertTrue(s.signals.empty())
        self.assertIn("sleep deadline", self.logs.getvalue())
        self.g.message("held", KEY, 0)
        self.assertFalse(self.link.calls)


if __name__ == "__main__":
    unittest.main()
