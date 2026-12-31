"""Verify progress inside GO! without reading or retaining any audio."""
from collections import deque
import json
import math
import re
import sys
import time

from channel import STALL_SECONDS
from timeline import same_duration

MAX_GAP = 3
HISTORY_SECONDS = 40
# Meter publication and Cast updates are asynchronous around a pause.
CLOCK_SKEW = .25


def report(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def fresh(data, now):
    """Only trust healthy, recent counters from the private PulseAudio sink."""
    stamp, signal = data.get("updated_at"), data.get("last_signal_at")
    return (all(type(v) in (float, int) and 0 < v < math.inf for v in (stamp, signal))
            and 0 < signal <= stamp <= now and now - stamp < MAX_GAP
            and type(data.get("packets")) is int and data["packets"] > 0
            and type(data.get("dropped")) is int and data["dropped"] >= 0)


class Playout:
    """Display only. Map the receiver's live-stream clock to sampled GO! time.

    Stamp a book sample where it falls in the transmitted PCM. The receiver
    clock counts that audio, including any padding but excluding silence
    withheld on Pause. Keep health and freshness checks on real elapsed time.
    """

    def __init__(self):
        self.started = time.monotonic()
        self.last = self.since = 0
        # Startup samples arrive more often than the usual once per second.
        self.samples = deque(maxlen=256)
        self._reset()

    def _reset(self):
        # A previous feed's most recent signal can still be in the meter.
        if self.last is not None:
            self.since = self.last
        self.samples.clear()
        self.feed, self.offset = None, 0
        self.last = self.duration = self.first = None
        self.moved = self.output = self.meter = None
        self.confirmed = False

    def resume(self):
        # A verified quick resume can still be draining earlier words of
        # this book. Keep those samples but require fresh proof of restart.
        self.started = time.monotonic()
        self.confirmed = False
        self.moved = self.output = self.meter = None

    def sample(self, state, data, now, tick):
        pos, duration = state.get("position"), state.get("duration")
        if (state.get("playing") is not True or type(duration) not in (float, int)
                or type(pos) not in (float, int) or not 0 < duration <= sys.float_info.max
                or not 0 <= pos <= duration):
            self._reset()
            return
        if not isinstance(data, dict) or not fresh(data, now) or data.get("feed") is None:
            first = self.first
            self._reset()
            self.first = pos if first is None else first
            return
        # Only a measured feed can locate words on the receiver clock.
        feed, offset = data.get("feed"), data.get("offset")
        if (not isinstance(feed, str) or not re.fullmatch("[0-9a-f]{24}", feed)
                or type(offset) not in (float, int)
                or not -tick <= offset <= HISTORY_SECONDS):
            self._reset()
            return
        wire = tick + offset
        if self.samples:
            previous, prior, _ = self.samples[-1]
            if self.feed == feed and tick > self.last and 0 <= previous - wire <= CLOCK_SKEW:
                # The last pre-pause meter read may predate the final
                # negative offset. Keep the samples in playback order.
                wire = previous + 1e-6
            if (self.feed != feed or wire <= previous or tick <= self.last
                    or not same_duration(duration, self.duration)
                    or not 0 <= pos - prior <= 2 * (wire - previous) + 1
                    or self.meter and (data["packets"] < self.meter["packets"]
                                       or data["dropped"] != self.meter["dropped"]
                                       or data["last_signal_at"] < self.meter["last_signal_at"]
                                       or data["updated_at"] < self.meter["updated_at"])):
                self._reset()
        self.feed, self.offset = feed, offset
        if self.first is None:
            self.first = pos
        signal = data["last_signal_at"]
        recent = now - signal < STALL_SECONDS and tick - (now - signal) > max(self.started, self.since)
        # Remember a possible first word, but do not display it until a
        # later sample proves both progress and new audio for this start.
        audible = recent and not self.confirmed
        if self.meter:
            if pos > self.samples[-1][1]:
                self.moved = tick
            if (tick - self.last < MAX_GAP and self.moved is not None
                    and tick - self.moved < STALL_SECONDS and recent):
                if (data["packets"] > self.meter["packets"] and signal > self.meter["last_signal_at"]
                        and now - signal < MAX_GAP):
                    self.confirmed = True
                # Don't flicker on short pauses in speech. A long silence or
                # broken meter affects the display only, never recovery.
                audible = self.confirmed
        self.last, self.duration, self.meter = tick, duration, data
        while self.samples and wire - self.samples[0][0] > HISTORY_SECONDS + MAX_GAP:
            self.samples.popleft()
        self.samples.append((wire, pos, audible))

    def display(self, tick):
        # A late join or long pause can leave the clock unmeasurable.
        # Never turn a timeout into a claim that the story can be heard.
        waiting = "waiting" if tick - self.started < HISTORY_SECONDS else "unknown"
        if not self.output or not 0 <= tick - self.output[0] < MAX_GAP:
            return waiting, None
        _, kind, delay = self.output
        # The raw Cast delay grows throughout a pause. Only the difference
        # between the wire and receiver clocks must fit within our history.
        if kind == "unmeasured" or kind == "delay" and (
                type(delay) not in (float, int) or not 0 <= delay <= sys.float_info.max
                or not -CLOCK_SKEW <= delay + self.offset <= HISTORY_SECONDS):
            return "unknown", None
        if kind != "delay" or not self.confirmed:
            return waiting, None
        at = min(tick - delay, tick + self.offset)
        for stamp, position, audible in reversed(self.samples):
            if stamp <= at:
                if audible and at - stamp < MAX_GAP:
                    return "ready", position
                break
        return waiting, None


class Progress:
    """Continuous evidence from one explicitly started book and one player."""

    def __init__(self):
        self.reason = None
        self.next_report = 0
        self.reset()

    def reset(self):
        self.last = self.since = self.position = self.duration = None
        self.signal = self.packets = self.dropped = self.stamp = None
        self.proven = False

    def log(self, reason):
        if self.reason != reason:
            print("GO! source " + reason + ".")
            self.reason = reason

    def observe(self, state, data, now, tick):
        pos, duration = state.get("position"), state.get("duration")
        if not state.get("loaded") or not duration:
            self.log("timeline unavailable")
            self.reset()
            return False
        if not state["playing"] or not 0 < pos < duration - 2:
            self.log("near boundary" if not 0 < pos < duration - 2 else "paused")
            self.reset()
            return False
        if not fresh(data, now):
            # A meter that has started with Firefox has yet to hear anything.
            new = data.get("last_signal_at") is None and fresh(
                dict(data, last_signal_at=data.get("updated_at")), now)
            self.log("silent so far" if new else "audio meter unavailable")
            # Lack of evidence restarts the silence window. A gap cannot
            # erase playback already verified on this unchanged book.
            self.since = None
            return False
        stamp, packets, signal = data["updated_at"], data["packets"], data["last_signal_at"]
        if self.last is not None:
            if (not same_duration(duration, self.duration)
                    or not 0 <= pos - self.position < 2 * (tick - self.last) + 1
                    or packets < self.packets or data["dropped"] < self.dropped or signal < self.signal):
                self.reset()
            elif (not 0 < tick - self.last < MAX_GAP or not 0 <= stamp - self.stamp < MAX_GAP
                  or data["dropped"] != self.dropped or (stamp > self.stamp) != (packets > self.packets)):
                self.since = tick
        if self.last is None or self.since is None:
            self.since = tick
        elif pos != self.position:
            self.since = tick
            if signal > self.signal and now - signal < MAX_GAP:
                self.proven = True
                if self.reason != "advancing with audio" or tick >= self.next_report:
                    # The Cast clock can advance indefinitely during silence.
                    # Confirm the source separately without publishing times.
                    print("GO! source advancing with audio.")
                    self.reason = "advancing with audio"
                    self.next_report = tick + 120
            elif now - signal >= STALL_SECONDS:
                self.log("advancing without recent audio")
        self.last, self.position, self.duration = tick, pos, duration
        self.stamp, self.packets, self.dropped, self.signal = stamp, packets, data["dropped"], signal
        if tick - self.since < STALL_SECONDS:
            return False
        if self.proven and stamp - signal >= STALL_SECONDS:
            self.log("stalled with silent audio")
            return True
        self.log("position unchanged")
        return False

    def still_stalled(self, state, data):
        return (self.proven and state.get("playing") and state.get("position") == self.position
                and state.get("duration") and same_duration(state["duration"], self.duration)
                and fresh(data, time.time()) and data["updated_at"] >= self.stamp
                and data["last_signal_at"] == self.signal and data["packets"] >= self.packets
                and data["dropped"] == self.dropped and time.monotonic() - self.last < MAX_GAP)
