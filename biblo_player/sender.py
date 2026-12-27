#!/usr/bin/env python3
"""Send the private Biblo sink to Music Assistant. Run with python3 sender.py."""

import ipaddress
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time

from channel import MAX_PACKET, unpack


# VB-Audio's VBAN Protocol, revision 13, pp. 6–10. One packet holds 256
# stereo frames (5.8 ms). Keep the live source open before anyone presses play.
FRAMES = 256
RATE = 44100
PCM = struct.Struct(f"<{FRAMES * 2}h")
ZERO = bytes(PCM.size)
HEARTBEAT = bytes(4)
# MP3 output requires whole encoded frames. Supply 128 stereo frames
# per beat to keep the encoder producing data throughout a pause.
MP3_BEAT = bytes(4 * 128)
# Stay inside MA 2.11.2's 500 ms initial PCM allowance. Spread the
# 372 ms reserve over eight capture ticks, well below its input queue size.
RESERVE = 64
WINDOW = .35


class Pacer:
    """Hints can change only digital silence. Never hold or replay a word."""

    def __init__(self):
        self.feed = None
        self.beat = HEARTBEAT
        self.offset = self.reserve = 0
        self.until = self.expires = self.next_beat = 0

    def receive(self, control, now):
        for _ in range(8):
            try:
                packet = control.recv(MAX_PACKET + 1)
            except BlockingIOError:
                break
            except OSError:
                self.until = self.reserve = 0
                break
            message = unpack(packet) if 0 < len(packet) <= MAX_PACKET else None
            if not message:
                continue
            verb, key, value = message
            if verb in ("begin_pcm", "lead_pcm") and key != self.feed:
                self.feed, self.offset = key, 0
                self.until = self.reserve = 0
                if verb == "lead_pcm" and 0 <= now - value < WINDOW:
                    self.expires = now + .08
                    self.reserve = RESERVE
                elif verb == "lead_pcm":
                    print("GO! startup reserve window missed.", file=sys.stderr)
            elif key == self.feed and verb in ("hold_pcm", "hold_mp3"):
                self.beat = MP3_BEAT if verb == "hold_mp3" else HEARTBEAT
                if now >= self.until:
                    self.next_beat = 0
                self.until = now + 1.5
                self.reserve = 0
            elif key == self.feed and verb in ("flow_pcm", "end_pcm", "cancel"):
                self.until = self.reserve = 0
                if verb != "flow_pcm":
                    self.feed, self.offset = None, 0

    def frames(self, pcm, now):
        if pcm != ZERO or now >= self.expires:
            self.reserve = 0
        if self.reserve:
            self.reserve -= 8
            for _ in range(8):
                yield ZERO
            if not self.reserve:
                print("GO! startup reserve sent.", file=sys.stderr)
        if now < self.until and pcm == ZERO:
            # MA fills gaps >=300 ms with realtime silence.
            if now >= self.next_beat:
                if not self.next_beat:
                    print("GO! pause heartbeat started.", file=sys.stderr)
                self.next_beat = now + .09
                yield self.beat
        else:
            yield pcm


def header(name):
    if not name.isascii() or not name.isalnum() or len(name) > 16:
        raise ValueError("VBAN_STREAM must be 1–16 ASCII letters or digits")
    # 16 = 44.1 kHz, sample and channel counts start at zero, 1 = S16LE.
    return struct.pack("<4sBBBB16s", b"VBAN", 16, FRAMES - 1, 1, 1, name.encode())


def blocks(pipe):
    """Read exactly one packet at a time, even across short pipe reads."""
    data = bytearray()
    while select.select([pipe], [], [], 10)[0]:
        chunk = os.read(pipe.fileno(), PCM.size - len(data))
        if not chunk:
            return
        data.extend(chunk)
        if len(data) == PCM.size:
            yield bytes(data)
            data.clear()
    raise TimeoutError("PulseAudio monitor stalled")


def relay(source, udp, address, prefix, status, control=None):
    packets = dropped = peak = sequence = 0
    pacer = Pacer()
    headers = {n: prefix[:5] + bytes([n // 4 - 1]) + prefix[6:]
               for n in (len(HEARTBEAT), len(MP3_BEAT), PCM.size)}
    last_signal_at = None
    next_report = 0
    mode = None
    for pcm in source:
        now = time.monotonic()
        if control is not None:
            pacer.receive(control, now)
        sent = 0
        for block in pacer.frames(pcm, now):
            head = headers[len(block)]
            packet = head + struct.pack("<I", sequence & 0xFFFFFFFF) + block
            sequence += 1
            try:
                udp.sendto(packet, address)
                packets += 1
                sent += len(block) // 4
            except OSError:
                # Drop rather than queue or retransmit stale audio.
                dropped += 1
        if pacer.feed:
            pacer.offset += sent - FRAMES
        level = max(map(abs, PCM.unpack(pcm)))
        peak = max(peak, level)
        if level > 64:  # Ignore silence and low-level resampling noise.
            last_signal_at = time.time()
        current = pacer.feed, bool(pacer.reserve), now < pacer.until
        if now >= next_report or current != mode:
            mode = current
            report = dict(updated_at=time.time(), packets=packets, dropped=dropped,
                          peak=peak, last_signal_at=last_signal_at)
            if control is not None:
                # None is intentionally different from a legacy, continuously
                # paced sender. A monitor restart lost its offset history.
                report.update(feed=pacer.feed, offset=pacer.offset / RATE)
            tmp = status.with_suffix(".tmp")
            tmp.write_text(json.dumps(report))
            tmp.replace(status)
            next_report, peak = now + (.15 if control is not None else 1), 0


def main():
    host = ipaddress.IPv4Address(os.environ.get("VBAN_HOST", "127.0.0.1"))
    port = int(os.environ.get("VBAN_PORT", "6980"))
    if not host.is_private or host.is_unspecified or not 1 <= port <= 65535:
        raise ValueError("Expected a local Music Assistant IPv4 address and UDP port")
    prefix = header(os.environ.get("VBAN_STREAM", "Biblo"))
    status = Path(os.environ.get("VBAN_STATUS", "/tmp/signal.json"))
    server = os.environ.get("PULSE_SERVER", "")
    if not server.startswith(("unix:/", "/")) or len(server.split()) != 1:
        raise ValueError("Set PULSE_SERVER to the private PulseAudio socket")
    command = ["parec", f"--server={server}", "--device=biblo.monitor", "--raw",
               "--rate=44100", "--format=s16le", "--channels=2", "--latency-msec=10"]
    control = None
    if sys.argv[1:] == ["--control"]:
        control = socket.socket(fileno=0)
        control.setblocking(False)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.setblocking(False)
        while True:
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as capture:
                try:
                    relay(blocks(capture.stdout), udp, (str(host), port), prefix, status, control)
                except TimeoutError:
                    pass
                finally:
                    capture.kill()
            print("Biblo monitor disconnected, retrying in 2 s", file=sys.stderr)
            time.sleep(2)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        main()
    except KeyboardInterrupt:
        pass
