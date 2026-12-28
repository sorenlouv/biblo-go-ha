"""One-way HA observations. Never initiate Cast or select a loan from a speaker report."""
import asyncio
import json
import math
import sys
import time

from settings import PLAYERS

STATES = ("playing", "paused", "buffering", "away")


class SpeakerLink:
    def __init__(self):
        self.bind(None)

    def bind(self, player):
        self.player = player
        self.last = time.time()
        self.confirmed = time.monotonic()
        self.held = False
        self.resuming = False

    def expired(self):
        # The observer requests a fresh state every 20 s during playback.
        return self.player and not self.held and time.monotonic() - self.confirmed > 50

    def accept(self, data):
        if not self.player or data.get("player") != self.player:
            return None
        stamp = data.get("at")
        state, before = data.get("state"), data.get("before")
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or stamp <= self.last or not -2 <= time.time() - stamp <= 10
                or state not in STATES or before not in (*STATES, "snapshot")):
            return None
        # A queued snapshot uses its render time and may be slightly newer
        # than a real transition waiting behind it. Never mask that transition.
        if before != "snapshot":
            self.last = stamp
        else:
            self.resuming = False
        if state == "away":
            self.bind(None)
            return "detach"
        if state == "buffering":
            self.resuming = self.held and before == "paused"
            return None
        self.confirmed = time.monotonic()
        if state == "paused":
            self.resuming = False
            return "pause"
        # A heartbeat, a new stream or the end of an outage must never start audio.
        if self.held and (before == "paused" or (before == "buffering" and self.resuming)):
            self.held = False
            self.resuming = False
            return "resume"
        if self.held and before == "away":
            self.bind(None)
        return None


async def listen(shelf, pipe=None):
    reader = asyncio.StreamReader(limit=4096)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), pipe or sys.stdin.buffer)
    reported = {}
    try:
        while True:
            try:
                line = await reader.readline()
                if not line:
                    return
                message = json.loads(line)
                if (isinstance(message, dict) and message.get("player") in PLAYERS
                        and message.get("state") in STATES):
                    player, state = message["player"], message["state"]
                    if reported.get(player) != state:
                        print(f"GO! received HA speaker state {state}.")
                        reported[player] = state
                    await shelf.speaker_event(message)
            except (ValueError, RecursionError, OverflowError):
                continue
    finally:
        transport.close()
