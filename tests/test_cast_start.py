"""Startup and titles with a real Guard, Cast observer and HA service decoder, no network."""

import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from test_cast_watch import AUDIO, MINI, RECEIVER, item, source

MSG = SimpleNamespace(source_id="transport", destination_id="sender")
from cast_watch import Observer
import cast_start
from cast_start import NATIVE
from channel import unpack
from ha_link import Link
from recovery import Guard

KEY = "a" * 24
URI = "vban_receiver--Example://audio_source/main"


class CastFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(cast_start, "HOLD", 0.025))
        self.sent = []
        self.g = Guard(lambda *args: self.sent.append(args))
        self.link = Link(None, self.g, Mock())
        self.link.identity = AsyncMock(return_value=True)
        self.link.refresh = AsyncMock(return_value=True)
        self.o = Observer(AUDIO, self.g.report)
        self.g.devices[AUDIO] = self.o
        self.o.new_connection_status(SimpleNamespace(status="CONNECTED"))
        self.o.new_cast_status(SimpleNamespace(**RECEIVER))
        await asyncio.sleep(0)
        self.calls = []

        def dispatch(dst, ns, data, *, no_add_request_id=False):
            self.assertTrue(no_add_request_id)
            self.assertTrue(1_000_000_000 <= data["requestId"] < 2_000_000_000)
            # Deterministic IDs for the scripted replies below.
            data["requestId"] = 100 + len(self.calls)
            self.calls.append((dst, ns, data.copy()))

        self.o._socket_client = SimpleNamespace(
            source_id="sender",
            stop=threading.Event(),
            connecting=False,
            _force_recon=False,
            app_namespaces=[self.o.namespace],
            send_message=dispatch,
            _socket_lock=threading.RLock(),
            _open_channels=["transport"],
        )
        self.addCleanup(self.g.offline)
        self.reset()

    def reset(self):
        self.g.offline()
        self.g.cast.clear()
        self.g.seen.clear()
        self.g.online(self.link, {AUDIO: {"state": "idle"}, NATIVE: {"state": "off"}})
        self.o.latest = None
        self.o.started_session = self.o.session = None
        self.o.url = ""
        self.o.retired.clear()
        self.calls.clear()
        self.sent.clear()
        self.url = source(AUDIO, "wav")
        self.sid = (*self.o.receiver, 72)

    def call(self, service="play_media", player=AUDIO, tag=KEY, uri=URI):
        self.link._service(
            {
                "data": {
                    "domain": "media_player",
                    "service": service,
                    "service_data": {
                        "entity_id": player,
                        "media_content_type": "music",
                        "media_content_id": uri,
                        "extra": {"biblo_start": tag},
                    },
                },
                "time_fired": datetime.now(timezone.utc).isoformat(),
            }
        )

    def ha(self, state, volume=0.06, url=None, group=None):
        stamp = datetime.now(timezone.utc)
        attrs = {
            AUDIO: dict(source="Biblo GO!", media_content_id=URI, group_members=group or []),
            NATIVE: dict(
                app_id=RECEIVER["app_id"],
                app_name="Music Assistant",
                media_title="Biblo GO!",
                media_content_id=url or self.url,
                volume_level=volume,
                is_volume_muted=False,
            ),
        }
        for e, a in attrs.items():
            self.g.update(
                e, dict(state=state, attributes=a, last_updated=stamp.isoformat()), stamp.timestamp()
            )
        return stamp.timestamp()

    async def packet(self, state, mid=72, request=0, pos=0, url=None):
        self.o.receive_message(
            MSG,
            {
                "type": "MEDIA_STATUS",
                "requestId": request,
                "status": [
                    dict(
                        mediaSessionId=mid,
                        playerState=state.upper(),
                        currentTime=pos,
                        media=item(url or self.url),
                    )
                ],
            },
        )
        await asyncio.sleep(0)

    async def wait(self, test):
        async with asyncio.timeout(0.7):
            while not test():
                await asyncio.sleep(0.005)


