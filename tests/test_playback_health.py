"""Model an advancing GO! clock and a live, independent sender meter."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from playback_health import Playout, Progress, fresh, report
import sender


class Display(unittest.TestCase):
    def setUp(self):
        self.view = Playout()
        self.view.started = 0

    def sample(self, tick, *, delay=0, pos=None, signal=None, kind="delay", **changes):
        data = dict(updated_at=100+tick, last_signal_at=100+(tick if signal is None else signal),
                    packets=int(172*(tick+1)), dropped=0)
        if "feed" not in changes and "offset" not in changes:
            data.update(feed="a"*24, offset=0)
        state = dict(playing=True, duration=3600, position=300+tick if pos is None else pos)
        self.view.sample(state, {**data, **changes}, 100+tick, tick)
        self.view.output = tick, kind, delay
        return self.view.display(tick)

    def test_start_position_survives_waiting_for_the_first_feed(self):
        for tick in range(1, 4):
            self.assertEqual(self.sample(tick, feed=None, offset=0), ("waiting", None))
        self.assertEqual(self.view.first, 301)
        self.assertFalse(self.view.confirmed)
        self.assertEqual(self.sample(4), ("waiting", None))
        self.assertEqual(self.view.first, 301)

    def test_twenty_three_seconds_of_silence_on_a_book_switch(self):
        for tick in range(1, 25):
            self.assertEqual(self.sample(tick, delay=23.1), ("waiting", None))
        self.assertEqual(self.sample(25, delay=23.1), ("ready", 301))
        self.assertEqual(self.sample(26, delay=23.1), ("ready", 302))
        self.assertEqual(self.sample(27, kind="waiting"), ("waiting", None))
        self.assertEqual(self.sample(28, delay=24.1), ("ready", 303))

    def test_delayed_first_sound_waits_for_its_place_in_the_queue(self):
        for tick in range(1, 15):
            self.assertEqual(self.sample(tick, delay=8, signal=-1 if tick < 7 else tick),
                             ("waiting", None))
        self.assertEqual(self.sample(15, delay=8), ("ready", 307))

    def test_old_signal_frozen_clock_bad_meter_and_missing_receiver(self):
        for fault in (dict(signal=-1), dict(pos=35), dict(packets=100), dict(dropped=-1),
                      dict(last_signal_at=None), dict(updated_at=99), dict(kind="waiting")):
            self.setUp()
            for tick in range(1, 26):
                self.assertEqual(self.sample(tick, **fault), ("waiting", None))
        self.assertEqual(self.sample(26, kind="unmeasured"), ("unknown", None))
        self.assertEqual(self.sample(27, delay=230), ("unknown", None))
        self.assertEqual(self.view.display(60), ("unknown", None))

    def test_long_silence_and_short_speech_break(self):
        self.sample(1)
        self.assertEqual(self.sample(2), ("ready", 302))
        self.assertEqual(self.sample(3, signal=2), ("ready", 303))
        for tick in range(4, 11):
            self.sample(tick, signal=2)
        self.assertEqual(self.view.display(10), ("waiting", None))
        self.assertEqual(self.sample(11), ("ready", 311))
        self.assertEqual(self.view.display(15), ("waiting", None))

    def test_pause_resume_needs_new_evidence_even_with_queued_words(self):
        for tick in range(1, 6):
            self.sample(tick)
        with patch("playback_health.time.monotonic", return_value=6):
            self.view.resume()
        for tick in (7, 8, 9):
            self.assertEqual(self.sample(tick, signal=5, delay=6), ("waiting", None))
        self.assertEqual(self.sample(10, delay=6), ("ready", 304))

    def test_long_pauses_compress_the_history_but_not_meter_age(self):
        # Eight seconds of previously queued speech. The Cast clock stops
        # while wall time advances. Only a few ms of heartbeat are added.
        skipped = 0
        tick = 0
        for pause in (0, 10, 65, 231):
            if pause:
                tick += pause
                skipped += pause
                with patch("playback_health.time.monotonic", return_value=tick):
                    self.view.resume()
                self.assertNotEqual(self.view.display(tick)[0], "ready")
            for step in range(1, 16):
                tick += 1
                result = self.sample(tick, pos=300+tick-skipped, delay=7.8+skipped,
                                     feed="a"*24, offset=-skipped + .01)
                if step == 1 or tick <= 8:
                    self.assertEqual(result, ("waiting", None))
                else:
                    self.assertEqual(result, ("ready", 300+tick-skipped-8))
        # Even with a fresh receiver observation, a stale meter is no proof.
        self.assertNotEqual(self.sample(tick+1, updated_at=100+tick-5,
                                        delay=7.8+skipped, pos=300+tick-skipped+1,
                                        feed="a"*24, offset=-skipped)[0], "ready")

    def test_fast_receiver_and_immediate_resume(self):
        for tick in (1, 2):
            self.sample(tick, delay=.4, feed="a"*24, offset=0)
        self.assertEqual(self.view.display(2.5), ("ready", 302))
        with patch("playback_health.time.monotonic", return_value=2.7):
            self.view.resume()
        # A 200ms pause. A stale sender snapshot alone must never suffice.
        self.assertEqual(self.sample(2.8, delay=.6, pos=302.6, signal=2.5,
                                     feed="a"*24, offset=-.2), ("waiting", None))
        self.assertEqual(self.sample(3.2, delay=.6, pos=303, feed="a"*24, offset=-.2),
                         ("waiting", None))
        self.assertEqual(self.view.display(3.65), ("ready", 303))

    def test_wire_padding_and_receiver_jump(self):
        # A sample at t=1 is behind 370ms of padding and 3s of buffering.
        for tick in range(1, 5):
            self.assertEqual(self.sample(tick, delay=3, feed="1"*24, offset=.37),
                             ("waiting", None))
        self.assertEqual(self.sample(5, delay=3, feed="1"*24, offset=.37), ("ready", 301))
        self.assertEqual(self.sample(6, delay=0, feed="1"*24, offset=.37), ("ready", 305))
        self.assertEqual(self.sample(7, delay=40, feed="1"*24, offset=.37), ("unknown", None))

    def test_slight_negative_lag_is_live_and_muted_output_never_ready(self):
        self.view.started = 90
        self.sample(91, delay=89.75, feed="a"*24, offset=-90)
        self.assertEqual(self.sample(92, delay=89.75, feed="a"*24, offset=-90), ("ready", 392))
        self.assertEqual(self.sample(93, kind="waiting", feed="a"*24, offset=-90), ("waiting", None))
        self.assertEqual(self.sample(94, delay=89.74, feed="a"*24, offset=-90), ("unknown", None))

    def test_burst_sampling_preserves_full_queue(self):
        for step in range(1, 31):
            self.sample(step/10, delay=40, feed="1"*24, offset=0)
        for tick in range(4, 42):
            result = self.sample(tick, delay=40, feed="1"*24, offset=0)
        self.assertEqual(result, ("ready", 301))

    def test_small_meter_skew_retains_history_but_sender_restart_disables_estimate(self):
        feed = "a"*24
        for tick in range(1, 6):
            self.sample(tick, delay=2, feed=feed, offset=0)
        self.view.resume()
        self.view.started = 5
        self.sample(21, pos=305, feed=feed, offset=-16.1, delay=18)
        self.assertEqual(self.sample(22, pos=306, feed=feed, offset=-16.1, delay=18),
                         ("ready", 304))
        for tick in range(23, 44):
            self.assertNotEqual(self.sample(tick, delay=18, feed=None, offset=0)[0], "ready")
        self.assertEqual(self.view.offset, 0)
        self.assertIsNone(self.view.feed)
        self.view.output = 43, "delay", 1
        self.assertEqual(self.view.display(43), ("waiting", None))

    def test_new_sender_epoch_and_discontinuous_positions_retire_old_words(self):
        for tick in range(1, 9):
            self.sample(tick, delay=3, feed="a"*24, offset=0)
        self.assertEqual(self.view.display(8), ("ready", 305))
        for tick in range(9, 12):
            self.assertEqual(self.sample(tick, delay=3, feed="b"*24, offset=0), ("waiting", None))
        self.assertEqual(self.sample(12, delay=3, feed="b"*24, offset=0), ("ready", 309))
        for start, pos in ((13, 900), (17, 12)):
            for step in range(3):
                self.assertEqual(self.sample(start+step, delay=3, pos=pos+step,
                                             feed="b"*24, offset=0), ("waiting", None))
            self.assertEqual(self.sample(start+3, delay=3, pos=pos+3, feed="b"*24, offset=0),
                             ("ready", pos))

    def test_new_sender_does_not_inherit_recent_audio_from_previous_feed(self):
        for tick in range(1, 5):
            self.sample(tick, feed="1"*24, offset=0)
        for tick in range(5, 10):
            self.assertEqual(self.sample(tick, delay=3, signal=tick if tick > 6 else 4,
                                         feed="2"*24, offset=0), ("waiting", None))
        self.assertEqual(self.sample(10, delay=3, feed="2"*24, offset=0), ("ready", 307))

    def test_counters_without_a_feed_and_offset_cannot_establish_playout(self):
        for tick in range(1, 6):
            data = dict(updated_at=100+tick, last_signal_at=100+tick, packets=tick, dropped=0)
            self.view.sample(dict(playing=True, duration=100, position=tick), data, 100+tick, tick)
        self.assertFalse(self.view.samples)
        self.assertFalse(self.view.confirmed)

    def test_invalid_wire_observations_cannot_reuse_old_ready_state(self):
        bad = ({"feed": "a"*24}, {"offset": 0},
               *({"feed": value, "offset": 0} for value in (None, 42, "a"*23, "A"*24, "g"*24, [])),
               *({"feed": "a"*24, "offset": value} for value in
                 (None, False, "0", [], float("nan"), float("inf"), -float("inf"), 10**400)))
        for fields in bad:
            with self.subTest(fields=fields):
                self.setUp()
                for tick in range(1, 5):
                    self.sample(tick, delay=2, feed="a"*24, offset=0)
                self.assertEqual(self.view.display(4), ("ready", 302))
                for tick in range(5, 10):
                    self.assertNotEqual(self.sample(tick, delay=2, **fields)[0], "ready")
        for delay in (None, False, "1", -1, 0, float("nan"), float("inf"), 10**400):
            self.setUp()
            for tick in range(1, 6):
                self.assertNotEqual(self.sample(tick, delay=delay, feed="a"*24, offset=-.5)[0],
                                    "ready")

    def test_history_is_bounded_and_no_fixed_wait_for_fast_receiver(self):
        self.assertEqual(self.sample(1), ("waiting", None))
        self.assertEqual(self.sample(2), ("ready", 302))
        for tick in range(3, 900):
            self.sample(tick)
        self.assertLess(len(self.view.samples), 50)
        self.assertEqual(self.view.display(899), ("ready", 1199))


class Source(unittest.TestCase):
    def setUp(self):
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.progress = Progress()

    def sample(self, tick, *, pos=None, playing=True, duration=7200, **changes):
        state = dict(loaded=True, playing=playing, duration=duration,
                     position=501+min(tick, 1) if pos is None else pos)
        data = dict(updated_at=100+tick, last_signal_at=100+min(tick, 1),
                    packets=172*(tick+1), dropped=0)
        data.update(changes)
        return self.progress.observe(state, data, 100+tick, tick)

    def test_exact_threshold(self):
        for i in range(9):
            self.assertFalse(self.sample(i))
        self.assertTrue(self.sample(9))
        self.assertNotIn("502", self.logs.getvalue())

    def test_a_new_meter_is_silent_and_a_missing_one_unavailable(self):
        state = dict(loaded=True, playing=True, position=500, duration=7200)
        new = dict(updated_at=100, last_signal_at=None, packets=20, dropped=0)
        for data, line in ((new, "silent so far"), ({}, "audio meter unavailable"),
                           (dict(new, updated_at=90), "audio meter unavailable"),
                           (dict(new, last_signal_at=101), "audio meter unavailable")):
            progress = Progress()
            for _ in range(2):
                self.assertFalse(progress.observe(state, data, 100, 0))
            self.assertEqual(self.logs.getvalue(), f"GO! source {line}.\n")
            self.logs.truncate(self.logs.seek(0))

    def test_real_sender_meter_with_synthetic_pcm(self):
        # Exercise the actual sender's clock and atomic meter format. The
        # sink is a mock, and the samples are synthetic impulses and zeroes.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "signal.json"
            ticks = iter(range(100, 110))
            udp = Mock()
            def blocks():
                for tick in ticks:
                    clock.monotonic.return_value = clock.time.return_value = tick
                    yield (b"\x00\x01" if tick < 102 else b"\x00\x00") * 512
                    state = dict(loaded=True, playing=True, position=min(tick, 101), duration=3600)
                    self.assertEqual(self.progress.observe(state, report(path), tick, tick), tick == 109)
            with patch("sender.time") as clock:
                sender.relay(blocks(), udp, ("127.0.0.1", 6980), path, Mock(recv=Mock(side_effect=BlockingIOError)))
            self.assertEqual(udp.sendto.call_count, 10)

    def test_moving_book_and_quiet_passages_for_two_hours(self):
        for i in range(7200):
            # Include a long quiet passage roughly every quarter-hour.
            signal = 100+i-max(0, i % 900 - 845)
            self.assertFalse(self.sample(i, pos=1+i, duration=9000, last_signal_at=signal))

    def test_frozen_clock_with_audio_and_no_proven_playback(self):
        for i in range(90):
            self.assertFalse(self.sample(i, last_signal_at=100+i))
        self.progress.reset()
        for i in range(90):
            self.assertFalse(self.sample(i, pos=500))

    def test_pause_chapter_jump_invalid_timing_and_counter_reset_break_evidence(self):
        for gap in (dict(playing=False), dict(duration=0), dict(duration=7300), dict(pos=7199),
                    dict(pos=0), dict(pos=499), dict(pos=700), dict(updated_at=99),
                    dict(packets=0), dict(packets=15), dict(dropped=1), dict(last_signal_at=None),
                    dict(last_signal_at=107), dict(last_signal_at=100)):
            self.progress.reset()
            for i in range(15):
                self.assertFalse(self.sample(i, **(gap if i == 6 else {})), gap)
        self.progress.reset()
        for i in (0, 1, 2, 9, 10, 11, 12, 13, 14, 15, 16):
            self.assertFalse(self.sample(i))
        self.assertTrue(self.sample(17))

    def test_packet_drop_and_meter_gap_require_eight_fresh_seconds(self):
        for fault in ("drop", "stale"):
            self.progress.reset()
            for i in range(16):
                data = {"dropped":int(i >= 6)} if fault == "drop" else (
                    {"updated_at":99} if i == 6 else {})
                self.assertEqual(self.sample(i, **data), i >= (14 if fault == "drop" else 15))

    def test_small_duration_corrections_keep_the_same_book(self):
        for i in range(10):
            self.assertEqual(self.sample(i, duration=7200 + .001*i), i == 9)

    def test_old_nonfinite_or_malformed_counters_are_never_evidence(self):
        data = dict(updated_at=99, last_signal_at=91, packets=1554, dropped=0)
        for field in data:
            for item in (None, float('inf'), float('nan'), False, -1, "100", []):
                self.assertFalse(fresh({**data, field:item}, 100))
        self.assertFalse(fresh(data, 102))
        self.assertFalse(fresh(data, 95))
