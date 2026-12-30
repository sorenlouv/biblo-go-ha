"""Supervisor WS protocol tests with in-memory sockets. No HA or network access."""

import asyncio
from contextlib import redirect_stdout, suppress
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import socket
import sys
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

TEST_TIMER = "timer.example"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
import ha_link
from channel import Channel, unpack
from main import listen
from speaker_sync import Reports, SpeakerLink

SOURCE = "vban_receiver--Example://audio_source/main"
PLAYER, OTHER = ha_link.PLAYERS
STAMP = 1_798_300_000


def stamp(offset):
    return datetime.fromtimestamp(STAMP + offset, timezone.utc).isoformat()


def row(offset, state, entity=PLAYER):
    return {"entity_id": entity, "state": state, "last_updated": stamp(offset),
            "attributes": {"media_content_id": SOURCE}}


class Socket:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.sent = []
        self.ready = asyncio.Event()
        self.incoming({"type": "auth_required"})

    def incoming(self, message):
        self.queue.put_nowait(message)

    async def receive_json(self):
        message = await self.queue.get()
        if isinstance(message, Exception):
            raise message
        return message

    def reply(self, number, value=None, success=True):
        self.incoming({"id": number, "type": "result", "success": success, "result": value})

    async def send_json(self, message):
        self.sent.append(message)
        kind = message["type"]
        if kind == "auth":
            self.incoming({"type": "auth_ok"})
        elif kind == "auth/current_user":
            self.reply(message["id"], {"id": "test-id"})
        elif kind == "subscribe_events":
            self.reply(message["id"])
        elif kind == "get_states" and not self.ready.is_set():
            self.change(row(0, "paused"))
            self.reply(message["id"], [row(1, "playing"), row(1, "on", "light.test")])
            self.ready.set()

    def event(self, kind, data, at=10, user="test-id"):
        number = next(msg["id"] for msg in self.sent if msg.get("event_type") == kind)
        self.incoming({"id": number, "type": "event", "event": {
            "event_type": kind, "time_fired": stamp(at), "data": data,
            "context": {"user_id": user}}})

    def change(self, value):
        self.event("state_changed", {"entity_id": value["entity_id"], "new_state": value})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


class ProtocolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.socket = Socket()
        self.sink = Mock()
        online = asyncio.Event()
        self.sink.online.side_effect = lambda *_: online.set()
        self.client = Mock()
        self.client.ws_connect.return_value = self.socket
        self.task = asyncio.create_task(ha_link._connect(self.client, "secret", self.sink, Mock(active=set())))
        await asyncio.wait_for(online.wait(), 1)
        self.link, self.states = self.sink.online.call_args.args

    async def asyncTearDown(self):
        self.task.cancel()
        with suppress(asyncio.CancelledError, ConnectionError):
            await self.task

    async def begin(self, operation):
        before = len(self.socket.sent)
        task = asyncio.create_task(operation)
        await asyncio.sleep(0)
        self.assertEqual(len(self.socket.sent), before + 1)
        return task, self.socket.sent[-1]

    async def test_subscribe_before_snapshot_and_no_unrelated_states(self):
        self.assertEqual(self.client.ws_connect.call_args.args, ("ws://supervisor/core/websocket",))
        self.assertEqual(self.socket.sent[0], {"type": "auth", "access_token": "secret"})
        self.assertEqual([x.get("event_type", x["type"]) for x in self.socket.sent],
                         ["auth", "auth/current_user", "state_changed", "call_service", "timer.finished", "get_states"])
        self.assertEqual(self.states, {PLAYER: row(1, "playing")})
        self.socket.change(row(2, "off", "light.test"))
        self.socket.change(row(2, "paused", OTHER))
        await asyncio.sleep(0)
        self.sink.update.assert_called_once_with(OTHER, row(2, "paused", OTHER), STAMP + 10)
        self.assertNotIn(OTHER, self.states)

    async def test_snapshot_applied_in_order_without_replaying_stale_events(self):
        task, req = await self.begin(self.link.refresh())
        self.socket.change(row(3, "idle"))
        self.socket.reply(req["id"], [row(2, "buffering")])
        self.socket.change(row(4, "paused"))
        self.socket.change(row(3, "idle"))
        self.assertTrue(await task)
        self.assertEqual([c.args[1]["state"] for c in self.sink.update.call_args_list],
                         ["idle", "paused"])
        task, req = await self.begin(self.link.refresh())
        self.socket.reply(req["id"], [row(4, "paused"), row(6, "on", "light.test")])
        self.assertTrue(await task)
        self.assertEqual(self.sink.update.call_count, 2)
        task, req = await self.begin(self.link.refresh())
        self.socket.reply(req["id"], [row(5, "playing")])
        self.assertTrue(await task)
        self.sink.update.assert_called_with(PLAYER, row(5, "playing"), STAMP + 5)
        self.socket.event("state_changed", {"entity_id": PLAYER, "new_state": None})
        self.socket.change(row(5, "playing"))
        await asyncio.sleep(0)
        self.sink.update.assert_called_with(PLAYER, None, STAMP + 10)
        self.assertFalse(self.link.states)

    async def test_early_finish_only_for_mini(self):
        self.socket.event("timer.finished", {"entity_id": "timer.unrelated"})
        self.socket.event("timer.finished", {"entity_id": TEST_TIMER})
        await asyncio.sleep(0)
        self.sink.timer_finished.assert_called_once_with(TEST_TIMER)
        self.sink.command.assert_not_called()
        self.sink.update.assert_not_called()

    async def test_only_mini_timer_in_state_snapshots_and_deltas(self):
        task, req = await self.begin(self.link.refresh())
        active = row(5, "active", TEST_TIMER)
        self.socket.reply(req["id"], [row(1, "playing"), active, row(5, "idle", "timer.other")])
        self.assertTrue(await task)
        self.sink.update.assert_called_once_with(TEST_TIMER, active, STAMP + 5)
        self.socket.change(row(6, "idle", "timer.other"))
        self.socket.change(row(6, "idle", TEST_TIMER))
        await asyncio.sleep(0)
        self.assertEqual(self.sink.update.call_count, 2)
        self.sink.update.assert_called_with(TEST_TIMER, row(6, "idle", TEST_TIMER), STAMP+10)

    async def test_registry_reassignment_aborts(self):
        for changed in (False, True):
            task, req = await self.begin(self.link.identity(PLAYER, "media_player.test", ("ma", "uuid")))
            self.assertEqual(req["type"], "config/entity_registry/get")
            self.socket.reply(req["id"], dict(entity_id=PLAYER, platform="music_assistant", unique_id="ma"))
            await asyncio.sleep(.01)
            self.socket.reply(self.socket.sent[-1]["id"], dict(entity_id="media_player.test", platform="cast",
                                                              unique_id="other" if changed else "uuid"))
            self.assertEqual(await task, not changed)

    async def test_one_alias_one_source_one_echo(self):
        self.assertFalse(await self.link.play("media_player.third"))
        task, req = await self.begin(self.link.play(PLAYER))
        self.assertFalse(await self.link.play(OTHER))
        data = req["service_data"]
        self.assertEqual(req["type"], "call_service")
        self.assertEqual(req["service"], "play_media")
        self.assertEqual(req["domain"], "media_player")
        self.assertEqual(data["entity_id"], PLAYER)
        self.assertEqual(data["media_content_id"], SOURCE)
        self.assertEqual(set(data), {"entity_id", "media_content_type", "media_content_id", "extra"})
        self.socket.event("call_service", req, user="another")
        for diff in ({"entity_id": OTHER}, {"media_content_id": "unrelated"}, {"extra": {}}):
            self.socket.event("call_service", dict(req, service_data=data | diff))
        self.socket.event("call_service", req)
        self.socket.event("call_service", req)
        self.socket.reply(req["id"])
        self.assertTrue(await task)
        self.assertEqual([c.args[2] for c in self.sink.command.call_args_list],
                         [False, False, False, False, True, False])

    async def test_commands_including_broad_and_group_targets(self):
        for domain, data in [("light", {}), ("music_assistant", {"entity_id": OTHER}),
                             ("media_player", {"entity_id": [PLAYER], "group_members": [OTHER]}),
                             ("media_player", {"entity_id": OTHER, "area_id": "test"}),
                             ("media_player", {"entity_id": "all"})]:
            self.socket.event("call_service", {"domain": domain, "service": "media_stop",
                                               "service_data": data})
        task, req = await self.begin(self.link.refresh())
        self.socket.reply(req["id"], [])
        self.assertTrue(await task)
        self.assertEqual([c.args[1] for c in self.sink.command.call_args_list],
                         [{OTHER}, {PLAYER, OTHER}, set(), set()])
        self.sink.update.assert_called_once()
        self.assertIsNone(self.sink.update.call_args.args[1])

    async def test_refusal_timeout_and_late_reply(self):
        task, req = await self.begin(self.link.play(PLAYER))
        self.socket.reply(req["id"], success=False)
        self.assertFalse(await task)
        with patch.object(ha_link, "PLAY_TIMEOUT", .01):
            self.assertIsNone(await self.link.play(PLAYER))
        req = self.socket.sent[-1]
        self.socket.event("call_service", req)
        self.socket.reply(req["id"])
        await asyncio.sleep(0)
        self.sink.command.assert_called_once_with("play_media", {PLAYER}, False, STAMP + 10)
        self.assertEqual(sum(m["type"] == "call_service" for m in self.socket.sent), 2)
        self.assertFalse(self.link.pending)

    async def test_loss_invalidates_calls_and_cannot_replay(self):
        play, _ = await self.begin(self.link.play(PLAYER))
        refresh, _ = await self.begin(self.link.refresh())
        self.socket.incoming(ConnectionError("sensitive URL"))
        self.assertIsNone(await play)
        self.assertFalse(await refresh)
        self.sink.offline.assert_called_once()
        self.assertFalse(await self.link.play(PLAYER))
        self.assertFalse(await self.link.refresh())
        self.assertEqual(sum(m["type"] == "call_service" for m in self.socket.sent), 1)


