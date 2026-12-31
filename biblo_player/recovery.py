"""The only autonomous speaker action is a fenced reconnect to an observed failed stream.

Runs separately from Firefox. Cast, HA and the private browser pipe are independent
ordered inputs. A status from any one of them is never permission to start audio.
"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import math
import re
import secrets
import time

from settings import SOURCE_NAME, FAST, LABELS, NATIVE, PLAYERS, SOURCE, TARGETS, TIMERS
from cast_start import Startup
from channel import OUTAGE_LIMIT, READY_TIMEOUT, RECOVERY_TIMEOUT, STALL_SECONDS
from cast_watch import SUFFIX, biblo_title, valid_url

ACTIVE = {"playing", "buffering", "paused"}
MAX_SKEW = 1.5
ARM_WINDOW = 15
BACKOFF = (2, 4)
# The fast output has reported PLAYING for up to 955 ms before buffering again for
# seven seconds. Keep the book paused until that startup burst has passed.
STABLE_PLAYBACK = 1.5
# A returning speaker shows its old stream playing for a few seconds before it
# fails. Its receiver app closes about ten seconds after going idle.
QUIET = 1
# Idle reasons that only a person or another sender gives a stream.
STOPPED = ("CANCELLED", "INTERRUPTED")
BUDGET = 3
WINDOW = 600
SESSION_LIMIT = 5


def timer_deadline(timer):
    if timer.get("state") == "idle":
        return 0
    if timer.get("state") == "active":
        try:
            end = datetime.fromisoformat(timer["attributes"]["finishes_at"])
            if end.tzinfo is not None and end.timestamp() > 0:
                return end.timestamp()
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            pass
    raise InterruptedError  # Missing, paused or unknown. Never assume plenty of time.


@dataclass
class Session:
    key: str
    player: str
    started: float = field(default_factory=time.monotonic)
    phase: str = "armed"
    original: tuple = ()
    idle_at: float = 0
    volume: tuple = ()
    deadline: float = 0
    timer_changed: float = -math.inf
    fresh: str = ""
    fresh_cast: tuple = ()
    playing_since: float | None = None
    active_since: float | None = None
    rejoining: bool = False
    calls: int = 0
    sent: bool = False
    own: bool = False
    stalled: bool = False
    outage: bool = False
    lost: float = 0
    watched: str = ""
    quiet_since: float | None = None
    back: bool = False
    replaced: bool = False
    task: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    signals: asyncio.Queue = field(default_factory=asyncio.Queue)
    title: tuple = field(default=(), repr=False)
    title_task: asyncio.Task | None = None


class Guard:
    def __init__(self, send):
        self.send = send
        self.start_binding = None
        self.devices = {}
        self.stage = None
        self.feed = None
        self.flow_since = None
        self.rejoined = False
        self.starts = {}
        self.seen = deque(maxlen=32)
        self.sparse = None
        self.link = self.session = None
        self.verified = None
        self.states = {}
        self.cast = {}
        self.played = {}
        self.delays = {}
        self.reasons = {}
        self.observed = {}
        self.attempts = deque()
        self.consumed = deque(maxlen=32)

    def online(self, link, states):
        self.offline()
        self.link, self.states = link, dict(states)
        for player in PLAYERS:
            self.observe(player)
        print("GO! recovery connected to HA.")

    def offline(self):
        if self.stage:
            self.stage.unclear("HA disconnected")
        self.invalidate_start()
        self.cancel("HA disconnected")
        self.end_feed()
        self.starts.clear()
        self.verified = None
        self.link = None
        self.states.clear()

    def cancel(self, reason):
        s, self.session = self.session, None
        if not s:
            return
        if s.expiry:
            s.expiry.cancel()
        if s.title_task:
            s.title_task.cancel()
        if s.task and s.task is not asyncio.current_task():
            s.task.cancel()
        if s.phase != "armed" or reason == "unverified start":
            print("GO! recovery cancelled:", reason)
        elif s.original and reason not in ("new session", "player intervention"):
            # Without this line a story that stopped by itself leaves no trace.
            print("GO! recovery disarmed:", reason)
        self.send("cancel", s.key)

    def expire(self, s):
        if self.session is s and not s.original:
            self.cancel("unverified start")

    def expire_recovery(self, s, task):
        if self.session is s and s.task is task:
            self.cancel("sleep deadline")

    def matches(self, key, state, *, margin=0):
        # A pause retires recovery permission. Keep only the identity of the
        # last verified stream for read-only shelf checks. Never export its URL.
        if not self.verified or self.verified[0] != key or not self.link:
            return False
        _, player, (url, sid) = self.verified
        if player in TIMERS:
            try:
                end = timer_deadline(self.states.get(TIMERS[player], {}))
            except InterruptedError:
                return False
            if end and time.time() + margin >= end:
                return False
        snap = self.snapshot(player)
        return bool(snap and snap[:3] == (state, state, url) and
                    self.cast.get(player) == (state, url, sid) and url not in self.consumed)

    def message(self, verb, key, value=""):
        if verb == "cancel" and self.start_binding == key:
            self.invalidate_start()
            return
        if verb == "stage":
            self.invalidate_start()
            if self.stage:
                self.stage.abort("superseded")
            if Startup.eligible(self):
                self.stage = Startup(self, key, value)
                self.send("listening", key)
            else:
                self.send("skip", key)
            return
        if self.stage:
            if verb == "arm":
                self.stage.abort("new book")
            elif self.stage.key == key:
                if (verb == "proceed" and self.stage.phase == "holding" and self.stage.requested
                        and not self.stage.permission.is_set()):
                    self.stage.permission.set()
                else:
                    self.stage.abort("ticket cancelled")
                return
        if verb == "output":
            # Read-only shelf query. Address the reply to its own nonce,
            # never the session's control channel. Don't change native Play.
            s = self.session
            # The physical stream may already have settled while GO! was
            # opening the book. This earlier evidence is display-only.
            since = self.flow_since if (self.feed and s and s.original and
                                        self.feed[:3] == (s.player, *s.original)) else None
            if (not s or s.key != value or s.phase != "armed" or s.active_since is None
                    or time.monotonic() - (since or s.active_since) < STABLE_PLAYBACK
                    or not self.matches(value, "playing") or not self.original_playing(s)
                    or not s.volume[0]):
                self.send("waiting", key)
            elif (self.delays.get(s.player) is None or not self.feed or self.rejoined
                  or self.feed[:3] != (s.player, *s.original)):
                self.send("unmeasured", key)
            else:
                self.send("delay", key, self.delays[s.player])
            return
        if verb in ("paused", "playing"):
            self.send("matched" if self.matches(value, verb) else "unmatched", key)
            return
        if verb == "arm":
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{24}", key):
                return
            if value not in PLAYERS or not self.link:
                self.send("cancel", key)
                return
            self.start_binding = None
            self.cancel("new session")
            self.verified = None
            self.session = Session(key, value)
            self.session.expiry = asyncio.get_running_loop().call_later(
                ARM_WINDOW, self.expire, self.session)
            self.check()
            return
        s = self.session
        if not s or s.key != key:
            return
        if verb == "cancel":
            self.cancel("player intervention")
        elif verb == "title" and s.phase == "armed" and not s.title:
            # Startup may still be buffering. A later LOAD cannot inherit
            # the title even if the same player and source are selected.
            state, url, sid = self.cast.get(s.player, ("", "", ()))
            if state not in ("playing", "buffering") or not sid or sid[-1] is None:
                return
            title, deadline, section = value
            s.title = (title + SUFFIX, deadline, (url, sid), section)
            if s.original:
                self.start_title(s)
        elif verb == "stall" and s.phase == "armed":
            # A frozen book cannot authorize a speaker command. Only continue
            # on the very same uninterrupted Cast session, with both HA views
            # still playing. A concurrent Cast failure cannot switch branches.
            if (not s.original or s.idle_at or s.active_since is None
                    or time.monotonic() - s.active_since < STALL_SECONDS
                    or time.monotonic() - s.timer_changed < MAX_SKEW
                    or not self.original_playing(s)):
                # The book clock and Cast can have different startup times.
                # Keep observing both. Do not lose genuine Cast error coverage.
                self.send("defer", key)
                return
            s.stalled = True
            s.phase = "holding"
            s.task = asyncio.create_task(self.recover(s))
            self.send("stalled", s.key)
        elif verb == "cleared" and s.stalled and s.phase == "holding":
            # Firefox recovered unaided before Pause. Retain the original
            # receiver identity, timer observations and session budget.
            s.task.cancel()
            s.task, s.stalled, s.phase = None, False, "armed"
            self.check()
        elif verb == "held" and s.phase == "holding":
            if type(value) not in (int, float) or not 0 <= value < math.inf:
                self.cancel("invalid timer")
                return
            # An external timer can expire without a speaker command
            # while the failed stream is idle. Enforce both clocks ourselves.
            try:
                external = timer_deadline(self.states.get(TIMERS[s.player], {})) if s.player in TIMERS else 0
            except InterruptedError:
                self.cancel("uncertain speaker timer")
                return
            s.phase = "waiting"
            s.deadline = min(filter(None, (value, external)), default=0)
            if s.deadline:
                remaining = s.deadline - time.time()
                if remaining <= 0:
                    self.cancel("sleep deadline")
                    return
                s.expiry = asyncio.get_running_loop().call_later(
                    remaining, self.expire_recovery, s, s.task)
            s.signals.put_nowait(verb)
        elif (verb, s.phase) in (("checked", "checking"), ("seeked", "seeking"), ("done", "resuming")):
            # Consume a reply exactly once, even if the coroutine waking up
            # for it is still queued behind more socket traffic.
            s.phase = {"checked": "verifying", "seeked": "rechecking", "done": "committing"}[verb]
            s.signals.put_nowait(verb)

    def start_title(self, s):
        # One attempt per selection, reposition or committed replacement. Display
        # failures must never interfere with playback or its recovery task.
        title, deadline, original, section = s.title
        player, link = s.player, self.link
        device = self.devices.get(player)
        if section and (self.rejoined or self.feed != (player, *original, section[3])):
            section = None
        if s.original != original or not device or not self.matches(s.key, "playing"):
            return
        if not section and self.states[NATIVE[player]]["attributes"].get("media_title") == title:
            return
        until = time.monotonic() + 1
        timer, active = s.timer_changed, s.active_since

        def current():
            return (self.session is s and s.phase == "armed" and s.original == original
                    and not s.idle_at and s.timer_changed == timer and not self.stage
                    and active is not None and s.active_since == active
                    and (not section or self.feed == (player, *original, section[3]))
                    and self.devices.get(player) is device and self.link is link
                    and time.monotonic() < until and (not deadline or time.time() + 1 < deadline)
                    and self.matches(s.key, "playing", margin=1))

        async def send():
            try:
                if (current() and await link.identity(player, NATIVE[player], TARGETS[player])
                        and await link.refresh() and current()):
                    await asyncio.to_thread(device.publish_title, *original, title, current, section)
            except Exception:
                # Cast errors may contain the title or the authenticated URL.
                return

        s.title_task = asyncio.create_task(send())

    def timer_finished(self, timer):
        # An early HA timer.finish goes idle just like a cancellation.
        # The finished event distinguishes them even during buffering.
        if self.verified and TIMERS.get(self.verified[1]) == timer:
            self.verified = None
        if self.session and TIMERS.get(self.session.player) == timer:
            self.cancel("speaker timer finished")

    def invalidate_start(self):
        # Only the pending book may redeem this short-lived observation.
        # A Pause followed by Play cannot make an old selection valid again.
        if self.start_binding:
            if self.verified and self.verified[0] == self.start_binding:
                self.verified = None
            self.start_binding = None

    def monitoring(self, player):
        return (self.session is not None and self.session.player == player or
                player == FAST and (self.stage is not None or self.start_binding is not None))

    def command(self, service, targets, own, at, tag=None):
        if service in ("get_queue", "browse_media", "search", "get_library"):
            return
        if self.start_binding and (not targets or targets.intersection((FAST, NATIVE[FAST]))
                                   or service in ("join", "unjoin", "play_media", "transfer_queue")):
            self.invalidate_start()
        if self.stage:
            self.stage.command(service, targets, at, tag)
        s = self.session
        if not s:
            return
        if service.startswith("volume_") and s.phase == "armed" and not s.idle_at:
            return
        if own and s.phase == "connecting" and not s.own and targets == {s.player}:
            s.own = True
            self.check()
            return
        if (not targets or targets.intersection((s.player, NATIVE[s.player])) or
                service in ("join", "unjoin") or
                (s.phase != "armed" and service in ("select_source", "play_media", "transfer_queue"))):
            self.cancel("external command")

    def update(self, entity, state, at):
        previous = self.states.get(entity)
        if state is None:
            self.states.pop(entity, None)
        else:
            self.states[entity] = state
        if self.stage:
            self.stage.change(entity, state, at)
        if self.start_binding and (not self.solo(FAST) or
                entity in (FAST, NATIVE[FAST]) and (not state or state["state"] == "paused")):
            self.invalidate_start()
        if self.verified:
            _, player, (url, _) = self.verified
            if entity in (player, NATIVE[player]):
                snap = self.snapshot(player)
                if not snap or snap[2] != url or not all(st in ACTIVE for st in snap[:2]):
                    self.verified = None
        s = self.session
        if s and entity == TIMERS.get(s.player):
            # The expiry could precede either error signal. Fence simultaneous
            # changes without disarming the rest of an ordinary listening session.
            s.timer_changed = time.monotonic()
            try:
                old_deadline = timer_deadline(previous or {})
            except InterruptedError:
                old_deadline = None
            # A natural expiry retires this session even if HA's Pause or
            # the Cast error is late. Cancelling a still-future timer in
            # normal playback does not retire the rest of the story.
            expired = (old_deadline is None or
                       old_deadline and old_deadline <= max(time.time(), at) + MAX_SKEW)
            if s.phase != "armed" or s.idle_at or expired:
                self.cancel("speaker timer changed")
                return
        if s and entity in (s.player, NATIVE[s.player]) and abs(time.time() - at) > 3:
            self.cancel("stale HA event")
        for player, native in NATIVE.items():
            if entity in (player, native) or (self.feed and self.feed[0] == player
                                              and entity.startswith("media_player.")):
                self.observe(player)
        self.check()

    def observe(self, player):
        # Report transport visibility even with no open book or permission to
        # recover. This path can never create a session or send a command.
        raw, url, sid = self.cast.get(player, ("", "", ()))
        self.observe_feed(player, raw, url, sid)
        if raw == "playing" and self.observed.get(player) != sid:
            snap = self.snapshot(player)
            if snap and snap[:3] == ("playing", "playing", url):
                self.observed[player] = sid
                print("GO! matched Cast and HA on", LABELS[player] + ".")

    def end_feed(self):
        if self.feed:
            self.send("end_pcm", self.feed[3])
            self.feed = None
            self.flow_since = None
            self.rejoined = False
            self.sparse = None

    def observe_feed(self, player, raw, url, sid):
        # A pause retires recovery. Keep independent read-only evidence for
        # the physical receiver, scoped to this exact live source session.
        identity = player, url, sid
        if self.feed and player == self.feed[0] and (
                identity != self.feed[:3] or raw not in ACTIVE):
            self.end_feed()
        if not self.link or raw not in ACTIVE or not sid or sid[-1] is None:
            return
        snap = self.snapshot(player)
        matches = snap and snap[:3] == (raw, raw, url)
        if matches and raw == "playing" and (not self.feed or self.feed[:3] != identity):
            self.end_feed()
            key = secrets.token_hex(12)
            self.feed = (*identity, key)
            # A new offset cannot account for frames withheld before
            # reconnecting to the same Cast clock.
            self.rejoined = url in self.seen
            start = self.starts.pop(player, None)
            if (not self.stage and player == FAST and url.endswith(".wav") and not self.rejoined
                    and start and start[:2] == (url, sid)):
                self.send("lead_pcm", key, start[2])
            else:
                self.send("begin_pcm", key)
            self.seen.append(url)
        if self.feed and self.feed[:3] == identity:
            if matches and raw == "playing":
                self.flow_since = self.flow_since or time.monotonic()
            else:
                self.flow_since = None
            # MP3 needs enough PCM to emit whole encoder frames. Don't
            # change the feed for HLS or an untested receiver/codec pair.
            hold = None
            # A staged start pauses its own stream for a moment. The story it replaces keeps its pace.
            staged = self.stage and player == FAST and url != self.stage.old
            if matches and raw == "paused" and not staged:
                if player == FAST and url.endswith(".wav"):
                    hold = "hold_pcm"
                elif url.endswith(".mp3"):
                    hold = "hold_mp3"
            if hold != self.sparse:
                self.sparse = hold
                self.send(hold or "flow_pcm", self.feed[3])

    def renew_pause(self):
        if self.feed and self.sparse:
            self.observe(self.feed[0])
            if self.sparse:
                self.send(self.sparse, self.feed[3])

    def report(self, player, state, url, session, delay=None, start=None, request=None, reason=None):
        if player not in PLAYERS:
            return
        if self.stage and player == FAST:
            self.stage.packet(state, url, session, start, request)
        if start is not None:
            self.starts[player] = url, session, start
        elif state not in ("buffering", "playing"):
            self.starts.pop(player, None)
        if self.start_binding and player == FAST and state == "paused":
            self.invalidate_start()
        if self.verified and self.verified[1] == player and (
                state not in ACTIVE or (url, session) != self.verified[2]):
            self.verified = None
        self.cast[player] = (state, url, session)
        if state == "playing":
            self.played[player] = session
        self.delays[player] = delay
        self.reasons[player] = reason
        self.observe(player)
        s = self.session
        if not s or player != s.player:
            return
        if state == "error" and s.phase == "armed":
            if (s.rejoining or time.monotonic() - s.timer_changed < MAX_SKEW
                    or not s.original or (url, session) != s.original or url in self.consumed
                    or s.idle_at and time.monotonic() - s.idle_at > MAX_SKEW):
                self.cancel("unmatched error")
                return
            self.consumed.append(url)
            s.phase = "holding"
            s.task = asyncio.create_task(self.recover(s))
            print("GO! confirmed Cast error on", LABELS[player] + ".")
            self.send("error", s.key)
        self.check()

    def solo(self, player):
        targets = {player, NATIVE[player]}
        for entity, state in self.states.items():
            a = state.get("attributes", {})
            members = set(a.get("group_members") or [])
            if members - {entity} and (entity in targets or members & targets):
                return False
            if entity not in targets and state["state"] in ACTIVE and (
                    a.get("source") == SOURCE_NAME or a.get("media_content_id") == SOURCE or
                    a.get("app_name") == "Music Assistant" and
                    biblo_title(a.get("media_title"), a.get("media_album_name"))):
                return False
        return True

    def snapshot(self, player, *, loading=False):
        ma = self.states.get(player, {})
        cast = self.states.get(NATIVE[player], {})
        m, c = ma.get("attributes", {}), cast.get("attributes", {})
        volume = (c.get("volume_level"), c.get("is_volume_muted"))
        if (m.get("source") != SOURCE_NAME or not self.solo(player)
                or c.get("app_name") != "Music Assistant" or c.get("app_id") != "C35B0678"
                or volume[0] is None or volume[1] is not False):
            return None
        # During our own accepted load, HA can temporarily clear content
        # metadata. Absence can only defer readiness, never establish it.
        ma_loading = loading and ma.get("state") in ("idle", "buffering")
        cast_loading = loading and cast.get("state") in ("idle", "buffering")
        if m.get("media_content_id") != SOURCE and not (ma_loading and not m.get("media_content_id")):
            return None
        if (not biblo_title(c.get("media_title"), c.get("media_album_name"))
                and not (cast_loading and not c.get("media_title"))):
            return None
        url = c.get("media_content_id")
        if not valid_url(player, url) and not (cast_loading and not url):
            return None
        return ma.get("state"), cast.get("state"), url, volume

    def check(self):
        s = self.session
        if not s:
            return
        snap = self.snapshot(s.player, loading=s.phase == "connecting" and s.own)
        raw, url, sid = self.cast.get(s.player, ("", "", ()))
        if not s.original:
            if time.monotonic() - s.started > ARM_WINDOW:
                self.cancel("unverified start")
            elif (snap and snap[:3] == ("playing", "playing", url) and raw == "playing"
                  and sid and url not in self.consumed):
                s.expiry.cancel()
                s.original = (url, sid)
                self.verified = s.key, s.player, s.original
                s.volume = snap[3]
                s.active_since = time.monotonic()
                print("GO! recovery armed.")
                if s.title:
                    self.start_title(s)
            elif raw in ("error", "paused") or snap and "paused" in snap[:2]:
                self.cancel("inactive player")
            return
        if s.outage and not s.sent:
            self.await_return(s)
            return
        if s.phase == "armed" and self.unreachable(s.player):
            self.lose(s)
            return
        # After an outage our new Cast connection shows no Biblo session
        # until the replacement loads. The error path keeps the failed one.
        # Once the replacement shows up, its failure or a Stop is a veto again.
        if raw in ("playing", "buffering") and url != s.original[0]:
            s.replaced = True
        stale = s.outage and not s.replaced and self.gone(s)
        if not stale and (raw == "disconnected" or s.rejoining):
            # Either view may buffer first. Only the same stream playing
            # on both sides can restore observation after a channel change.
            s.active_since = None
            allowed = ("playing", "buffering")
            same_ha = snap and snap[2] == s.original[0] and all(st in allowed for st in snap[:2])
            same_cast = raw in allowed and url == s.original[0] and sid[1:] == s.original[1][1:]
            if (s.phase == "armed" and raw == "disconnected" and not same_ha and snap
                    and snap[2] == s.original[0] and "idle" in snap[:2]
                    and all(st in ("idle", *allowed) for st in snap[:2])):
                # A speaker leaving the network goes idle just before HA loses it.
                # Idle alone grants nothing: the book side cancels within two seconds.
                s.idle_at = s.idle_at or time.monotonic()
                return
            if (s.phase != "armed" or s.idle_at or not same_ha
                    or (raw != "disconnected" and not same_cast)):
                self.cancel("Cast session changed")
                return
            s.rejoining = raw != "playing" or snap[:2] != ("playing", "playing")
            if s.rejoining:
                return
            s.original = url, sid
            self.verified = s.key, s.player, s.original
        if not snap or (raw in ("paused", "away", "idle") and not stale) or not all(
                st in ("idle", "playing", "buffering") for st in snap[:2]):
            self.cancel("source or speaker changed")
            return
        if s.phase == "armed":
            if "idle" in snap[:2]:
                s.idle_at = s.idle_at or time.monotonic()
            elif s.idle_at:
                self.cancel("idle without error")
                return
            else:
                s.volume = snap[3]
            if not self.original_playing(s):
                s.active_since = None
            elif s.active_since is None:
                s.active_since = time.monotonic()
        if snap[3] != s.volume:
            self.cancel("volume changed")
            return
        if not s.sent:
            if (url, sid) != s.original or snap[2] != url:
                self.cancel("session changed")
            elif s.stalled and not self.original_playing(s):
                self.cancel("speaker changed during source repair")
            return
        # HA publishes the command before its effects on this same socket.
        # Only the independent direct Cast observation can arrive earlier.
        if not s.own and snap[:3] != ("idle", "idle", s.original[0]):
            self.cancel("speaker changed before command")
            return
        # Both views must converge on one *new* stream. An old receiver
        # finishing, a second load or a late pause cancels the transaction.
        for candidate in (url, snap[2]):
            if candidate and candidate != s.original[0]:
                if candidate in self.consumed or (s.fresh and candidate != s.fresh):
                    self.cancel("conflicting stream")
                    return
                s.fresh = candidate
        if stale:
            pass
        elif url == s.original[0]:
            if raw != "error" or sid != s.original[1] or s.fresh_cast:
                self.cancel("stale receiver")
                return
        elif raw not in ("playing", "buffering") or not sid or sid == s.original[1] or (
                s.fresh_cast and sid != s.fresh_cast):
            self.cancel("replacement failed")
            return
        elif raw == "playing":
            s.fresh_cast = sid
        if s.phase == "connecting" and s.own and self.ready(s):
            s.phase = "settling"
        if s.phase in ("settling", "seeking", "rechecking"):
            # Track every event, including a rebuffer between two polls.
            # After the first agreement even a temporary loss of identity or
            # an idle transition is a veto. Only same-stream buffering waits.
            if self.ready(s):
                if s.playing_since is None:
                    s.playing_since = time.monotonic()
            elif (snap[2] == url == s.fresh and sid == s.fresh_cast
                  and "idle" not in snap[:2] and "buffering" in (*snap[:2], raw)):
                s.playing_since = None
            else:
                self.cancel("lost readiness")
        elif s.phase in ("resuming", "committing") and not self.ready(s):
            self.cancel("lost readiness")

    def ready(self, s):
        if s.stalled:
            return self.original_playing(s)
        return bool(s.fresh and s.fresh_cast and self.snapshot(s.player) ==
                    ("playing", "playing", s.fresh, s.volume) and
                    self.cast.get(s.player) == ("playing", s.fresh, s.fresh_cast))

    def original_playing(self, s):
        return (self.snapshot(s.player) == ("playing", "playing", s.original[0], s.volume)
                and self.cast.get(s.player) == ("playing", *s.original))

    def stable(self, s, deadline=math.inf):
        if s.stalled:
            return self.original_playing(s)
        return (s.playing_since is not None and
                s.playing_since + STABLE_PLAYBACK <= deadline and
                time.monotonic() - s.playing_since >= STABLE_PLAYBACK and self.ready(s))

    async def wait_ready(self, s, deadline):
        self.verify(s)
        while not self.stable(s, deadline):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.sleep(min(.05, remaining))
            self.verify(s)

    def idle(self, s):
        if s.outage:
            return self.quiet(s)
        return (self.snapshot(s.player) == ("idle", "idle", s.original[0], s.volume)
                and self.cast.get(s.player) == ("error", *s.original))

    def unreachable(self, player):
        return any(self.states.get(entity, {}).get("state") == "unavailable"
                   for entity in (player, NATIVE[player]))

    def lose(self, s):
        # HA lost the speaker itself, as when a Nest rejoins the Wi-Fi. Nobody
        # chose to stop. Hold the book, and reconnect only if the same speaker
        # returns idle on the stream it lost. Never trust that stream again.
        now = time.monotonic()
        if (now - s.timer_changed < MAX_SKEW or s.idle_at and now - s.idle_at > MAX_SKEW
                or s.original[0] in self.consumed):
            self.cancel("speaker unavailable")
            return
        self.consumed.append(s.original[0])
        s.outage, s.lost, s.rejoining = True, now, False
        # Our own connection may outlive HA's view and still see a Stop. It may
        # be newer than the one we armed on. A rebuffer counts only where that
        # connection saw the stream play: any other reports its failure as idle.
        raw, url, sid = self.cast.get(s.player, ("", "", ()))
        s.watched = "active" if (raw in ("playing", "buffering") and url == s.original[0]
                                 and sid[1:] == s.original[1][1:]
                                 and sid == self.played.get(s.player)) else ""
        s.phase = "holding"
        s.task = asyncio.create_task(self.recover(s))
        print("GO! lost", LABELS[s.player] + ". Holding the story.")
        self.send("outage", s.key)

    def linked(self, player):
        device = self.devices.get(player)
        return bool(device and device.connection and not device.closed)

    def await_return(self, s):
        # Both entities come and go while the speaker rejoins the network, so
        # absence proves nothing. Whatever a person or another source did on
        # the speaker meanwhile ends the wait for good.
        raw, url, sid = self.cast.get(s.player, ("", "", ()))
        ma, cast = (self.states.get(entity, {}) for entity in (s.player, NATIVE[s.player]))
        c = cast.get("attributes", {})
        ours = url == s.original[0] and sid[1:] == s.original[1][1:]
        if "paused" in (raw, ma.get("state"), cast.get("state")):
            self.cancel("paused on the speaker")
        elif raw in ACTIVE and not ours or cast.get("state") in ACTIVE and (
                c.get("app_name") not in (None, "Music Assistant")
                or c.get("media_content_id") not in (None, s.original[0])):
            self.cancel("another stream on the speaker")
        elif c.get("is_volume_muted") is True:
            self.cancel("speaker muted")
        elif not self.solo(s.player):
            self.cancel("another speaker or a group")
        elif self.stopped(s) or s.watched == "active" and raw == "away":
            # We saw the lost stream play on and end without an error: a Stop.
            self.cancel(f"stopped on the speaker ({self.ending(s)})")
        else:
            # Like the observer, trust an error only on a stream seen playing.
            # Only losing our connection ends what it has watched.
            if raw == "playing":
                s.watched = "active"
            elif raw in ("error", "idle") and ours and s.watched:
                # An idle that gets this far finished by itself.
                s.watched = "error"
            elif raw == "disconnected":
                s.watched = ""
            if self.quiet(s):
                s.quiet_since = s.quiet_since or time.monotonic()
            elif s.back:
                self.cancel("speaker changed after it returned")
            else:
                s.quiet_since = None

    def ending(self, s):
        # What our own connection saw of the lost stream, for the log.
        raw = self.cast.get(s.player, ("",))[0]
        reason = self.reasons.get(s.player) if raw == "idle" else None
        named = reason if reason in ("ERROR", "FINISHED", *STOPPED) else "unnamed"
        return f"Cast {raw or 'silent'}{', ' + named if raw == 'idle' else ''}"

    def stopped(self, s):
        # Cast names a Stop on the lost stream even if we never saw it play.
        # One we did see play may only fail or finish by itself, which nobody
        # can do to a live stream. An idle without a reason may be a Stop.
        raw, url, sid = self.cast.get(s.player, ("", "", ()))
        if raw == "away":
            # A report that came too late names only what a person did.
            return self.reasons.get(s.player) in (*STOPPED, "PAUSED")
        if raw != "idle":
            return False
        ours = url == s.original[0] and sid[1:] == s.original[1][1:]
        reason = self.reasons.get(s.player) if ours else None
        return reason in STOPPED or bool(s.watched) and reason != "FINISHED"

    def gone(self, s):
        # Our connection shows no media, or the lost stream ended. An end we
        # watched needs an error or a finish of its own: any other may be a Stop.
        # "disconnected" stays until the reconnected receiver reports its media.
        raw, url, sid = self.cast.get(s.player, ("", "", ()))
        ours = url == s.original[0] and sid[1:] == s.original[1][1:]
        return (raw in ("away", "disconnected") and not url and s.watched != "active" and not self.stopped(s)
                or raw == "idle" and ours and not self.stopped(s) or raw == "error" and ours)

    def missing(self, s):
        # What still keeps the returned speaker from being ours, silent and
        # observed. Our own Cast connection must be back, or the new stream
        # could never be confirmed. A changed volume leaves the book paused.
        snap = self.snapshot(s.player)
        if not snap or snap[:3] != ("idle", "idle", s.original[0]):
            return "speaker"
        if snap[3] != s.volume:
            return "volume"
        if not self.linked(s.player):
            return "Cast link"
        if not self.gone(s):
            return "Cast session"
        return ""

    def quiet(self, s):
        return not self.missing(s)

    async def returned(self, s):
        until = s.lost + OUTAGE_LIMIT
        while True:
            self.verify(s)
            self.await_return(s)
            if self.session is not s:
                return False
            now = time.monotonic()
            if s.quiet_since and now - s.quiet_since >= QUIET:
                break
            if now >= until:
                self.cancel("speaker did not return: " + (self.missing(s) or "settling"))
                return False
            await asyncio.sleep(.05)
        s.back = True
        print("GO!", LABELS[s.player], "returned.", self.ending(s))
        return True

    def verify(self, s):
        if (self.session is not s or not self.link or (s.deadline and time.time() >= s.deadline)
                or s.stalled and not self.original_playing(s)):
            raise InterruptedError

    async def ack(self, s, verb, timeout):
        if await asyncio.wait_for(s.signals.get(), timeout) != verb:
            raise InterruptedError
        self.verify(s)

    async def authorize(self, s):
        self.verify(s)
        if not s.stalled and not self.idle(s):
            raise InterruptedError
        s.phase = "checking"
        self.send("check", s.key)
        await self.ack(s, "checked", 1.5)
        if not await self.link.identity(s.player, NATIVE[s.player], TARGETS[s.player]):
            self.cancel("target identity changed")
            return False
        if not await self.link.refresh():
            raise InterruptedError
        self.verify(s)
        if not s.stalled and not self.idle(s):
            raise InterruptedError
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - WINDOW:
            self.attempts.popleft()
        if len(self.attempts) >= BUDGET or s.calls >= SESSION_LIMIT:
            self.cancel("retry budget exhausted")
            return False
        self.attempts.append(now)
        s.calls += 1
        return True

    async def reconnect(self, s, started):
        for attempt, delay in enumerate(BACKOFF, 1):
            await asyncio.sleep(max(0, delay - (time.monotonic()-started)) if attempt == 1 else delay)
            if not await self.authorize(s):
                return False
            print("GO! recovery attempt", attempt)
            s.phase, s.sent, s.own = "connecting", True, False
            accepted = await self.link.play(s.player)
            self.verify(s)
            if accepted is True and s.own:
                return True
            # Never repeat a possibly accepted command. Only retry
            # explicit rejection with the original receiver still idle.
            if accepted is not False or s.fresh or not self.idle(s):
                raise InterruptedError
            s.phase, s.sent, s.own = "waiting", False, False
        self.cancel("reconnect rejected")
        return False

    async def recover(self, s):
        try:
            async with asyncio.timeout(RECOVERY_TIMEOUT + (OUTAGE_LIMIT if s.outage else 0)):
                started = time.monotonic()
                await self.ack(s, "held", 3)
                if s.stalled:
                    if not await self.authorize(s):
                        return
                    print("GO! repairing source on the existing stream.")
                elif s.outage and not await self.returned(s):
                    return
                # The wait for the speaker has already been longer than the backoff.
                elif not await self.reconnect(s, -math.inf if s.outage else started):
                    return
                ready_by = time.monotonic() + READY_TIMEOUT
                await self.wait_ready(s, ready_by)
                s.phase = "seeking"
                self.send("seek", s.key)
                await self.ack(s, "seeked", 6)
                # Buffering during the seek or the last HA round trip can
                # settle within the original window. Never seek or cast twice.
                while True:
                    await self.wait_ready(s, ready_by)
                    if not await self.link.refresh():
                        raise InterruptedError
                    self.verify(s)
                    if self.stable(s, ready_by):
                        break
                s.phase = "resuming"
                self.send("resume", s.key, s.deadline)
                await self.ack(s, "done", 14 if s.stalled else 4)
                if not self.ready(s):
                    raise InterruptedError
                # Re-arm only the verified stream. Keep the sliding retry budget.
                if s.expiry:
                    s.expiry.cancel()
                s.deadline = 0
                if not s.stalled:
                    s.original = (s.fresh, s.fresh_cast)
                    s.title = ()
                self.verified = s.key, s.player, s.original
                s.stalled = s.outage = s.back = s.replaced = False
                s.watched = ""
                s.quiet_since = None
                s.playing_since = None
                s.active_since = time.monotonic()
                s.phase, s.sent, s.fresh, s.fresh_cast, s.idle_at = "armed", False, "", (), 0
                s.own, s.signals = False, asyncio.Queue()
                s.task = None
                self.send("committed", s.key)
                print("GO! recovery complete.")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self.session is s:
                self.cancel("timeout" if isinstance(error, TimeoutError) else "verification failed")
