"""Private, bounded, ordered messages over an inherited Unix socket pair."""
import asyncio
from contextlib import suppress
import json
import math
import re
import socket
import sys
import time

from settings import PLAYERS
from speaker_sync import STATES

PACING = {"begin_pcm", "hold_pcm", "hold_mp3", "flow_pcm", "end_pcm", "lead_pcm"}
SIGNALS = {"check", "checked", "seek", "seeked", "done", "committed", "cancel", "error",
           "outage", "stall", "stalled", "defer", "cleared", "matched", "unmatched", "proceed", "listening",
           "started", "skip", "waiting", "unmeasured"} | (PACING - {"lead_pcm"})
MAX_PACKET = 1024  # One bounded UTF-8 catalogue title, timing and framing.
TITLE_LIMIT = 200
# Both processes must allow the same bounded time for a slow Cast start.
READY_TIMEOUT = 18
RECOVERY_TIMEOUT = 45
# A Nest rejoining the Wi-Fi took 41-51 s before HA showed it idle again.
OUTAGE_LIMIT = 90
STALL_SECONDS = 8


def book_title(title):
    """Reduce a book title to bounded display text. Never send a book object."""
    if not isinstance(title, str):
        return ""
    text = " ".join(title.split())
    if not text.isprintable() or "://" in text:
        return ""
    return text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1].rstrip() + "…"


def valid_section(value, stamp):
    """Book position and length, on the clock of one specific audio feed."""
    if not isinstance(value, list) or len(value) != 4:
        return False
    position, duration, wire, feed = value
    return (all(type(v) in (float, int) for v in (position, duration, wire))
            and 0 <= position < duration <= sys.float_info.max and 0 <= wire <= stamp + 1
            and isinstance(feed, str) and re.fullmatch("[0-9a-f]{24}", feed) is not None)


def unpack(packet):
    """Reject unaddressable input. Corrupt or late session messages can only cancel."""
    try:
        data = json.loads(packet)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, list) or len(data) != 4:
        return None
    stamp, verb, key, value = data
    ttl = 10 if verb == "speaker" else 1
    fresh = type(stamp) in (float, int) and 0 <= stamp <= time.monotonic() <= stamp + ttl
    if verb == "speaker":
        if (fresh and key in PLAYERS and isinstance(value, list) and len(value) == 3
                and value[0] in (*STATES, "snapshot") and value[1] in STATES
                and type(value[2]) in (int, float) and time.time() - 10 <= value[2] <= time.time() + 2):
            return verb, key, dict(player=key, before=value[0], state=value[1], at=value[2])
        return None
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{24}", key):
        return None
    if verb == "title":
        # A late or invalid display hint must not even cancel recovery.
        if (fresh and isinstance(value, list) and len(value) == 3
                and (value[2] is None or valid_section(value[2], stamp))
                and value[0] and book_title(value[0]) == value[0]
                and type(value[1]) in (float, int) and 0 <= value[1] < math.inf):
            return verb, key, value
        return None
    if (fresh and isinstance(verb, str) and (
                (verb in SIGNALS and value == "") or
                (verb == "lead_pcm" and type(value) in (float, int) and 0 <= value <= stamp) or
                (verb in ("paused", "playing", "output") and isinstance(value, str)
                 and re.fullmatch("[0-9a-f]{24}", value)) or
                (verb == "arm" and value in PLAYERS) or
                (verb in ("held", "resume", "delay", "stage", "staging") and type(value) in (float, int) and 0 <= value < math.inf))):
        return verb, key, value
    return "cancel", key, ""


class Channel:
    def __init__(self, fd, *, hints=False):
        self.socket = socket.socket(fileno=fd)
        self.hints = hints
        self.socket.setblocking(False)
        self.socket.set_inheritable(False)
        self.broken = False

    def send(self, verb, key, value=""):
        if self.broken:
            return
        payload = json.dumps([time.monotonic(), verb, key, value], ensure_ascii=False).encode()
        # Never replay a failed send or close a descriptor still in the selector.
        try:
            self.socket.send(payload)
        except OSError as error:
            if (self.hints or verb == "title") and isinstance(error, BlockingIOError):
                # Pacing hints and display text can be dropped. Never do
                # this for control messages on the recovery socket.
                return
            self.broken = True
            with suppress(OSError):
                self.socket.shutdown(socket.SHUT_RDWR)

    async def read(self, receive):
        loop = asyncio.get_running_loop()
        try:
            while not self.broken:
                packet = await loop.sock_recv(self.socket, MAX_PACKET + 1)
                if self.broken or not packet:
                    break
                if len(packet) <= MAX_PACKET and (message := unpack(packet)):
                    receive(*message)
        finally:
            self.broken = True
            self.socket.close()
