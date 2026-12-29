"""Synthetic PCM only. Run python3 -m unittest discover -s tests."""

import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
import sender
from channel import Channel


class SenderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.status = Path(temp.name) / "signal.json"
        self.control = Mock()
        self.control.recv.side_effect = BlockingIOError

    def run_stream(self, steps):
        tx, rx = socket.socketpair(type=socket.SOCK_DGRAM)
        sender_pipe = Channel(tx.detach())
        self.addCleanup(sender_pipe.socket.close)
        self.addCleanup(rx.close)
        rx.setblocking(False)
        udp = Mock()
        seen = []

        def capture():
            for i, (commands, block) in enumerate(steps):
                clock.return_value = 10 + i * sender.FRAMES / sender.RATE
                for command in commands:
                    sender_pipe.send(*command)
                yield block
                seen.append(json.loads(self.status.read_text()))

        with patch("time.monotonic") as clock, patch("sys.stderr"):
            sender.relay(capture(), udp, ("127.0.0.1", 6980), self.status, rx)
        blocks = []
        for i, call in enumerate(udp.sendto.call_args_list):
            packet = call.args[0]
            self.assertEqual(int.from_bytes(packet[24:28], "little"), i)
            self.assertEqual(len(packet), 28 + (packet[5] + 1) * 4)
            blocks.append(packet[28:])
        return blocks, seen

    def test_one_bounded_reserve_only_on_fresh_silence(self):
        lead = ("lead_pcm", "a"*24, 10)
        quiet = ([], sender.ZERO)
        word = b"\x01" + bytes(1023)
        blocks, seen = self.run_stream([([lead], sender.ZERO)] * 10 + [([], word)] + [quiet]*20)
        self.assertEqual(len(blocks), 31 + sender.RESERVE)
        self.assertEqual(blocks.index(word), 10 + sender.RESERVE)
        self.assertAlmostEqual(seen[-1]["offset"], sender.RESERVE*256/44100)
        for command, block in ((lead, word), (("lead_pcm", "a"*24, 9.5), sender.ZERO),
                               (("begin_pcm", "a"*24), sender.ZERO)):
            blocks, _ = self.run_stream([([command], block)] + [quiet]*10)
            self.assertEqual(blocks, [block] + [sender.ZERO]*10)

    def test_ten_second_pause_with_quiet_audio_and_contiguous_sequence(self):
        key = "a"*24
        begin = ("begin_pcm", key)
        hold = ("hold_pcm", key)
        word = b"\x01" + bytes(1023)
        pause = [([hold] if i % 86 == 0 else [], word if i == 500 else sender.ZERO)
                 for i in range(1723)]
        blocks, seen = self.run_stream([([begin], word)] + pause +
                                       [([("flow_pcm", key)], sender.ZERO), ([], word)])
        self.assertEqual([b for b in blocks if len(b) == 1024], [word, word, sender.ZERO, word])
        self.assertTrue(100 < blocks.count(sender.HEARTBEAT) < 115)
        self.assertTrue(-10 < seen[-1]["offset"] < -9.8)
        self.assertEqual(seen[-1]["dropped"], 0)

    def test_late_accepted_reserve_finishes_and_transitions_flush_the_meter(self):
        key = "a"*24
        lead = ("lead_pcm", key, 10 + sender.FRAMES/sender.RATE - sender.WINDOW + .001)
        blocks, seen = self.run_stream([([], sender.ZERO), ([lead], sender.ZERO)]
                                       + [([], sender.ZERO)] * 7
                                       + [([(cmd, key)], sender.ZERO)
                                          for cmd in ("hold_pcm", "flow_pcm", "end_pcm")])
        self.assertEqual(len(blocks), len(seen) + sender.RESERVE)
        self.assertIsNone(seen[0]["feed"])
        self.assertEqual(seen[1]["feed"], key)
        self.assertAlmostEqual(seen[8]["offset"], sender.RESERVE * 256 / 44100)
        self.assertLess(seen[9]["offset"], seen[8]["offset"])
        self.assertGreater(seen[10]["packets"], seen[9]["packets"])
        self.assertIsNone(seen[11]["feed"])

    def test_mp3_pause_supplies_encoder_without_storing_whole_pause(self):
        key = "a"*24
        pause = [([("hold_mp3", key)] if i % 86 == 0 else [], sender.ZERO) for i in range(1723)]
        blocks, seen = self.run_stream([([("begin_pcm", key)], sender.ZERO)] + pause +
                                       [([("flow_pcm", key)], sender.ZERO)])
        self.assertTrue(all(b == sender.MP3_BEAT for b in blocks[1:-1]))
        self.assertTrue(.29 < sum(map(len, blocks[1:-1])) / 176400 < .34)
        self.assertEqual(blocks[-1], sender.ZERO)
        self.assertAlmostEqual(seen[-1]["offset"], -9.69, delta=.03)

    def test_stale_hold_expiry_and_replacement(self):
        begin, hold = ("begin_pcm", "a"*24), ("hold_pcm", "a"*24)
        other = ("begin_pcm", "b"*24)
        quiet = ([], sender.ZERO)
        blocks, seen = self.run_stream([([begin, hold], sender.ZERO)] + [quiet]*300 +
                                       [([other, hold], sender.ZERO)] + [quiet]*35)
        self.assertEqual(blocks[-72:], [sender.ZERO]*72)
        self.assertEqual(seen[-1]["feed"], "b"*24)
        self.assertEqual(seen[-1]["offset"], 0)

    def test_loopback(self):
        signal = struct.pack("<hh", -32768, 123) * 256
        silent = bytes(1024)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(1)
            with patch("sender.time.monotonic", side_effect=[1, 2]):
                sender.relay([signal, silent], udp, receiver.getsockname(),
                             self.status, self.control)
            for index, pcm in enumerate((signal, silent)):
                expected = b"VBAN\x10\xff\x01\x01Biblo" + bytes(11) + index.to_bytes(4, "little")
                self.assertEqual(receiver.recv(2048), expected + pcm)
        report = json.loads(self.status.read_text())
        self.assertEqual(report["packets"], 2)
        self.assertEqual(report["dropped"], 0)
        self.assertIsNone(report["feed"])
        self.assertEqual(report["offset"], 0)
        self.assertGreater(report["last_signal_at"], 0)
        self.assertEqual(set(report), {"packets", "dropped", "last_signal_at", "updated_at", "feed", "offset"})

    def test_drop_does_not_retry_or_hold_older_audio(self):
        udp = Mock()
        udp.sendto.side_effect = [BlockingIOError(), None]
        with patch("sender.time.monotonic", side_effect=[1, 2]):
            sender.relay([bytes(1024), b"\x00\x80" * 512], udp, ("127.0.0.1", 6980),
                         self.status, self.control)
        self.assertEqual(udp.sendto.call_count, 2)
        self.assertEqual(udp.sendto.call_args.args[0][24:28], b"\x01\0\0\0")
        report = json.loads(self.status.read_text())
        self.assertEqual((report["packets"], report["dropped"]), (1, 1))

    def test_short_reads_and_truncated_final_frame(self):
        with patch("sender.select.select", return_value=([1], [], [])), \
                patch("sender.os.read", side_effect=[b"a", b"b" * 1023, b"rest", b""]):
            self.assertEqual(list(sender.blocks(Mock())), [b"a" + b"b" * 1023])

    def test_stalled_monitor(self):
        with patch("sender.select.select", return_value=([], [], [])):
            with self.assertRaises(TimeoutError):
                next(sender.blocks(Mock()))

    def test_disconnect_restarts_only_private_monitor(self):
        private = "unix:/run/biblo/pulse"
        with patch.dict("os.environ", {"PULSE_SERVER": private}, clear=True), \
                patch("sender.socket.socket") as socket_factory, \
                patch("sender.subprocess.Popen") as launch, \
                patch("sender.relay", side_effect=[TimeoutError(), KeyboardInterrupt()]) as relay, \
                patch("sender.time.sleep") as retry, patch("sender.sys.stderr"):
            with self.assertRaises(KeyboardInterrupt):
                sender.main()
            socket_factory.assert_any_call(fileno=0)
            for call in relay.call_args_list:
                self.assertEqual(call.args[2:4], (("127.0.0.1", 6980), Path("/dev/shm/signal-1.json")))
            self.assertEqual(launch.call_count, 2)
            for args in launch.call_args_list:
                command = args.args[0]
                self.assertEqual(command[0], "parec")
                self.assertIn(f"--server={private}", command)
                self.assertIn("--device=biblo.monitor", command)
            self.assertEqual(launch.return_value.__enter__.return_value.kill.call_count, 2)
            retry.assert_called_once_with(2)

    def test_requires_private_audio_socket(self):
        for server in ("", "tcp:example.org", "unix:/tmp/pulse tcp:example.org"):
            with patch.dict("os.environ", {"PULSE_SERVER": server}, clear=True):
                with self.assertRaises(ValueError):
                    sender.main()