class ReportsTest(unittest.IsolatedAsyncioTestCase):
    """The actual HA reader, shared channel and player."""

    def pair(self):
        reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
        browser, observer = Channel(reader.detach()), Channel(writer.detach())
        self.addCleanup(browser.socket.close)
        self.addCleanup(observer.socket.close)
        return browser, Reports(observer.send)

    async def test_report_burst_while_browser_is_busy(self):
        browser, reports = self.pair()
        lock, captured, drained = asyncio.Lock(), asyncio.Event(), asyncio.Event()
        states = ["paused", "playing"] * 50
        delivered = []

        def capture(message):
            captured.set()
            return True

        async def deliver(message):
            async with lock:
                delivered.append(message["state"])
                if len(delivered) == len(states):
                    drained.set()

        books = Mock(capture_speaker=capture, speaker_event=deliver)
        listener = asyncio.create_task(listen(browser, books, Mock()))
        try:
            async with lock:
                for i, state in enumerate(states):
                    captured.clear()
                    reports.send(PLAYER, states[i-1], state, time.time())
                    await asyncio.wait_for(captured.wait(), 1)
            await asyncio.wait_for(drained.wait(), 1)
            self.assertEqual(delivered, states)
            self.assertFalse(listener.done())
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_listener_reports_only_the_exception_type(self):
        browser, reports = self.pair()
        books = Mock()
        books.capture_speaker.side_effect = ValueError("private book details")
        reports.send(PLAYER, "paused", "playing", time.time())
        with redirect_stdout(StringIO()) as log, self.assertRaises(ExceptionGroup):
            await asyncio.wait_for(listen(browser, books, Mock()), 1)
        self.assertIn("speaker listener failed (ValueError)", log.getvalue())
        self.assertNotIn("private book details", log.getvalue())

    async def test_one_missed_heartbeat_keeps_session_two_disconnect(self):
        ws = Socket()
        client, sink, reports = Mock(), Mock(), Mock(active={PLAYER})
        client.ws_connect.return_value = ws
        send = ws.send_json
        retry = asyncio.Event()

        async def respond(message):
            heartbeat = message["type"] == "get_states" and ws.ready.is_set()
            await send(message)
            if heartbeat and not retry.is_set():
                requests = [m for m in ws.sent if m["type"] == "get_states"]
                if len(requests) == 3:  # Initial, missed, retry.
                    ws.reply(requests[1]["id"], [row(3, "paused")])  # late
                    ws.reply(message["id"], [row(2, "playing")])
                    retry.set()

        ws.send_json = respond
        with patch.object(ha_link, "REPORT_INTERVAL", .01), patch.object(ha_link, "REPORT_TIMEOUT", .04):
            task = asyncio.create_task(ha_link._connect(client, "test-only", sink, reports))
            try:
                await asyncio.wait_for(retry.wait(), 2)
                sink.offline.assert_not_called()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(task, 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        sink.offline.assert_called_once()
        self.assertEqual(reports.snapshot.call_count, 2)
        self.assertEqual(sum(m["type"] == "get_states" for m in ws.sent), 5)
        self.assertEqual([call.args[1]["state"] for call in sink.update.call_args_list], ["playing"])
        self.assertFalse(any(m["type"] == "call_service" for m in ws.sent))

    async def test_heartbeat_and_real_edges(self):
        browser, reports = self.pair()
        speaker = SpeakerLink()
        speaker.bind(PLAYER)
        messages, commands = [], []

        async def receive(data):
            self.assertEqual(set(data), {"at", "player", "before", "state"})
            messages.append(data)
            if action := speaker.accept(data):
                commands.append(action)
                if action == "pause":
                    speaker.held = True

        listener = asyncio.create_task(listen(browser, Mock(speaker_event=receive), Mock()))
        client = Mock()
        ws = Socket()
        client.ws_connect.return_value = ws
        linked = asyncio.Event()
        sink = Mock()
        sink.online.side_effect = lambda *_: linked.set()
        task = asyncio.create_task(ha_link._connect(client, "test-only", sink, reports))

        async def flush(count):
            async with asyncio.timeout(1):
                while len(messages) < count:
                    await asyncio.sleep(.001)

        def change(state, player=PLAYER, **attrs):
            nonlocal tick
            tick += 1
            previous = last.get(player)
            new = row(tick, state, player)
            new["attributes"].update(source="Biblo GO!", media_title="private")
            new["attributes"].update(attrs)
            last[player] = new
            ws.event("state_changed", {"entity_id":player,"old_state":previous,"new_state":new},
                     at=time.time() - STAMP)

        last, tick = {}, 3
        try:
            await asyncio.wait_for(linked.wait(), 1)
            change("playing")
            await flush(1)
            change("paused", OTHER)
            change("paused")
            await flush(3)
            self.assertEqual(commands, ["pause"])
            change("buffering", media_content_id=None)
            change("playing")
            await flush(5)
            self.assertEqual(commands, ["pause","resume"])
            link = sink.online.call_args.args[0]
            before = speaker.confirmed
            refresh = asyncio.create_task(link.refresh())
            await asyncio.sleep(0)
            ws.reply(ws.sent[-1]["id"], list(last.values()))
            self.assertTrue(await refresh)
            await flush(7)
            self.assertGreater(speaker.confirmed, before)
            self.assertEqual(messages[5]["before"], "snapshot")
            for count, content in ((9, None), (11, "other")):
                change("playing", media_content_id=content)
                change("playing")
                await flush(count)
                self.assertEqual(messages[count-2]["state"], "away")
            self.assertEqual(commands, ["pause", "resume", "detach"])
            self.assertIsNone(speaker.player)
            self.assertNotIn("private", str(messages))
            self.assertFalse(any(m["type"]=="call_service" for m in ws.sent))
        finally:
            task.cancel()
            listener.cancel()
            await asyncio.gather(task, listener, return_exceptions=True)

    async def test_only_uninterrupted_buffering_can_finish_a_resume(self):
        browser, reports = self.pair()
        speaker = SpeakerLink()
        buffering = row(1, "buffering")
        buffering["attributes"]["source"] = "Biblo GO!"

        for reconnect in (False, True):
            speaker.bind(PLAYER)
            speaker.held = True
            # The bind and first transition can share a clock tick on CI.
            speaker.last -= 2
            reports.send(PLAYER, "paused", "buffering", speaker.last + 1)
            reports.snapshot({PLAYER: buffering}, initial=reconnect)
            reports.send(PLAYER, "buffering", "playing", time.time())
            events = []
            while True:
                try:
                    events.append(speaker.accept(unpack(browser.socket.recv(1024))[2]))
                except BlockingIOError:
                    break
            self.assertEqual(events[-1], None if reconnect else "resume")
            self.assertEqual(speaker.held, reconnect)

    async def test_snapshot_does_not_resume_or_accept_a_group(self):
        browser, reports = self.pair()
        playing = row(10, "playing")
        playing["attributes"].update(source="Biblo GO!")
        speaker = SpeakerLink()
        speaker.bind(PLAYER)
        speaker.held = True
        reports.snapshot({PLAYER:playing})
        self.assertIsNone(speaker.accept(unpack(browser.socket.recv(1024))[2]))
        self.assertTrue(speaker.held)
        playing["attributes"]["group_members"] = [PLAYER, OTHER]
        reports.snapshot({PLAYER:playing})
        self.assertEqual(speaker.accept(unpack(browser.socket.recv(1024))[2]), "detach")
        self.assertFalse(reports.active)


class WatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_active_speaker_caps_backoff(self):
        with patch.object(ha_link, "_connect", side_effect=[OSError()] * 6 + [ha_link.AccessDenied()]), \
                patch.object(ha_link.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                redirect_stdout(StringIO()):
            await ha_link.watch("test-only", Mock(), Mock(active={PLAYER}))
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 2, 4, 5, 5, 5])

    async def test_backoff_then_denial_ends_loop_without_sensitive_log(self):
        socket = Socket()
        socket.incoming({"type": "auth_invalid", "message": "secret"})
        client = Mock()
        client.ws_connect.side_effect = [OSError("secret"), OSError("secret"), socket]
        output = StringIO()
        with patch.object(ha_link.aiohttp, "ClientSession") as session, \
                patch.object(ha_link.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                redirect_stdout(output):
            session.return_value.__aenter__.return_value = client
            await ha_link.watch("secret", Mock(), Mock(active=set()))
        self.assertNotIn("secret", output.getvalue())
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 2])

    async def test_subscription_denial_does_not_retry(self):
        socket = Socket()
        send = socket.send_json

        async def reject(msg):
            if msg["type"] == "subscribe_events":
                socket.incoming({"id": msg["id"], "type": "result", "success": False,
                                 "error": {"code": "unauthorized"}})
            else:
                await send(msg)

        socket.send_json = reject
        client = Mock()
        client.ws_connect.return_value = socket
        with self.assertRaises(ha_link.AccessDenied):
            await ha_link._connect(client, "secret", Mock(), Mock())


if __name__ == "__main__":
    unittest.main()
