"""Replay raw Cast packets, including deltas. No LAN, Cast or HA access."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
try:
    import cast_watch as cast
except ModuleNotFoundError as error:
    if error.name != "pychromecast":
        raise
    raise unittest.SkipTest("Requires PyChromecast 14.1.1") from None


AUDIO, MINI = cast.TARGETS
RECEIVER = dict(app_id=cast.MA_APP, session_id="app", transport_id="transport")
MSG = SimpleNamespace(source_id="transport")


def source(player=MINI, fmt="mp3", token="a"):
    owner, consumer = cast.TARGETS[player]
    return f"http://192.0.2.10:8097/source/{token * 32}/{owner}/{consumer}.{fmt}"


def item(url=source(), title="Biblo GO!"):
    return {"contentId": url, "metadata": {"title": title}}


def named(url=source()):
    # The stream once the shelf has published the book's title on it.
    media = item(url, "En bog - Biblo GO!")
    media["metadata"]["albumName"] = "Biblo GO!"
    return media


def status(state, mid=1, **fields):
    return {"type": "MEDIA_STATUS", "status": [{"playerState": state, "mediaSessionId": mid, **fields}]}


def record(events):
    # Every report as the Guard takes it, defaults included.
    def report(player, state, url, session, delay=None, start=None, request=None, reason=None):
        events.append((player, state, url, session, delay, start, request, reason))
    return report


class PresentationClock(unittest.TestCase):
    def setUp(self):
        self.clock = cast.ReceiverClock()

    def measure(self, tick, pos, *, state="PLAYING", session=1, rate=1):
        row = dict(playerState=state, currentTime=pos, playbackRate=rate)
        return self.clock.measure(session, row, tick)

    def test_fast_output_buffer_then_pauses_on_a_continuously_fed_stream(self):
        self.assertEqual(self.measure(0, 0), 0)
        self.assertIsNone(self.measure(.49, .49, state="BUFFERING"))
        self.assertAlmostEqual(self.measure(8.05, .49), 7.56)
        self.assertIsNone(self.measure(12.12, 4.56, state="PAUSED"))
        self.assertAlmostEqual(self.measure(13.19, 4.56), 8.63)
        self.assertAlmostEqual(self.measure(308.30, 285.19), 23.11)
        # A receiver jumping forward to the live edge removes the backlog.
        self.assertAlmostEqual(self.measure(310, 309.7), .30)
        self.assertEqual(self.measure(311, 0, session=2), 0)

    def test_incomplete_packets_and_late_join_do_not_invent_zero(self):
        self.assertIsNone(self.clock.measure(1, dict(playerState="BUFFERING"), 100))
        self.assertEqual(self.measure(109, 0), 9)
        self.assertIsNone(self.measure(111, 2, rate=0))
        self.assertIsNone(self.measure(112, 90, session=2))
        self.assertIsNone(self.measure(113, 91, session=2))
        for i, bad in enumerate((True, -1, "1", float("inf"), float("nan")), 3):
            self.assertIsNone(self.measure(115, bad, session=i))

    def test_book_section_uses_transmitted_audio_despite_withheld_pause_silence(self):
        self.measure(100, 0)
        self.measure(110, 7, state="PAUSED")
        # A long wall-clock pause added only one second of audio to the wire.
        self.measure(405, 8)
        sample = [5, 5510, 111, "a"*24]
        self.assertEqual(self.clock.section(1, 8, sample),
                         dict(sectionStartTimeInMedia=6, sectionDuration=5510))
        self.assertEqual(self.clock.section(1, 8, [5, 5510, 405, "a"*24]), {})
        self.assertEqual(self.clock.section(2, 8, sample), {})
        self.measure(406, 9, state="BUFFERING")
        self.assertEqual(self.clock.section(1, 9, sample), {})

    def test_regression_and_impossible_forward_jump(self):
        self.assertEqual(self.measure(5, 0), 0)
        self.assertEqual(self.measure(16, 10), 1)
        self.assertIsNone(self.measure(17, 1))
        self.assertEqual(self.measure(18, 0, session=2), 0)
        self.assertIsNone(self.measure(19, 12, session=2))


class Packets(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.watch = cast.Observer(MINI, record(self.events))
        self.start()
        await asyncio.sleep(0)
        self.events.clear()

    def start(self):
        with patch("builtins.print"):
            self.watch.new_connection_status(SimpleNamespace(status="CONNECTED"))
        self.watch.new_cast_status(SimpleNamespace(**RECEIVER))

    def event(self, state, mid=1, **fields):
        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": [
            {"playerState": state, "mediaSessionId": mid, **fields}
        ]})

    def error(self, mid=1, **kw):
        self.event("IDLE", mid, idleReason="ERROR", **kw)

    def test_exact_owner_consumer_and_uri(self):
        for player in cast.TARGETS:
            for fmt in ("mp3", "aac", "wav", "flac", "flac/index.m3u8"):
                self.assertTrue(cast.valid_url(player, source(player, fmt)))
        owner, uuid = cast.TARGETS[MINI]
        for bad in (source(AUDIO), source().replace(owner, cast.TARGETS[AUDIO][0]),
                    source().replace(uuid, cast.TARGETS[AUDIO][1]), source() + "?x=y",
                    source().replace("/source/", "/flow/"), source().replace("8097", "8098"),
                    source().replace("192.0.2.10", "192.0.2.10@other"),
                    source(token="g"), source(fmt="aac\n"), None):
            self.assertFalse(cast.valid_url(MINI, bad))

    async def test_real_delta_match_once(self):
        self.event("PLAYING", media=item())
        self.event("BUFFERING")
        self.error()
        self.error()
        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
        await asyncio.sleep(0)
        self.assertEqual([x[1] for x in self.events], ["playing", "buffering", "error", "away"])
        session = self.events[0][3]
        self.assertEqual(self.events[2][:4], (MINI, "error", source(), session))
        self.assertEqual(self.events[-1][:4], (MINI, "away", "", ()))

    async def test_title_only_on_established_source_and_with_album_marker(self):
        named = item(title="En bog - Biblo GO!")
        named["metadata"]["albumName"] = "Biblo GO!"
        self.event("PLAYING", media=named)
        self.assertFalse(self.watch.armed)
        self.event("PLAYING", 2, media=item())
        self.event("PLAYING", 2, media=named)
        self.assertTrue(self.watch.armed)
        self.event("PLAYING", 2, media=item(title="En bog - Biblo GO!"))
        self.error(2)  # The missing marker retired this session, so ignore the late error.
        await asyncio.sleep(0)
        self.assertEqual([x[1] for x in self.events], ["away", "playing", "playing", "away"])

    async def test_titled_rejoin_requires_a_full_match_on_a_new_connection(self):
        named = item(title="En bog - Biblo GO!")
        named["metadata"]["albumName"] = "Biblo GO!"
        for mid, media, accepted in [(1, named, True), (2, named, False), (1, {}, False),
                                     (1, {**named, "contentId":source(token="b")}, False)]:
            self.start()
            self.event("PLAYING", media=item())
            self.event("PLAYING", media=named)
            before = self.watch.session
            self.watch.channel_disconnected()
            self.watch.new_connection_status(SimpleNamespace(status="LOST"))
            self.start()
            self.event("PLAYING", mid, media=media)
            self.assertEqual(self.watch.armed, accepted)
            self.assertNotEqual(self.watch.session, before)
            self.events.clear()
            self.error(mid)
            await asyncio.sleep(0)
            self.assertEqual(any(e[1] == "error" for e in self.events), accepted)

    async def test_reconnect_can_buffer_before_the_first_playing_report(self):
        self.event("PLAYING", media=item())
        self.start()
        named = item(title="En bog - Biblo GO!")
        named["metadata"]["albumName"] = "Biblo GO!"
        self.event("BUFFERING", media=named)
        self.assertFalse(self.watch.armed)
        self.event("PLAYING")
        self.assertTrue(self.watch.armed)

    async def test_app_exit_after_channel_close_clears_the_rejoin(self):
        self.event("PLAYING", media=item())
        self.watch.channel_disconnected()
        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "app_id":"other"}))
        await asyncio.sleep(0)
        self.assertEqual(self.events[-1][:4], (MINI, "away", "", ()))
        self.assertIsNone(self.watch.rejoin)

    async def test_a_reopened_channel_on_the_same_socket_gets_a_fresh_binding(self):
        self.event("PLAYING", media=item())
        before = self.watch.session
        self.watch.channel_disconnected()
        self.watch.new_cast_status(SimpleNamespace(**RECEIVER))
        named = item(title="En bog - Biblo GO!")
        named["metadata"]["albumName"] = "Biblo GO!"
        self.event("PLAYING", media=named)
        await asyncio.sleep(0)
        self.assertEqual(self.events[-1][1], "playing")
        self.assertNotEqual(self.watch.session, before)

    async def test_a_stream_rejoined_before_it_plays_stays_bindable_after_the_next_loss(self):
        # The channel alone, or the whole connection, is lost a second time.
        for lost, mid, state, bound in ((False, 1, "BUFFERING", True), (True, 1, "BUFFERING", True),
                                        (True, 1, "IDLE", True), (True, 2, "BUFFERING", False)):
            self.start()
            self.event("PLAYING", media=item())
            self.event("PLAYING", media=named())
            self.watch.channel_disconnected()
            self.start()
            self.event(state, media=named())
            self.assertFalse(self.watch.armed)
            await asyncio.sleep(0)
            self.events.clear()
            self.watch.channel_disconnected()
            if lost:
                self.watch.new_connection_status(SimpleNamespace(status="LOST"))
            self.start()
            # A Stop on the third connection.
            self.event("IDLE", mid, idleReason="CANCELLED", media=named())
            await asyncio.sleep(0)
            self.assertEqual([(e[1], e[7]) for e in self.events],
                             [*[("disconnected", None)]*(2+lost),
                              ("idle", "CANCELLED") if bound else ("away", None)])
        # Another stream bound in between replaces it.
        self.start()
        self.event("PLAYING", media=item())
        self.event("PLAYING", media=named())
        self.watch.channel_disconnected()
        self.start()
        self.event("BUFFERING", media=named())
        self.event("BUFFERING", 2, media=item())
        self.watch.channel_disconnected()
        self.start()
        await asyncio.sleep(0)
        self.events.clear()
        for mid in (2, 1):
            self.event("IDLE", mid, idleReason="CANCELLED", media=named())
        await asyncio.sleep(0)
        self.assertEqual([(e[1], e[7]) for e in self.events], [("idle", "CANCELLED"), ("away", None)])

    async def test_a_delta_before_the_full_status_leaves_the_rejoin_to_the_full_one(self):
        for state, fields in (("PLAYING", {}), ("BUFFERING", {"media": {}}), ("PAUSED", {"media": None}),
                              ("IDLE", {"idleReason": "CANCELLED"})):
            self.start()
            self.event("PLAYING", media=item())
            self.event("PLAYING", media=named())
            self.watch.channel_disconnected()
            self.start()
            await asyncio.sleep(0)
            self.events.clear()
            for _ in range(2):
                self.event(state, **fields)
                # Never bound by the identity. It may be somebody's pause, so it is still reported.
                self.assertFalse(self.watch.session)
            self.event("IDLE", idleReason="CANCELLED", media=named())
            await asyncio.sleep(0)
            self.assertEqual([(e[1], e[7]) for e in self.events], [("away", None)]*2 + [("idle", "CANCELLED")])
        # An empty status still says the stream is gone.
        self.start()
        self.event("PLAYING", media=item())
        self.event("PLAYING", media=named())
        self.watch.channel_disconnected()
        self.start()
        await asyncio.sleep(0)
        self.events.clear()
        self.event("PLAYING")
        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
        self.event("PLAYING", media=named())
        await asyncio.sleep(0)
        self.assertEqual([e[1] for e in self.events], ["away", "away", "away"])

    async def test_a_report_tells_a_lost_link_from_what_the_receiver_said(self):
        self.event("PLAYING", media=item())
        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
        self.watch.new_connection_status(SimpleNamespace(status="LOST"))
        self.start()
        self.event("PLAYING", media=item())
        self.watch.channel_disconnected()
        # The receiver itself says its app is gone.
        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "app_id": "other"}))
        self.start()
        self.event("PLAYING", media=item())
        with patch.object(cast, "time", monotonic=lambda: 0):
            self.watch.channel_disconnected()  # A busy loop hears of it late.
        await asyncio.sleep(0)
        # Each start() is a new connection, then the receiver's status on it.
        self.assertEqual([e[1] for e in self.events], [
            "playing", "away", "away", "away", "away", "playing", "disconnected", "away", "away", "away",
            "playing", "disconnected"])

    async def test_a_late_report_vouches_for_no_stream_but_still_names_a_stop(self):
        for state, reason, told in (("PLAYING", None, None), ("BUFFERING", None, None), ("PAUSED", None, "PAUSED"),
                                    ("IDLE", "CANCELLED", "CANCELLED"), ("IDLE", "INTERRUPTED", "INTERRUPTED")):
            self.start()
            self.event("PLAYING", media=item())
            await asyncio.sleep(0)
            self.events.clear()
            with patch.object(cast, "time", monotonic=lambda: 0):
                self.event(state, idleReason=reason)
            await asyncio.sleep(0)
            self.assertEqual([(*e[:4], e[7]) for e in self.events], [(MINI, "away", "", (), told)])

    async def test_every_lost_stream_is_disconnected_until_the_receiver_answers(self):
        new = item(source(token="b"))
        loading = dict(idleReason="FINISHED", extendedStatus={
            "playerState": "LOADING", "mediaSessionId": 2, "media": new})
        for last in (("PLAYING", {}), ("PAUSED", {}), ("BUFFERING", {"loadingItemId": 2}),
                     ("IDLE", {"idleReason": "ERROR"}), ("IDLE", {"idleReason": "FINISHED"}), ("IDLE", loading)):
            for answer in ("no app", "another app", "no media"):
                with self.subTest(last=last, answer=answer):
                    self.start()
                    self.event("PLAYING", media=item())
                    self.event(last[0], **last[1])
                    await asyncio.sleep(0)
                    self.events.clear()
                    self.watch.channel_disconnected()
                    self.watch.new_connection_status(SimpleNamespace(status="LOST"))
                    with patch("builtins.print"):
                        self.watch.new_connection_status(SimpleNamespace(status="CONNECTED"))
                    await asyncio.sleep(0)
                    self.assertEqual([e[1] for e in self.events], ["disconnected"]*3)
                    # An idle speaker must read as away again, or no staged start would use it.
                    if answer == "no media":
                        self.watch.new_cast_status(SimpleNamespace(**RECEIVER))
                        self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": []})
                    else:
                        app = None if answer == "no app" else "other"
                        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "app_id": app}))
                    await asyncio.sleep(0)
                    self.assertEqual(self.events[-1][1], "away")
                    # What was away stays away through later losses of the link.
                    self.events.clear()
                    self.watch.channel_disconnected()
                    self.start()
                    await asyncio.sleep(0)
                    self.assertEqual({e[1] for e in self.events}, {"away"})

    async def test_clock_only_attaches_to_verified_playing_media(self):
        self.event("BUFFERING", media=item(), currentTime=0)
        self.event("PLAYING", currentTime=0, playbackRate=1)
        self.event("PAUSED", currentTime=1)
        await asyncio.sleep(0)
        self.assertEqual([x[4] is not None for x in self.events], [False, True, False])
        self.assertGreaterEqual(self.events[1][4], 0)

    async def test_reserve_timestamp_only_on_first_near_zero_real_wav(self):
        self.event("IDLE", extendedStatus={"playerState": "LOADING",
                   "mediaSessionId": 2, "media": item(source(fmt="wav"))})
        self.event("BUFFERING", 2, currentTime=0)
        self.event("PLAYING", 2, currentTime=0)
        self.event("PAUSED", 2, currentTime=0)
        self.event("PLAYING", 2, currentTime=0)
        self.event("PLAYING", 3, currentTime=12, media=item(source(fmt="wav", token="b")))
        await asyncio.sleep(0)
        self.assertEqual([x[5] is not None for x in self.events], [False, True, True, False, False, False])
        self.assertGreater(self.events[2][5], self.events[1][5])

    async def test_fresh_load_after_failure(self):
        self.event("PLAYING", media=item())
        self.error()
        fresh = source(token="b")
        self.event("IDLE", 1, extendedStatus={"playerState": "LOADING",
                   "mediaSessionId": 2, "media": item(fresh)})
        self.error(1, media=item())
        self.event("PLAYING", 2)
        self.error(2)
        await asyncio.sleep(0)
        self.assertEqual([x[1] for x in self.events],
                         ["playing", "error", "buffering", "playing", "error"])
        self.assertNotEqual(self.events[0][3], self.events[-1][3])
        self.assertEqual(self.events[-1][2], fresh)

    async def test_fresh_load_after_a_reconnect(self):
        # The stream this load replaces is neither failed nor retired on the new connection.
        fresh = source(token="b")
        # The reason on the load's outer row, then the one the old item repeats.
        for outer, reason, repeat in (
                ("ERROR", "ERROR", True), ("ERROR", "CANCELLED", False), ("ERROR", "FINISHED", False),
                ("ERROR", None, False),
                # test_fresh_load_after_failure as the receiver sends it: no reason on the outer row.
                (None, "ERROR", True), (None, None, True), (None, "CANCELLED", False), ("FINISHED", "ERROR", True),
                # An item Cast says was stopped is never taken for a repeat.
                ("CANCELLED", "CANCELLED", False), ("INTERRUPTED", "INTERRUPTED", False),
                ("CANCELLED", "ERROR", False)):
            for loaded in (False, True):
                self.start()
                self.event("PLAYING", media=item())
                self.watch.channel_disconnected()
                self.start()
                self.event("IDLE", 1, idleReason=outer, extendedStatus={"playerState": "LOADING",
                           "mediaSessionId": 2, "media": item(fresh)})
                if loaded:
                    self.event("PLAYING", 2)
                await asyncio.sleep(0)
                self.events.clear()
                self.event("IDLE", 1, idleReason=reason, media=item())
                self.event("IDLE", 1, idleReason=reason)
                self.event("PLAYING", 2)
                self.error(2)
                await asyncio.sleep(0)
                states = [x[1] for x in self.events]
                if repeat:
                    self.assertEqual(states, ["playing", "error"])
                    self.assertEqual(self.events[-1][2], fresh)
                else:
                    # Any other end of the replaced item, such as a Stop, is still seen.
                    self.assertIn(states[0], ("away", "idle"))
                    self.assertNotIn("error", states)

    async def test_loading_with_previous_idle_reason_and_no_new_id(self):
        for i, reason in enumerate(("ERROR", "CANCELLED", "INTERRUPTED", "FINISHED", None)):
            mid = 2*i+1
            self.event("PLAYING", mid, media=item())
            self.error(mid)
            fresh = source(token="b")
            for outer_id in ({"mediaSessionId": mid}, {}):
                self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": [{
                    **outer_id, "playerState": "IDLE", "idleReason": reason,
                    "extendedStatus": {"playerState": "LOADING", "media": item(fresh)}}]})
            self.assertFalse(self.watch.armed)
            self.error(mid)  # late duplicate error from the old stream
            self.event("PLAYING", mid+1, media=item(fresh))
            self.error(mid+1)
            await asyncio.sleep(0)
            self.assertEqual([x[1] for x in self.events],
                             ["playing", "error", "buffering", "buffering", "playing", "error"])
            self.assertNotEqual(self.events[1][3], self.events[2][3])
            self.assertNotEqual(self.events[2][3], self.events[4][3])
            self.assertEqual(self.events[4][2], fresh)
            self.events.clear()

    async def test_provisional_load_never_confirms_error_or_ambiguous_session(self):
        for i, packet in enumerate([
                {"playerState": "PLAYING"},  # no media or known replacement id
                {"playerState": "IDLE", "idleReason": "ERROR", "media": item(source(token="b"))},
                {"playerState": "PLAYING", "media": item(source(token="c"))},
                {"playerState": "IDLE", "idleReason": "CANCELLED"},
                {"playerState": "PAUSED"}, None]):
            mid = 2*i+1
            self.event("PLAYING", mid, media=item())
            self.event("IDLE", mid, idleReason="ERROR",
                       extendedStatus={"playerState":"LOADING", "media":item(source(token="b"))})
            rows = [{"mediaSessionId":mid+1, **packet}] if packet else []
            self.watch.receive_message(MSG, {"type":"MEDIA_STATUS", "status":rows})
            self.error(mid+1)
            await asyncio.sleep(0)
            states = [x[1] for x in self.events]
            self.assertEqual(states[:2], ["playing", "buffering"])
            self.assertIn(states[2], ("idle", "away"))
            self.assertNotIn("error", states)
            self.events.clear()

    async def test_loading_unknown_wrong_and_repeated_media(self):
        for i, media in enumerate(({}, item(source(AUDIO)), item(), item(source(token="b"), "Other"))):
            self.event("PLAYING", i, media=item())
            self.error(i, extendedStatus={"playerState":"LOADING", "media":media})
            await asyncio.sleep(0)
            self.assertEqual([x[1] for x in self.events], ["playing", "away"])
            self.events.clear()

    async def test_conflicting_load_ids_never_authorize(self):
        self.event("PLAYING", media=item())
        self.error()
        for update in ({"mediaSessionId":2}, {}, {"mediaSessionId":3}):
            self.event("IDLE", extendedStatus={"playerState":"LOADING",
                       "media":item(source(token="b")), **update})
        await asyncio.sleep(0)
        self.assertEqual([x[1] for x in self.events],
                         ["playing", "error", "buffering", "buffering", "away"])
        self.assertFalse(self.watch.armed)

    async def test_only_active_uninterrupted_session(self):
        for mid, reason in enumerate(("CANCELLED", "FINISHED", "INTERRUPTED", None), 10):
            self.event("PLAYING", mid, media=item())
            self.event("IDLE", mid, idleReason=reason)
            self.error(mid)
        self.event("BUFFERING", 20, media=item())
        self.error(20)
        self.event("PLAYING", 21, media=item())
        self.event("PAUSED", 21)
        self.event("BUFFERING", 21)
        self.error(21)
        self.error(22, media=item())
        await asyncio.sleep(0)
        self.assertNotIn("error", [x[1] for x in self.events])

    async def test_only_idle_carries_its_reason(self):
        reasons = ("CANCELLED", "INTERRUPTED", "FINISHED", "ERROR", None)
        for mid, reason in enumerate(reasons):
            self.event("BUFFERING", mid, media=item())
            self.event("IDLE", mid, idleReason=reason)
        self.event("PLAYING", 9, media=item())
        self.error(9)
        await asyncio.sleep(0)
        self.assertEqual([(x[1], x[7]) for x in self.events], [
            *(row for reason in reasons for row in (("buffering", None), ("idle", reason))),
            ("playing", None), ("error", None)])

    async def test_foreign_or_malformed_never_retains_media(self):
        for mid, bad in enumerate(({"media": item(source(AUDIO))},
                {"media": item(source(token="b"))}, {"media": item(title="Other")},
                {"media": item("https://external.invalid/private")}, {"media": None},
                {"extendedStatus": {"playerState": "LOADING"}}, {"loadingItemId": 2})):
            self.event("PLAYING", mid, media=item())
            self.error(mid, **bad)
            self.error(mid)
        self.event("PLAYING", 80, media=item())
        for data in (None, {}, [None], [1, 2], [{"playerState": "IDLE", "idleReason": "ERROR"}]):
            self.watch.receive_message(MSG, {"type": "MEDIA_STATUS", "status": data})
        self.error(80)
        await asyncio.sleep(0)
        self.assertNotIn("error", [x[1] for x in self.events])
        self.assertTrue(all(x[2] in ("", source()) for x in self.events))

    async def test_old_app_media_and_socket_cannot_authorize(self):
        self.event("PLAYING", media=item())
        self.event("PLAYING", 2, media=item(source(token="b")))
        self.error(1, media=item())
        self.watch.receive_message(SimpleNamespace(source_id="old"),
            {"type": "MEDIA_STATUS", "status": [
                {"playerState": "IDLE", "mediaSessionId": 2, "idleReason": "ERROR"}]})
        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "session_id": "different"}))
        self.error(2)
        self.event("PLAYING", 3, media=item())
        self.watch.new_cast_status(SimpleNamespace(**{**RECEIVER, "app_id": "other"}))
        self.error(3)
        self.start()
        self.error(3)
        self.event("PLAYING", media=item())
        self.watch.new_connection_status(SimpleNamespace(status="LOST"))
        self.error()
        await asyncio.sleep(0)
        self.assertNotIn("error", [x[1] for x in self.events])
        sessions = [x[3] for x in self.events if x[1] == "playing"]
        self.assertNotEqual(sessions[0], sessions[-1])

    async def test_delayed_callback_or_retired_socket(self):
        self.event("PLAYING", media=item())
        with patch.object(cast, "time", monotonic=lambda: 0):
            self.error()
        await asyncio.sleep(0)
        self.assertEqual([x[1] for x in self.events], ["playing", "away"])
        self.event("PLAYING", 2, media=item())
        self.error(2)
        self.watch.closed = True
        await asyncio.sleep(0)
        self.assertEqual(len(self.events), 2)


class Discovery(unittest.IsolatedAsyncioTestCase):
    async def test_transient_timeout_is_distinct_from_invalid_identity(self):
        info = Mock(port=8009, properties={b"id": b"not-a-uuid"})
        info.async_request = AsyncMock(side_effect=[False, TimeoutError(), True])
        with patch.object(cast, "AsyncServiceInfo", return_value=info):
            self.assertIs(await cast.resolve(None, "name"), cast.UNRESOLVED)
            self.assertIs(await cast.resolve(None, "name"), cast.UNRESOLVED)
            self.assertIsNone(await cast.resolve(None, "name"))

    async def test_pinned_disconnect_timeout(self):
        # No worker or network: verify the library wrapper raises after a
        # Thread.join timeout even though Thread.join itself returns None.
        cc = Mock()
        cc.join.side_effect = lambda timeout: cast.Chromecast.join(cc, timeout)
        cc.socket_client.is_alive.return_value = True
        with self.assertRaises(TimeoutError):
            cast.Chromecast.disconnect(cc, timeout=7)
        cc.socket_client.join.assert_called_once_with(timeout=7)

    async def test_rename_timeout_invalid_target_and_removal(self):
        zc = Mock(async_close=AsyncMock())
        browser = Mock(async_cancel=AsyncMock())
        discover = Mock(return_value=browser)
        report = Mock()
        targets = {}
        observers = []
        waiting = asyncio.Event()

        class Change(asyncio.Event):
            async def wait(self):
                waiting.set()
                return await super().wait()

        def observe(player, host, callback, rejoin=None):
            observer, cc = Mock(player=player), Mock()
            observer.handover.return_value = None, "away"
            observers.append((observer, cc))
            return observer, cc

        with patch.object(cast, "AsyncZeroconf", return_value=zc), \
                patch.object(cast, "AsyncServiceBrowser", discover), \
                patch.object(cast, "resolve", AsyncMock(side_effect=lambda z,n: targets[n])), \
                patch.object(cast, "observe", side_effect=observe), \
                patch.object(cast, "asyncio", wraps=asyncio) as api:
            api.Event.return_value = Change()
            task = asyncio.create_task(cast.watch(report, {}))
            await asyncio.wait_for(waiting.wait(), 1)
            handler = discover.call_args.kwargs["handlers"][0]

            async def advertise(**batch):
                waiting.clear()
                for name, state in batch.items():
                    handler(zc, cast.SERVICE, name, state)
                await asyncio.wait_for(waiting.wait(), 1)

            added, updated, removed = (cast.ServiceStateChange.Added,
                                       cast.ServiceStateChange.Updated,
                                       cast.ServiceStateChange.Removed)
            try:
                targets["old"] = target = (MINI,"192.0.2.20")
                await advertise(old=added)
                targets["old"] = cast.UNRESOLVED
                await advertise(old=updated)
                targets["new"] = target
                await advertise(new=added)
                await advertise(old=removed)
                targets["alias"] = target
                await advertise(new=removed, alias=added)
                self.assertEqual(len(observers), 1)
                observers[0][1].disconnect.assert_not_called()
                report.assert_not_called()
                targets["alias"] = (MINI,"192.0.2.21")
                await advertise(alias=updated)
                self.assertEqual(len(observers), 2)
                observers[0][1].disconnect.assert_called_once()
                targets["alias"] = None
                await advertise(alias=updated)
                observers[1][1].disconnect.assert_called_once()
                targets["alias"] = target
                await advertise(alias=added)
                targets["conflict"] = (MINI,"192.0.2.21")
                await advertise(conflict=added)
                observers[2][1].disconnect.assert_called_once()
                self.assertEqual(len(observers), 3)
                await advertise(conflict=removed)
                self.assertEqual(len(observers), 4)
                await advertise(alias=removed)
                observers[3][1].disconnect.assert_called_once()
                self.assertEqual(report.call_count, 4)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_a_speaker_found_again_can_bind_the_titled_stream_its_last_socket_lost(self):
        added, updated, removed = (cast.ServiceStateChange.Added, cast.ServiceStateChange.Updated,
                                   cast.ServiceStateChange.Removed)
        named = item(title="En bog - Biblo GO!")
        named["metadata"]["albumName"] = "Biblo GO!"
        row = lambda state, mid, **fields: {"type": "MEDIA_STATUS", "status": [
            {"playerState": state, "mediaSessionId": mid, **fields}]}

        def connect(observer):
            observer.new_connection_status(SimpleNamespace(status="CONNECTED"))
            observer.new_cast_status(SimpleNamespace(**RECEIVER))

        async def until(check):
            async with asyncio.timeout(1):
                while not check():
                    await asyncio.sleep(.001)

        # The speaker leaves mDNS after our socket is lost, or moves while it is still up.
        for moved, mid, bound in ((False, 1, True), (True, 1, True), (False, 2, False)):
            zc = Mock(async_close=AsyncMock())
            discover = Mock(return_value=Mock(async_cancel=AsyncMock()))
            events, devices, hosts = [], {}, ["192.0.2.20"]
            with patch.object(cast, "AsyncZeroconf", return_value=zc), \
                    patch.object(cast, "AsyncServiceBrowser", discover), \
                    patch.object(cast, "resolve", AsyncMock(side_effect=lambda z, n: (MINI, hosts[-1]))), \
                    patch.object(cast, "Chromecast") as chromecast, patch("builtins.print"):
                task = asyncio.create_task(cast.watch(record(events), devices))
                try:
                    await until(lambda: discover.called)
                    advertise = lambda change: discover.call_args.kwargs["handlers"][0](
                        zc, cast.SERVICE, "speaker", change)
                    advertise(added)
                    await until(lambda: MINI in devices)
                    first = devices[MINI]
                    connect(first)
                    first.receive_message(MSG, row("PLAYING", 1, media=item()))
                    first.receive_message(MSG, row("PLAYING", 1, media=named))
                    # PyChromecast 14.1.1 closes the channels of a socket it lost or disconnects.
                    chromecast.return_value.disconnect.side_effect = lambda timeout: first.channel_disconnected()
                    if moved:
                        hosts.append("192.0.2.21")
                        advertise(updated)
                    else:
                        first.channel_disconnected()
                        first.new_connection_status(SimpleNamespace(status="LOST"))
                        advertise(removed)
                        await until(lambda: MINI not in devices)
                        advertise(added)
                    await until(lambda: devices.get(MINI) not in (None, first))
                    connect(devices[MINI])
                    await asyncio.sleep(0)
                    events.clear()
                    # The returned speaker replays what it had buffered, then somebody stops it.
                    devices[MINI].receive_message(MSG, row("PLAYING", mid, media=named))
                    devices[MINI].receive_message(MSG, row("IDLE", mid, idleReason="CANCELLED"))
                    await asyncio.sleep(0)
                    self.assertEqual([(e[1], e[7]) for e in events],
                                     [("playing", None), ("idle", "CANCELLED")] if bound else [("away", None)]*2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    @asynccontextmanager
    async def speaker(self, devices):
        # watch() over a fake mDNS. The speaker is found and connected, and can move.
        zc = Mock(async_close=AsyncMock())
        discover = Mock(return_value=Mock(async_cancel=AsyncMock()))
        events, hosts, observers = [], [], []
        with patch.object(cast, "AsyncZeroconf", return_value=zc), \
                patch.object(cast, "AsyncServiceBrowser", discover), \
                patch.object(cast, "resolve", AsyncMock(side_effect=lambda z, n: (MINI, hosts[-1]))), \
                patch.object(cast, "Chromecast") as chromecast, patch("builtins.print"):
            # PyChromecast 14.1.1 closes the channels of a socket it disconnects.
            disconnect = chromecast.return_value.disconnect
            disconnect.side_effect = lambda timeout: observers[-1].channel_disconnected()
            task = asyncio.create_task(cast.watch(record(events), devices))

            async def move():
                hosts.append(f"192.0.2.{20 + len(hosts)}")
                async with asyncio.timeout(1):
                    while not discover.called:
                        await asyncio.sleep(.001)
                    discover.call_args.kwargs["handlers"][0](
                        zc, cast.SERVICE, "speaker", cast.ServiceStateChange.Updated)
                    while devices.get(MINI) in (None, *observers):
                        await asyncio.sleep(.001)
                observers.append(devices[MINI])
                observers[-1].new_connection_status(SimpleNamespace(status="CONNECTED"))
                observers[-1].new_cast_status(SimpleNamespace(**RECEIVER))
                await asyncio.sleep(0)
                return observers[-1]

            try:
                yield events, disconnect, move
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_a_disconnect_that_times_out_still_hands_the_lost_stream_on(self):
        async with self.speaker({}) as (events, disconnect, move):
            first = await move()
            first.receive_message(MSG, status("PLAYING", media=item()))
            first.receive_message(MSG, status("PLAYING", media=named()))
            # A half-open socket: the worker never gets to close its channel.
            disconnect.side_effect = TimeoutError
            handover = first.handover

            def outlived():
                # It can still take in a packet, though nothing of it counts any more.
                handed = handover()
                first.new_cast_status(SimpleNamespace(**RECEIVER))
                first.receive_message(MSG, status("PLAYING", 2, media=item()))
                return handed

            first.connection = "still up"
            first.handover = outlived
            second = await move()
            # Reported by the watcher itself, then by the new observer.
            self.assertEqual([e[1] for e in events][-3:], ["playing", "disconnected", "disconnected"])
            events.clear()
            second.receive_message(MSG, status("IDLE", idleReason="CANCELLED", media=named()))
            await asyncio.sleep(0)
            self.assertEqual([(e[1], e[7]) for e in events], [("idle", "CANCELLED")])

    async def test_a_speaker_that_moves_twice_keeps_the_stream_it_rejoined_before_it_played(self):
        async with self.speaker({}) as (events, disconnect, move):
            first = await move()
            first.receive_message(MSG, status("PLAYING", media=item()))
            first.receive_message(MSG, status("PLAYING", media=named()))
            second = await move()
            second.receive_message(MSG, status("BUFFERING", media=named()))
            await asyncio.sleep(0)
            self.assertEqual([e[1] for e in events], ["away", "away", "playing", "playing",
                                                      *["disconnected"]*3, "buffering"])
            events.clear()
            third = await move()
            third.receive_message(MSG, status("IDLE", idleReason="CANCELLED", media=named()))
            await asyncio.sleep(0)
            self.assertEqual([(e[1], e[7]) for e in events],
                             [*[("disconnected", None)]*3, ("idle", "CANCELLED")])

    async def test_what_the_receiver_says_until_a_retired_socket_has_closed_still_lands(self):
        devices = {}
        async with self.speaker(devices) as (events, disconnect, move):
            first = await move()
            first.receive_message(MSG, status("PLAYING", media=item()))
            await asyncio.sleep(0)
            events.clear()

            def close(timeout):
                # The worker hears a Stop while the loop waits for its socket to close.
                self.assertNotIn(MINI, devices)
                first.receive_message(MSG, status("IDLE", idleReason="CANCELLED"))
                first.channel_disconnected()

            disconnect.side_effect = close
            await move()
            self.assertEqual([(e[1], e[7]) for e in events[:2]], [("idle", "CANCELLED"), ("disconnected", None)])
            # The retired observer is silent from then on.
            events.clear()
            first.new_connection_status(SimpleNamespace(status="CONNECTED"))
            await asyncio.sleep(0)
            self.assertEqual(events, [])

    async def test_only_configured_physical_uuid(self):
        info = Mock(port=8009, properties={b"id": cast.TARGETS[MINI][1].encode()})
        info.parsed_addresses.return_value = ["127.0.0.1", "192.0.2.20"]
        info.async_request = AsyncMock(return_value=True)
        with patch.object(cast, "AsyncServiceInfo", return_value=info):
            self.assertEqual(await cast.resolve(None, "name"), (MINI, "192.0.2.20"))
            info.port = 32101
            self.assertIsNone(await cast.resolve(None, "name"))
            info.port = 8009
            info.properties[b"id"] = b"ffffffff-ffff-ffff-ffff-ffffffffffff"
            self.assertIsNone(await cast.resolve(None, "name"))

    async def test_an_app_closed_on_a_live_link_ends_its_stream_like_a_stop(self):
        # PyChromecast's own dispatch closes the channel before it passes on the receiver's status.
        from pychromecast.socket_client import CastMessage, NS_CONNECTION

        def apps(*found):
            return {"type": "RECEIVER_STATUS", "status": {"applications": [
                {"appId": app, "sessionId": session, "transportId": session,
                 "namespaces": [{"name": "urn:x-cast:com.google.cast.media"}]} for app, session in found]}}

        for last, ended in (({"playerState": "PLAYING"}, False),
                            ({"playerState": "BUFFERING", "loadingItemId": 2}, False),
                            ({"playerState": "IDLE", "idleReason": "FINISHED"}, True)):
            for how in ("gone", "other app", "new session", "close", "link lost"):
                with self.subTest(last=last, how=how):
                    events = []
                    with patch("socket.create_connection", side_effect=AssertionError), \
                            patch.object(cast.Chromecast, "start"), patch("builtins.print"):
                        observer, cc = cast.observe(MINI, "192.0.2.20", record(events))
                        client = cc.socket_client
                        receiver = CastMessage(namespace=client.receiver_controller.namespace,
                                               source_id="receiver-0", destination_id="sender-0")
                        with patch.object(client, "send_message"):
                            try:
                                client._report_connection_status(SimpleNamespace(status="CONNECTED"))
                                client._route_message(receiver, apps((cast.MA_APP, "app")))
                                msg = CastMessage(namespace=observer.namespace, source_id="app", destination_id="*")
                                for row in ({"playerState": "PLAYING", "media": item()}, last):
                                    client._route_message(msg, {"type": "MEDIA_STATUS", "status": [
                                        {"mediaSessionId": 1, **row}]})
                                await asyncio.sleep(0)
                                events.clear()
                                if how == "close":
                                    client._route_message(CastMessage(
                                        namespace=NS_CONNECTION, source_id="app", destination_id="sender-0"),
                                        {"type": "CLOSE"})
                                if how == "link lost":
                                    client._report_connection_status(SimpleNamespace(status="LOST"))
                                    client._report_connection_status(SimpleNamespace(status="CONNECTED"))
                                client._route_message(receiver, apps(*{
                                    "other app": [("other", "b")], "new session": [(cast.MA_APP, "b")]}.get(how, [])))
                                await asyncio.sleep(0)
                            finally:
                                client._cleanup()
                    told = [(e[1], e[7]) for e in events if e[1] != "disconnected"]
                    self.assertEqual(events[0][1], "disconnected")
                    self.assertEqual(told, [("away", None if ended or how == "link lost" else "CANCELLED")])

    async def test_pinned_library_dispatch_sends_no_playback_commands(self):
        # Exercise PyChromecast’s actual dispatch and built-in channel hooks,
        # with its worker start and all wire operations disabled.
        from pychromecast.socket_client import CastMessage

        events = []
        with patch("socket.create_connection", side_effect=AssertionError), \
                patch.object(cast.Chromecast, "start"), patch("builtins.print"):
            observer, cc = cast.observe(AUDIO, "192.0.2.20", lambda *args: events.append(args))
            client = cc.socket_client
            with patch.object(client, "send_message") as dispatch:
                try:
                    client._report_connection_status(SimpleNamespace(status="CONNECTED"))
                    client._route_message(
                        CastMessage(namespace=client.receiver_controller.namespace,
                                    source_id="receiver-0", destination_id="sender-0"),
                        {"type": "RECEIVER_STATUS", "status": {"applications": [{
                            "appId": cast.MA_APP, "sessionId": "app", "transportId": "transport",
                            "namespaces": [{"name": observer.namespace}]}]}})
                    msg = CastMessage(namespace=observer.namespace, source_id="transport", destination_id="*")
                    for row in ({"playerState": "PLAYING", "media": item(source(AUDIO))},
                                {"playerState": "IDLE", "idleReason": "ERROR"}):
                        client._route_message(msg, {"type": "MEDIA_STATUS", "status": [
                            {"mediaSessionId": 1, **row}]})
                    await asyncio.sleep(0)
                finally:
                    client._cleanup()
        self.assertEqual([e[:2] for e in events[-2:]], [(AUDIO, "playing"), (AUDIO, "error")])
        self.assertEqual([args[2]["type"] for args, _ in dispatch.call_args_list],
                         ["CONNECT", "GET_STATUS", "CLOSE"])

    async def test_passive_only_close_on_cancellation(self):
        ready = asyncio.Event()
        zc = Mock(async_close=AsyncMock())
        browser = Mock(async_cancel=AsyncMock())
        cc = Mock()
        cc.start.side_effect = ready.set

        def discover(zeroconf, service, handlers):
            handlers[0](zeroconf, service, "speaker", cast.ServiceStateChange.Added)
            return browser

        with patch.object(cast, "AsyncZeroconf", return_value=zc), \
                patch.object(cast, "AsyncServiceBrowser", side_effect=discover), \
                patch.object(cast, "resolve", AsyncMock(return_value=(MINI, "192.0.2.20"))), \
                patch.object(cast, "Chromecast", return_value=cc):
            task = asyncio.create_task(cast.watch(Mock(), {}))
            await asyncio.wait_for(ready.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([c[0] for c in cc.mock_calls], [
            "register_handler", "register_status_listener", "register_connection_listener",
            "start", "disconnect"])
        observer = cc.register_handler.call_args.args[0]
        self.assertTrue(observer.closed)
        self.assertIsNone(observer.supporting_app_id)
        browser.async_cancel.assert_awaited_once()
        zc.async_close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