class Titles(CastFixture):
    async def arm(self):
        self.ha("playing")
        await self.packet("playing")
        self.g.message("arm", KEY, AUDIO)
        self.assertTrue(self.g.matches(KEY, "playing"))
        self.assertFalse(self.calls)

    async def probe(self):
        await self.arm()
        self.g.message("title", KEY, ["Søen: et eventyr", 0, None])
        await self.wait(lambda: self.calls)
        self.assertEqual(self.calls[0][2], dict(type="GET_STATUS", sessionId="app",
                                               mediaSessionId=72, requestId=100))
        return self.g.session.title_task

    async def test_publish_book_section_on_verified_feed_without_seeking_stream(self):
        await self.arm()
        # 298 s into a 5510 s book, ten seconds into this
        # connection. Three seconds of book audio are still in flight.
        self.o.clock.origin = time.monotonic() - 13
        section = [298, 5510, self.o.clock.origin + 13, self.g.feed[3]]
        self.g.message("title", KEY, ["Søen", 0, section])
        await self.wait(lambda: self.calls)
        await self.packet("playing", request=100, pos=10)
        await self.g.session.title_task
        self.assertEqual([msg["type"] for _, _, msg in self.calls], ["GET_STATUS", "PLAY"])
        msg = self.calls[-1][2]
        meta = msg["customData"]["metadata"]
        self.assertEqual(meta["sectionStartTimeInMedia"], -285)
        self.assertEqual(meta["sectionDuration"], 5510)
        self.assertEqual(10 - meta["sectionStartTimeInMedia"], 295)
        self.assertEqual(meta["title"], "Søen - Biblo GO!")
        self.assertNotIn("currentTime", msg)
        self.assertNotIn(self.g.feed[3], str(meta))
        self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_timing_never_crosses_feeds_or_an_unknown_cast_origin(self):
        for fault in ("feed", "clock", "rejoined", "delta"):
            self.reset()
            self.o.clock.session = None
            await self.arm()
            section = [30, 600, time.monotonic(), self.g.feed[3]]
            if fault == "clock":
                self.o.clock.origin = None
            if fault == "feed":
                section[3] = "e"*24
            self.g.rejoined = fault == "rejoined"
            self.g.message("title", KEY, ["Søen", 0, section])
            await self.wait(lambda: self.calls)
            await self.packet("playing", request=100, pos=None if fault == "delta" else 0)
            await self.g.session.title_task
            meta = self.calls[-1][2]["customData"]["metadata"]
            self.assertNotIn("sectionDuration", meta, fault)
            self.assertNotIn("sectionStartTimeInMedia", meta, fault)
            self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_feed_change_while_waiting_for_cast_cancels_timing_update(self):
        await self.arm()
        section = [298, 5510, time.monotonic(), self.g.feed[3]]
        self.g.message("title", KEY, ["Søen", 0, section])
        await self.wait(lambda: self.calls)
        self.g.end_feed()
        await self.packet("playing", request=100)
        await self.g.session.title_task
        self.assertEqual([msg["type"] for _, _, msg in self.calls], ["GET_STATUS"])
        self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_same_title_only_refreshes_a_changed_book_section(self):
        for old_start in (-60, -300):
            self.reset()
            await self.arm()
            title = "Søen - Biblo GO!"
            self.g.states[NATIVE]["attributes"].update(
                media_title=title, media_album_name="Biblo GO!")
            section = [300, 600, self.o.clock.origin, self.g.feed[3]]
            self.g.message("title", KEY, ["Søen", 0, section])
            await self.wait(lambda: self.calls)
            meta = dict(title=title, albumName="Biblo GO!", sectionDuration=600,
                        sectionStartTimeInMedia=old_start)
            row = dict(playerState="PLAYING", mediaSessionId=72, currentTime=0,
                       media=dict(contentId=self.url, metadata=meta))
            self.o.receive_message(MSG, dict(type="MEDIA_STATUS", requestId=100, status=[row]))
            await self.g.session.title_task
            if old_start == -300:
                self.assertEqual(len(self.calls), 1)
            else:
                self.assertEqual([msg["type"] for _, _, msg in self.calls], ["GET_STATUS", "PLAY"])
                changed = self.calls[-1][2]["customData"]["metadata"]
                self.assertEqual(changed["sectionStartTimeInMedia"], -300)
                self.assertEqual(changed["title"], title)

    async def test_late_pause_vetoes_timing_update(self):
        await self.arm()
        self.g.states[NATIVE]["attributes"].update(
            media_title="Søen - Biblo GO!", media_album_name="Biblo GO!")
        section = [300, 600, time.monotonic(), self.g.feed[3]]
        self.g.message("title", KEY, ["Søen", 0, section])
        await self.wait(lambda: self.calls)
        task = self.g.session.title_task
        await self.packet("paused", request=100)
        await self.wait(task.done)
        self.assertEqual(len(self.calls), 1)

    async def test_publish_once_on_fresh_reply_and_keep_the_same_session_armed(self):
        task = await self.probe()
        with patch.object(MSG, "destination_id", "*"):
            await self.packet("playing", request=100)
        await task
        self.g.message("title", KEY, ["Duplicate", 0, None])
        title = "Søen: et eventyr - Biblo GO!"
        data = dict(metadataType=3, albumName="Biblo GO!", title=title, songName=title)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1], ("transport", self.o.namespace,
                         dict(type="PLAY", sessionId="app", mediaSessionId=72, requestId=101,
                              customData={"metadata": data})))
        # HA can lead the raw Cast update. Neither is another load.
        state = self.g.states[NATIVE]
        self.g.update(NATIVE, {**state, "attributes": {**state["attributes"],
                      "media_title":title, "media_album_name":"Biblo GO!"}}, time.time())
        self.o.receive_message(MSG, {"type":"MEDIA_STATUS", "status":[dict(
            mediaSessionId=72, playerState="PLAYING", media=dict(contentId=self.url, metadata=data))]})
        await asyncio.sleep(0)
        self.assertTrue(self.g.matches(KEY, "playing"))
        self.assertEqual(self.g.session.original, (self.url, self.sid))
        self.assertNotIn("Søen", self.logs.getvalue() + str(self.sent))
        self.o.receive_message(MSG, {"type":"MEDIA_STATUS", "status":[dict(
            mediaSessionId=72, playerState="IDLE", idleReason="ERROR")]})
        await asyncio.sleep(0)
        self.assertIn(("error", KEY), self.sent)
        self.g.offline()

    async def test_unconfirmed_reply_does_not_send_play_or_disarm_recovery(self):
        task = await self.probe()
        await self.packet("playing", request=99)
        with patch.object(MSG, "destination_id", "someone-else"):
            await self.packet("playing", request=100)
        await task
        await self.packet("playing", request=100)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_deltas_cannot_confirm_title_permission(self):
        task = await self.probe()
        self.o.receive_message(MSG, {"type":"MEDIA_STATUS", "requestId":100, "status":[dict(
            mediaSessionId=72, playerState="PLAYING")]})
        await task
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_pause_even_on_our_probe_cannot_resume(self):
        task = await self.probe()
        await self.packet("paused", request=100)
        await self.wait(task.done)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.g.session)

    async def test_stop_after_status_request_wins(self):
        task = await self.probe()
        self.call("media_stop")
        await self.packet("playing", request=100)
        await self.wait(task.done)
        await self.wait(lambda: not self.o.title_probe)
        self.assertEqual(len(self.calls), 1)

    async def test_book_change_cancels_worker_already_waiting_for_socket(self):
        await self.probe()
        with self.o._socket_client._socket_lock:
            await self.packet("playing", request=100)
            self.g.message("arm", "c"*24, AUDIO)
        await self.wait(lambda: not self.o.title_probe)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.g.matches("c"*24, "playing"))

    async def test_stale_key_sleep_deadline_or_changed_registry_never_dispatch(self):
        for fault in ("key", "timer", "identity", "disconnected"):
            self.reset()
            await self.arm()
            self.link.identity.return_value = fault != "identity"
            self.link.refresh.return_value = fault != "disconnected"
            self.g.message("title", "b"*24 if fault == "key" else KEY,
                           ["Bog", time.time() + .2 if fault == "timer" else 0, None])
            if self.g.session.title_task:
                await self.g.session.title_task
            self.assertFalse(self.calls)
            self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_failed_title_does_not_recast_or_cancel_audio(self):
        original = self.o._socket_client.send_message
        def fail(dst, ns, data, **kw):
            original(dst, ns, data, **kw)
            if data["type"] == "PLAY":
                raise ConnectionError(data)
        self.o._socket_client.send_message = fail
        task = await self.probe()
        await self.packet("playing", request=100)
        await task
        self.assertTrue(self.g.matches(KEY, "playing"))
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("Søen", self.logs.getvalue())


