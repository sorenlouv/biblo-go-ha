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


def account(number, name="Alma"):
    return dict(id=number, name=f"{name} {number}", source=f"vban_receiver--Test{number}://audio_source/main")


class Child:
    """A process that ends when told to."""
    def __init__(self):
        self.returncode, self.ended = None, asyncio.Event()

    def terminate(self):
        self.returncode = -15
        self.ended.set()

    async def wait(self):
        await self.ended.wait()


class Launcher(unittest.IsolatedAsyncioTestCase):
    """The test acts as main.py on the other end of the control socket."""

    async def start(self, options):
        self.launches, self.stops = [], []
        self.fail = False
        loop = asyncio.get_running_loop()

        async def run():
            try:
                await runner.run(options)
            except SystemExit as stopped:
                return stopped.code

        async def spawn(*args, **kwargs):
            for fd in kwargs["pass_fds"]:
                os.fstat(fd)
            self.assertEqual(kwargs["stdin"], asyncio.subprocess.DEVNULL)
            if args[-1].endswith("main.py"):
                self.control = socket.socket(fileno=os.dup(int(kwargs["env"]["CONTROL_FD"])))
                self.addCleanup(self.control.close)
            elif self.fail:
                raise OSError("sensitive details")
            self.launches.append((args, kwargs, Child()))
            return self.launches[-1][2]

        for patcher in (patch.object(loop, "add_signal_handler", side_effect=lambda sig, stop: self.stops.append(stop)),
                        patch.object(socket, "SOCK_SEQPACKET", socket.SOCK_DGRAM),  # Missing on macOS.
                        patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
                        patch.dict(os.environ, {"SUPERVISOR_TOKEN":"test-only", "UNRELATED":"unrelated"})):
            self.enterContext(patcher)
        self.app = asyncio.create_task(run())
        self.addAsyncCleanup(asyncio.wait_for, self.app, 5)
        self.addCleanup(lambda: self.stops[0]())
        async with asyncio.timeout(5):
            while not self.launches:
                await asyncio.sleep(.01)

    async def ask(self, number):
        def exchange():
            self.control.sendall(bytes([number]))
            return socket.recv_fds(self.control, 1, 1)[:2]
        async with asyncio.timeout(5):
            reply, fds = await asyncio.to_thread(exchange)
        self.assertEqual(reply, bytes([number]))
        if fds:
            pipe = socket.socket(fileno=fds[0])
            self.addCleanup(pipe.close)
            pipe.settimeout(1)
            return pipe

    async def test_only_observers_inherit_ha_authority(self):
        options = dict(OPTIONS, profiles=[account(1), account(4), account(2)])
        await self.start(options)
        pipes = [await self.ask(number) for number in (1, 4)]
        self.assertTrue(all(pipes))
        (browser, web, player), *monitors = self.launches
        self.assertIn("--reuid=biblo", browser)
        for secret in ("SUPERVISOR_TOKEN", "UNRELATED", "DISPLAY", "LOGIN_FD", "GUARD_FD"):
            self.assertNotIn(secret, web["env"])
        self.assertEqual(json.loads(web["env"]["BIBLO_CONFIG"]), {k: v for k, v in options.items() if k != "setup"})
        for (args, opts, _), order in zip(monitors, ((1, 4, 2), (4, 1, 2))):
            self.assertIn("--reuid=observer", args)
            self.assertTrue(args[-1].endswith("guard.py"))
            self.assertEqual(opts["env"]["SUPERVISOR_TOKEN"], "test-only")
            self.assertEqual(opts["pass_fds"], (int(opts["env"]["GUARD_FD"]),))
            for secret in ("CONTROL_FD", "LOGIN_FD", "UNRELATED"):
                self.assertNotIn(secret, opts["env"])
            # A speaker monitor reads its own profile first.
            self.assertEqual(json.loads(opts["env"]["BIBLO_CONFIG"]),
                             dict(ma_origin=options["ma_origin"], speakers=options["speakers"],
                                  profiles=[account(number) for number in order]))
        self.assertNotIn("test-only", str([args for args, *_ in self.launches]))
        self.stops[0]()
        self.assertIsNone(await asyncio.wait_for(self.app, 5))
        self.assertTrue(all(child.returncode for *_, child in self.launches))
        self.control.settimeout(1)
        self.assertEqual(self.control.recv(1), b"")

    async def test_only_configured_profiles_get_a_monitor(self):
        await self.start(OPTIONS)
        for number in (0, 2, 255):
            self.assertIsNone(await self.ask(number))
        self.assertEqual(len(self.launches), 1)
        self.assertIsNotNone(await self.ask(1))
        self.assertEqual(len(self.launches), 2)

    async def test_new_monitor_replaces_the_earlier_one(self):
        await self.start(dict(OPTIONS, profiles=[account(1), account(2)]))
        for number in (1, 2, 1):
            self.assertIsNotNone(await self.ask(number))
        first, second, again = (child for *_, child in self.launches[1:])
        self.assertTrue(first.returncode)
        self.assertIsNone(second.returncode)
        self.assertIsNone(again.returncode)

    async def test_failed_monitor_start_leaves_the_app_running(self):
        await self.start(OPTIONS)
        self.fail = True
        with patch("builtins.print") as log:
            self.assertIsNone(await self.ask(1))
        self.assertIn("speaker monitor", str(log.mock_calls))
        self.assertNotIn("sensitive", str(log.mock_calls))
        self.fail = False
        self.assertIsNotNone(await self.ask(1))
        self.assertFalse(self.app.done())

    async def test_app_stops_with_the_player(self):
        await self.start(OPTIONS)
        await self.ask(1)
        self.launches[0][2].terminate()
        self.assertEqual(await asyncio.wait_for(self.app, 5), 1)
        self.assertTrue(self.launches[1][2].returncode)


class Isolation(unittest.IsolatedAsyncioTestCase):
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
