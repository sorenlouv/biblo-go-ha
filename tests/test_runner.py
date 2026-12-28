"""Simulate PID 1 on macOS too. No child processes, credentials or device calls."""
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import time
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
import runner
from settings import PLAYERS
from channel import Channel, MAX_PACKET, book_title, unpack

OPTIONS = json.loads(Path(__file__).with_name("options.json").read_text())
KEY = "a"*24


class Isolation(unittest.IsolatedAsyncioTestCase):
    async def test_only_observer_inherits_ha_authority(self):
        launches = []
        stops = []

        async def spawn(*args, **kwargs):
            launches.append((args, kwargs))
            fd, = kwargs["pass_fds"]
            self.assertEqual(str(fd), kwargs["env"]["GUARD_FD"])
            os.fstat(fd)
            closed = asyncio.Event()
            child = Mock(returncode=None, terminate=closed.set, wait=closed.wait)
            if args[-1].endswith("main.py"):
                stops[0]()
            return child

        pair = socket.socketpair(type=socket.SOCK_DGRAM)
        loop = asyncio.get_running_loop()
        with (patch.object(socket, "socketpair", return_value=pair),
              patch.object(loop, "add_signal_handler", side_effect=lambda sig, cb: stops.append(cb)),
              patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
              patch.dict(os.environ, {"SUPERVISOR_TOKEN":"test-only", "UNRELATED":"unrelated"})):
            await runner.run(OPTIONS)
        (monitor, opts), (browser, web) = launches
        self.assertIn("--reuid=observer", monitor)
        self.assertIn("--reuid=biblo", browser)
        self.assertEqual(opts["env"]["SUPERVISOR_TOKEN"], "test-only")
        self.assertNotIn("SUPERVISOR_TOKEN", web["env"])
        self.assertNotIn("UNRELATED", web["env"])
        self.assertNotIn("DISPLAY", web["env"])
        self.assertNotIn("LOGIN_FD", web["env"])
        self.assertNotIn("LOGIN_FD", opts["env"])
        self.assertNotIn("test-only", str(browser))
        self.assertNotIn("test-only", str(monitor))
        self.assertEqual(web["stdin"], asyncio.subprocess.DEVNULL)
        shared = {k: OPTIONS[k] for k in ("ma_origin", "source", "speakers")}
        self.assertEqual(json.loads(opts["env"]["BIBLO_CONFIG"]), shared)
        self.assertEqual(json.loads(web["env"]["BIBLO_CONFIG"]),
                         dict(shared, users=OPTIONS["users"], go_host=OPTIONS["go_host"]))
        self.assertEqual(opts["stdin"], asyncio.subprocess.DEVNULL)
        self.assertNotEqual(opts["pass_fds"], web["pass_fds"])
        self.assertTrue(all(sock.fileno() < 0 for sock in pair))

    async def test_monitor_failure_stops_app_with_actionable_error(self):
        for spawn_error in (False, True):
            with self.subTest(spawn_error=spawn_error):
                closed = asyncio.Event()
                player = Mock(returncode=None, terminate=Mock(side_effect=closed.set), wait=closed.wait)

                async def spawn(*args, **kwargs):
                    if args[-1].endswith("guard.py"):
                        if spawn_error:
                            raise OSError("sensitive details")
                        exited = asyncio.Event()
                        exited.set()
                        return Mock(returncode=1, wait=exited.wait)
                    self.assertEqual(kwargs["stdin"], asyncio.subprocess.DEVNULL)
                    return player

                pair = socket.socketpair(type=socket.SOCK_DGRAM)
                loop = asyncio.get_running_loop()
                with (patch.object(socket, "socketpair", return_value=pair),
                      patch.object(loop, "add_signal_handler"),
                      patch.object(asyncio, "create_subprocess_exec", side_effect=spawn) as launch,
                      patch.dict(os.environ, {"SUPERVISOR_TOKEN":"test-only"}),
                      self.assertRaisesRegex(SystemExit, "speaker monitor") as error):
                    async with asyncio.timeout(1):
                        await runner.run(OPTIONS)
                self.assertIn("restart", str(error.exception).lower())
                self.assertNotIn("sensitive", str(error.exception))
                self.assertTrue(all(sock.fileno() < 0 for sock in pair))
                if spawn_error:
                    launch.assert_awaited_once()
                else:
                    player.terminate.assert_called_once()

    async def test_ha_denial_ends_observation_and_signals_eof(self):
        # No HA or Cast dependencies needed for this process-lifecycle test.
        reader, peer = socket.socketpair()
        self.addCleanup(peer.close)
        observing = asyncio.Event()
        stopped = asyncio.Event()

        async def watch_cast(report, devices):
            observing.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def denied(token, sink, reports):
            await observing.wait()
            # ha_link.watch returns permanently when access is denied.

        env = {"SUPERVISOR_TOKEN":"test-only", "GUARD_FD":str(reader.detach())}
        mocks = {"ha_link":Mock(watch=denied), "cast_watch":Mock(watch=watch_cast), "recovery":Mock()}
        with patch.dict(sys.modules, mocks), patch.dict(os.environ, env):
            sys.modules.pop("guard", None)
            import guard
            await asyncio.wait_for(guard.run(), 1)
            self.assertTrue(stopped.is_set())
            mocks["recovery"].Guard.return_value.offline.assert_called_once()
            peer.settimeout(.1)
            self.assertEqual(peer.recv(1), b"")

    async def test_failed_write_wakes_pending_read_before_close(self):
        one, peer = socket.socketpair()
        self.addCleanup(peer.close)
        channel = Channel(one.detach())
        self.addCleanup(channel.socket.close)
        consumer = Mock()
        task = asyncio.create_task(channel.read(consumer))
        await asyncio.sleep(0)
        # Fill the outgoing buffer without sending anything to the reader.
        channel.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        for _ in range(10000):
            channel.send("check", KEY)
            if channel.broken:
                break
        self.assertTrue(channel.broken)
        self.assertGreaterEqual(channel.socket.fileno(), 0)
        await asyncio.wait_for(task, 1)
        self.assertEqual(channel.socket.fileno(), -1)
        consumer.assert_not_called()

    def test_pacing_hint_can_drop_on_full_socket_without_losing_later_sessions(self):
        one, peer = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(peer.close)
        channel = Channel(one.detach(), hints=True)
        self.addCleanup(channel.socket.close)
        with patch.object(channel, "socket") as full:
            full.send.side_effect = BlockingIOError()
            channel.send("hold_pcm", KEY)
        self.assertFalse(channel.broken)
        peer.settimeout(.1)
        for verb in ("begin_pcm", "hold_pcm", "hold_mp3", "flow_pcm", "end_pcm", "lead_pcm"):
            value = time.monotonic() if verb == "lead_pcm" else ""
            channel.send(verb, KEY, value)
            self.assertEqual(unpack(peer.recv(256)), (verb, KEY, value))
        for invalid in ("", True, time.monotonic()+10, -1):
            channel.send("lead_pcm", KEY, invalid)
            self.assertEqual(unpack(peer.recv(256)), ("cancel", KEY, ""))

    def test_bound_and_validate_display_text_without_affecting_recovery(self):
        one, peer = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(peer.close)
        channel = Channel(one.detach())
        self.addCleanup(channel.socket.close)
        peer.settimeout(.1)
        self.assertEqual(book_title("  Øen:\n en  fortælling "), "Øen: en fortælling")
        for raw in ("   ", "a\x00", "http://example.org/", None, {"id":"private"}):
            self.assertEqual(book_title(raw), "")
        title = book_title("🌙" * 300)
        self.assertTrue(title.endswith("…"))
        channel.send("title", KEY, [title, 0, None])
        payload = peer.recv(MAX_PACKET + 1)
        self.assertLessEqual(len(payload), MAX_PACKET)
        self.assertEqual(unpack(payload), ("title", KEY, [title, 0, None]))
        point = [298, 5510, time.monotonic(), "e"*24]
        channel.send("title", KEY, [title, time.time()+60, point])
        packet = peer.recv(MAX_PACKET+1)
        self.assertLessEqual(len(packet), MAX_PACKET)
        self.assertEqual(unpack(packet)[2][2], point)
        for index, bad in [(0, True), (0, -1), (0, 5511), (1, float("inf")), (1, 0),
                           (2, time.monotonic()+3), (3, "url"), (3, {})]:
            invalid = point.copy()
            invalid[index] = bad
            channel.send("title", KEY, [title, 0, invalid])
            self.assertIsNone(unpack(peer.recv(MAX_PACKET)))
        with patch.object(channel, "socket") as full:
            full.send.side_effect = BlockingIOError()
            channel.send("title", KEY, [title, 0, None])
        channel.send("cancel", KEY)
        self.assertEqual(unpack(peer.recv(MAX_PACKET)), ("cancel", KEY, ""))
        for invalid in (["x"*201, 0, None], ["bog", -1, None], ["bog", True, None], ["bog", float("inf"), None],
                        ["a\nb", 0, None], ["", 0, None], [1, 0, None], ["bog", 0], ["bog"], {}):
            self.assertIsNone(unpack(json.dumps([time.monotonic(), "title", KEY, invalid])))
        self.assertIsNone(unpack(json.dumps([time.monotonic()-2, "title", KEY, ["bog", 0, None]])))

    def test_only_fresh_speaker_reports_for_configured_outputs_reach_the_player(self):
        stamp, player, at = time.monotonic(), PLAYERS[0], time.time()
        report = ["paused", "playing", at]
        valid = json.dumps([stamp, "speaker", player, report])
        self.assertEqual(unpack(valid), ("speaker", player, dict(player=player, before="paused", state="playing", at=at)))
        for key, value in (("other", report), (player, {}), (player, report[:2]),
                           (player, ["paused", "playing", at-11]), (player, ["snapshot", "unknown", at]),
                           (player, ["unexpected", "playing", at]), (player, ["paused", "playing", True])):
            self.assertIsNone(unpack(json.dumps([stamp, "speaker", key, value])))
        self.assertIsNone(unpack(json.dumps([stamp-12, "speaker", player, report])))

    def test_bad_input_never_authorizes_a_command(self):
        for payload in (b"invalid", b"\xff", b"[]", b"null", b"[1,2,3]", b"{}", b"[0,1,{},2]"):
            self.assertIsNone(unpack(payload))
        at = time.monotonic()
        for verb, value in (("held",float("inf")), ("held", True), ("held", "secret"), ("held",-1),
                            ("delay", -1), ("delay", True), ("delay", float("nan")), ("output", "invalid"),
                            ("resume", ""), ("resume", -1), ("arm", "foreign"), ("arm", []), ("resume", {}), ({}, ""), ("unknown", "")):
            frame = json.dumps([at, verb, KEY, value]).encode()
            self.assertEqual(unpack(frame), ("cancel", KEY, ""))
        for verb, value in (("output", "a" * 24), ("delay", 23.1), ("waiting", ""), ("unmeasured", ""),
                            ("arm", PLAYERS[0]), ("resume", 0), ("resume", 1234.), ("held", 0), ("held", time.time()+30), ("committed","")):
            frame = json.dumps([at, verb, KEY, value]).encode()
            self.assertEqual(unpack(frame), (verb, KEY, value))

    async def test_stale_pipe_message_can_only_cancel(self):
        one, two = socket.socketpair(type=socket.SOCK_DGRAM)
        a,b = Channel(one.detach()), Channel(two.detach())
        for channel in (a,b):
            self.addCleanup(channel.socket.close)
            self.assertFalse(channel.socket.get_inheritable())
        delivered = asyncio.Future()
        a.socket.send(json.dumps([time.monotonic()-2, "resume", KEY, ""]).encode())
        consumer = asyncio.create_task(b.read(lambda *args: delivered.set_result(args)))
        self.assertEqual(await asyncio.wait_for(delivered, 1), ("cancel",KEY,""))
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