class Start(CastFixture):
    async def pausing(self):
        self.g.message("stage", KEY, 0)
        self.call()
        await self.packet("buffering")
        self.ha("playing")
        await self.packet("playing")
        await self.wait(lambda: len(self.calls) == 1)
        self.assertEqual(
            self.calls[0],
            (
                "transport",
                self.o.namespace,
                dict(type="PAUSE", sessionId="app", mediaSessionId=72, requestId=100),
            ),
        )
        return self.g.stage

    async def holding(self):
        s = await self.pausing()
        stamp = self.ha("paused")
        await self.packet("paused", request=100, pos=0.21)
        self.ha("paused")
        await self.wait(lambda: ("staging", KEY, stamp) in self.sent)
        return s

    async def test_the_old_app_closing_as_the_new_load_opens_keeps_the_stage(self):
        for before in ("stage", "load"):
            self.reset()
            # An ended stream is still bound. Opening the app anew closes its channel.
            await self.packet("idle", mid=71, url=source(AUDIO, "wav", token="f"))
            self.assertEqual(self.g.cast[AUDIO][0], "idle")
            self.g.message("stage", KEY, 0)
            if before == "load":
                self.call()
            self.o.channel_disconnected()
            await asyncio.sleep(0)
            self.assertEqual(self.g.cast[AUDIO][0], "disconnected")
            if before == "stage":
                self.call()
            self.assertEqual(self.g.stage.phase, "loading")
            self.o.new_cast_status(SimpleNamespace(**{**RECEIVER, "session_id": before}))
            await asyncio.sleep(0)
            self.assertEqual(self.g.cast[AUDIO][0], "away")
            self.assertTrue(self.g.stage, before)
        self.g.offline()

    async def test_success_and_transfer_to_recovery(self):
        await self.holding()
        self.g.message("proceed", KEY)
        await self.wait(lambda: len(self.calls) == 2)
        self.assertEqual(
            self.calls[1],
            (
                "transport",
                self.o.namespace,
                dict(type="PLAY", sessionId="app", mediaSessionId=72, requestId=101),
            ),
        )
        await self.packet("buffering", pos=0.21)
        self.ha("playing")
        self.assertNotIn(("started", KEY), self.sent)
        await self.packet("playing", pos=0.4)
        await self.wait(lambda: ("started", KEY) in self.sent)
        self.assertTrue(self.g.matches(KEY, "playing"))
        self.assertFalse(any(msg[0] in ("lead_pcm", "hold_pcm") for msg in self.sent))
        self.g.message("arm", "b" * 24, AUDIO)
        self.assertEqual(self.g.session.original, (self.url, self.sid))
        self.assertNotIn(self.url, str(self.sent) + self.logs.getvalue())
        self.g.message("proceed", KEY)
        await self.packet("paused", pos=2)
        self.ha("paused")
        self.assertEqual(self.sent[-1][0], "hold_pcm")
        self.assertEqual(len(self.calls), 2)

    async def test_only_real_tagged_call_in_time(self):
        for opts in (
            dict(tag=None),
            dict(tag="b" * 24),
            dict(uri="other"),
            dict(player=MINI),
            dict(service="media_play"),
        ):
            self.reset()
            self.g.message("stage", KEY, 0)
            self.call(**opts)
            self.assertIsNone(self.g.stage, opts)
            await self.packet("playing")
            self.ha("playing")
            self.assertFalse(self.calls)

    async def test_no_eligible_target(self):
        for entity in (AUDIO, NATIVE):
            for state in ("unknown", "unavailable", "playing", "buffering", "paused"):
                self.reset()
                self.g.states[entity]["state"] = state
                self.g.message("stage", KEY, 0)
                self.assertIn(("skip", KEY), self.sent)
                self.assertFalse(self.calls)

    async def test_skip_before_acting_only(self):
        for fault in (
            "late",
            "mp3",
            "seen",
            "bad_identity",
            "another_session",
            "stale",
            "missing_observer",
        ):
            self.reset()
            self.link.identity.return_value = fault != "bad_identity"
            if fault == "missing_observer":
                self.g.devices.clear()
            self.g.message("stage", KEY, 0)
            self.call()
            if fault == "mp3":
                self.url = source(AUDIO, "mp3")
            if fault == "seen":
                self.g.seen.append(self.url)
            if fault == "another_session":
                await self.packet("buffering", mid=12)
            if fault == "stale":
                self.g.update(NATIVE, {"state": "idle"}, time.time() - 4)
            self.ha("playing")
            await self.packet("playing", pos=1 if fault == "late" else 0)
            await self.wait(lambda: not self.g.stage)
            self.assertFalse(self.calls, fault)

    async def test_only_positive_exact_pause_ack(self):
        for request, mid in ((0, 72), (999, 72), (100, 73), (True, 72)):
            self.reset()
            await self.pausing()
            await self.packet("paused", request=request, mid=mid)
            self.ha("paused")
            self.g.message("proceed", KEY)
            self.assertIsNone(self.g.stage)
            self.assertEqual(len(self.calls), 1)
            self.assertFalse(any(msg[0] == "staging" for msg in self.sent))

    async def test_intervention_before_play(self):
        for fault in (
            "stop",
            "pause",
            "other",
            "user_tap",
            "new_media",
            "new_uri",
            "timer",
            "cancel",
            "recovery",
            "volume",
            "group",
            "refresh",
            "offline",
            "timeout",
            "closed",
            "disconnect",
            "duplicate",
            "unavailable",
            "another_pause",
            "channel",
            "receiver",
            "tag",
        ):
            self.reset()
            self.link.refresh.return_value = True
            s = await self.holding()
            self.g.message("proceed", KEY)
            if fault == "stop":
                self.call("media_stop")
            if fault == "pause":
                self.call("media_pause", NATIVE)
            if fault == "other":
                self.call(uri="different")
            if fault == "user_tap":
                await self.packet("playing", pos=0.2)
            if fault == "new_media":
                await self.packet("paused", mid=74)
            if fault == "new_uri":
                self.ha("paused", url=source(AUDIO, "wav", token="b"))
            if fault == "timer":
                s.deadline = time.time() - 0.1
            if fault == "cancel":
                self.g.message("cancel", KEY)
            if fault == "recovery":
                self.g.message("arm", "c" * 24, MINI)
            if fault == "volume":
                self.ha("paused", volume=0.22)
            if fault == "group":
                self.ha("paused", group=[AUDIO, MINI])
            if fault == "refresh":
                self.link.refresh.return_value = False
            if fault == "offline":
                self.g.offline()
            if fault == "timeout":
                s.until = time.monotonic() - 0.01
            if fault == "closed":
                self.o.closed = True
            if fault == "disconnect":
                self.g.devices.clear()
            if fault == "duplicate":
                self.g.message("proceed", KEY)
            if fault == "unavailable":
                self.g.update(NATIVE, None, time.time())
            if fault == "another_pause":
                await self.packet("paused", request=0)
            if fault == "channel":
                self.o._socket_client.app_namespaces = []
            if fault == "receiver":
                self.o.receiver = ("other", "app", "transport")
            if fault == "tag":
                self.call()
            await self.wait(lambda: not self.g.stage)
            self.assertEqual(len(self.calls), 1, fault)
            self.assertNotIn(("started", KEY), self.sent, fault)
            self.o.receiver = self.sid[:3]
            self.o.closed = False
            self.o._socket_client.app_namespaces = [self.o.namespace]
            self.g.devices[AUDIO] = self.o

    async def test_recheck_at_socket_even_when_cast_worker_is_delayed(self):
        for fault in ("cancel", "closed", "stale"):
            self.reset()
            await self.holding()
            client = self.o._socket_client
            lock = threading.RLock()
            waiting = threading.Event()
            done = threading.Event()

            def acquire(**kw):
                waiting.set()
                return lock.acquire(**kw)

            def release():
                lock.release()
                done.set()

            client._socket_lock = SimpleNamespace(acquire=acquire, release=release)
            with lock:
                self.g.message("proceed", KEY)
                await self.wait(waiting.is_set)
                if fault == "cancel":
                    self.g.message("cancel", KEY)
                    self.assertEqual(self.sent[-1][0], "hold_pcm")
                if fault == "closed":
                    client._open_channels.clear()
                if fault == "stale":
                    self.o.request = 777
            await self.wait(done.is_set)
            await self.wait(lambda: self.g.stage is None)
            self.assertEqual(len(self.calls), 1, fault)
            client._open_channels = ["transport"]

    async def test_cast_before_ha_and_intervening_attribute_updates(self):
        await self.pausing()
        await self.packet("paused", request=100)
        self.ha("playing")
        stamp = self.ha("paused")
        await self.wait(lambda: ("staging", KEY, stamp) in self.sent)
        self.g.message("proceed", KEY)
        await self.wait(lambda: len(self.calls) == 2)
        await self.packet("playing", pos=0.5)
        self.ha("paused")
        self.ha("playing")
        await self.wait(lambda: ("started", KEY) in self.sent)

    async def test_readonly_during_setup_and_book_open(self):
        def read():
            for service in ("get_queue", "browse_media", "search", "get_library"):
                self.g.command(service, {AUDIO} if service == "get_queue" else set(), False, time.time())

        await self.holding()
        read()
        self.g.message("proceed", KEY)
        await self.wait(lambda: len(self.calls) == 2)
        await self.packet("playing", pos=0.5)
        self.ha("playing")
        await self.wait(lambda: ("started", KEY) in self.sent)
        read()
        self.assertTrue(self.g.matches(KEY, "playing"))

    async def test_slow_load_and_unconnected_observer_keep_normal_start(self):
        self.o.connection = None
        self.g.message("stage", KEY, 0)
        self.assertIn(("skip", KEY), self.sent)
        self.reset()
        self.o.connection = self.sid[0]
        self.g.message("stage", KEY, 0)
        self.call()
        self.g.stage.until = time.monotonic() - 0.1
        await self.wait(lambda: not self.g.stage)
        self.assertIn(("skip", KEY), self.sent)
        self.assertFalse(self.calls)

    async def test_no_silent_write_failure_or_foreign_ack(self):
        client = self.o._socket_client
        await self.pausing()
        with patch.object(MSG, "destination_id", "someone-else"):
            await self.packet("paused", request=100)
        self.assertIsNone(self.g.stage)
        self.reset()

        def silent_error(dst, ns, data, **kwargs):
            data["requestId"] = 100
            client._force_recon = True

        client.send_message = silent_error
        self.g.message("stage", KEY, 0)
        self.call()
        self.ha("playing")
        await self.packet("playing")
        await self.wait(lambda: not self.g.stage)
        self.assertTrue(client._force_recon)
        self.assertIn(("cancel", KEY), self.sent)

    async def test_mixed_metadata_then_actual_matched_stream(self):
        self.g.message("stage", KEY, 0)
        self.call()
        await self.packet("buffering")
        self.g.update(NATIVE, {"state": "off"}, time.time())
        self.g.update(
            NATIVE,
            {
                "state": "buffering",
                "attributes": {
                    "app_id": RECEIVER["app_id"],
                    "media_title": "Previous track",
                    "media_content_id": "unrelated",
                },
            },
            time.time(),
        )
        self.assertFalse(self.calls)
        await self.packet("playing")
        self.ha("playing")
        await self.wait(lambda: len(self.calls) == 1)
        self.ha("paused")
        await self.packet("paused", request=100)
        await self.wait(lambda: self.g.stage and self.g.stage.requested)
        # A PLAY caused by a metadata refresh is as ambiguous as a tap.
        await self.packet("playing", pos=0.1)
        self.assertIsNone(self.g.stage)
        self.assertEqual(len(self.calls), 1)

    async def test_intervention_during_lagging_ha_updates(self):
        await self.pausing()
        await self.packet("paused", request=100)
        self.ha("paused")
        self.ha("playing")
        self.assertIsNone(self.g.stage)
        self.assertEqual(len(self.calls), 1)
        self.reset()
        await self.holding()
        self.g.message("proceed", KEY)
        await self.wait(lambda: len(self.calls) == 2)
        self.ha("buffering")
        self.ha("paused")
        self.assertIsNone(self.g.stage)
        self.assertNotIn(("started", KEY), self.sent)

    async def test_post_dispatch_wakeup_does_not_repeat_or_undo_play(self):
        await self.holding()
        real = self.o.transport

        def delayed(*args):
            real(*args)
            time.sleep(0.25)

        self.o.transport = delayed
        self.g.message("proceed", KEY)
        await self.wait(lambda: len(self.calls) == 2)
        self.ha("playing")
        await self.packet("playing", pos=0.4)
        await self.wait(lambda: ("started", KEY) in self.sent)
        self.assertEqual(len(self.calls), 2)

    async def test_no_play_if_cancelled_during_refresh(self):
        entered = asyncio.Event()

        async def slow():
            entered.set()
            await asyncio.sleep(1)
            return True

        self.link.refresh.side_effect = slow
        await self.holding()
        self.g.message("proceed", KEY)
        await asyncio.wait_for(entered.wait(), 0.7)
        self.call("media_stop")
        self.assertIsNone(self.g.stage)
        self.assertEqual(len(self.calls), 1)

    async def test_wire_shape(self):
        for verb, value in (
            ("stage", 0),
            ("staging", time.time()),
            ("listening", ""),
            ("proceed", ""),
            ("started", ""),
            ("skip", ""),
        ):
            self.assertEqual(unpack(json.dumps([time.monotonic(), verb, KEY, value])), (verb, KEY, value))
        for value in (True, "", float("inf"), -1):
            self.assertEqual(unpack(json.dumps([time.monotonic(), "stage", KEY, value]))[0], "cancel")

    async def test_staged_confirmation_cannot_return_after_a_tap_or_stop(self):
        for fault in ("tap", "stop", "away", "group"):
            self.reset()
            await self.holding()
            self.g.message("proceed", KEY)
            await self.wait(lambda: len(self.calls) == 2)
            self.ha("playing")
            await self.packet("playing", pos=0.45)
            await self.wait(lambda: ("started", KEY) in self.sent)
            self.assertTrue(self.g.matches(KEY, "playing"))
            if fault == "tap":
                await self.packet("paused", pos=0.6)
            if fault == "stop":
                self.call("media_stop")
            if fault == "away":
                self.g.report(AUDIO, "away", "", ())
            if fault == "group":
                self.ha("playing", group=[AUDIO, MINI])
            await self.packet("playing", pos=0.7)
            self.ha("playing")
            self.assertFalse(self.g.matches(KEY, "playing"), fault)

    async def test_only_confirmed_loading_counts_for_the_speaker_clock(self):
        self.o.receive_message(
            MSG,
            {
                "type": "MEDIA_STATUS",
                "status": [
                    dict(
                        mediaSessionId=1,
                        playerState="IDLE",
                        extendedStatus={"playerState": "LOADING", "media": item(self.url)},
                    )
                ],
            },
        )
        await asyncio.sleep(0)
        self.o.loading_since -= 1.3
        await self.packet("buffering")
        await self.packet("playing")
        self.assertAlmostEqual(self.g.delays[AUDIO], 1.3, delta=0.1)
        self.assertFalse(self.calls)

    async def test_fast_output_wildcard_reply_still_requires_exact_request(self):
        with patch.object(MSG, "destination_id", "*"):
            for request in (None, 0, 7, 101, 100):
                self.reset()
                await self.pausing()
                self.ha("paused")
                await self.packet("paused", request=request)
                if request != 100:
                    self.assertIsNone(self.g.stage)
                    self.assertEqual(len(self.calls), 1)
                    continue
                await self.wait(lambda: self.g.stage and self.g.stage.requested)
                self.g.message("proceed", KEY)
                await self.wait(lambda: len(self.calls) == 2)
                self.ha("playing")
                await self.packet("playing", pos=0.5)
                await self.wait(lambda: ("started", KEY) in self.sent)

    async def test_real_pychromecast_wire_and_silent_write_failure(self):
        # Exercise 14.1.1's actual lock, protobuf and swallowed socket error.
        from pychromecast.socket_client import CastMessage, SocketClient

        client = SocketClient(
            cast_type="audio", tries=1, timeout=1, retry_wait=1, services=set(), zconf=None
        )
        self.addCleanup(client.selector.close)
        for fd in client.socketpair:
            self.addCleanup(fd.close)
        wire = client.socket = Mock()
        client.connecting = False
        client.app_namespaces = [self.o.namespace]
        self.o._socket_client = client
        stage = SimpleNamespace(
            phase="pausing",
            sid=self.sid,
            window=0.35,
            url=self.url,
            first=time.monotonic(),
            current=lambda: True,
        )
        with self.assertRaises(InterruptedError):
            self.o.transport(stage, "PAUSE", {})
        wire.sendall.assert_not_called()
        client._open_channels.append("transport")
        self.o.latest = ("playing", self.url, self.sid)
        self.o.session = self.sid
        stage.pause = {}
        self.o.transport(stage, "PAUSE", stage.pause)
        wire.sendall.assert_called_once()
        message = CastMessage.FromString(wire.sendall.call_args.args[0][4:])
        self.assertEqual(message.destination_id, "transport")
        request = stage.pause["requestId"]
        self.assertTrue(1_000_000_000 <= request < 2_000_000_000)
        self.assertEqual(
            json.loads(message.payload_utf8),
            dict(type="PAUSE", sessionId="app", mediaSessionId=72, requestId=request),
        )
        self.o.request = request
        self.o.latest = ("paused", self.url, self.sid)
        stage.phase = "resuming"
        wire.sendall.side_effect = OSError("test")
        with patch.object(client, "logger"), self.assertRaises(InterruptedError):
            self.o.transport(stage, "PLAY", {})
        self.assertTrue(client._force_recon)
        self.assertEqual(wire.sendall.call_count, 2)

    async def test_cancelled_socket_write_is_never_retried(self):
        for verb in ("PAUSE", "PLAY"):
            self.reset()
            events = []
            send = self.o._socket_client.send_message

            def fail(dst, ns, payload, **kwargs):
                send(dst, ns, payload, **kwargs)
                events.append(payload["type"])
                if payload["type"] == verb:
                    raise ConnectionError

            self.o._socket_client.send_message = fail
            if verb == "PAUSE":
                await self.pausing()
            else:
                await self.holding()
                self.g.message("proceed", KEY)
            await self.wait(lambda: not self.g.stage)
            self.assertEqual(events.count(verb), 1)
            self.assertNotIn(("started", KEY), self.sent)
            self.o._socket_client.send_message = send
