"""One brief hold of a fresh, silent Cast load requested from the bookshelf.

MA's managed Cast provider always autoplays. Never reload its URL, launch
a Cast app, or address a device by the current/default media session.
"""

import asyncio
from datetime import datetime
import time

from settings import SOURCE_NAME, FAST, NATIVE as RECEIVERS, TARGETS
from cast_watch import MA_APP, valid_url

NATIVE = RECEIVERS.get(FAST)
# The fast output's first Play can last less than half a second before it rebuffers.
HOLD = 0.24
# What the observer reports of a speaker before the new load shows up.
SILENT = "away", "idle", "disconnected"


class Startup:
    window = 0.35

    def __init__(self, guard, key, deadline):
        self.guard, self.key, self.deadline = guard, key, deadline
        self.created = time.time()
        self.until = time.monotonic() + 8
        self.phase = "waiting"
        self.device = guard.devices[FAST]
        self.link = guard.link
        # The load itself ends this story. Until then it can still report. Never hold it.
        self.old = self.paused(guard)
        self.url = self.first = self.sid = self.volume = self.ack = None
        self.pause = {}
        self.pause_stamp = None
        self.requested = False
        self.active = set()
        self.changed = set()
        self.permission = asyncio.Event()
        self.task = asyncio.create_task(self.run())

    @staticmethod
    def paused(g):
        """The stream of a story that any shelf left paused here. The observer knows only this shelf's own."""
        player, receiver = (g.states.get(entity, {}) for entity in (FAST, NATIVE))
        shown = receiver.get("attributes", {})
        url = shown.get("media_content_id")
        raw = g.cast.get(FAST, ("away", ""))[:2]
        if (
            player.get("state") == receiver.get("state") == "paused"
            and shown.get("app_id") == MA_APP
            and valid_url(FAST, url)
            and (raw[0] in SILENT or raw == ("paused", url))
        ):
            return url

    @classmethod
    def eligible(cls, g):
        return (
            g.link
            and not g.session
            and FAST is not None
            and FAST in g.devices
            and g.devices[FAST].connection
            and not g.devices[FAST].closed
            and g.solo(FAST)
            and (
                all(g.states.get(entity, {}).get("state") in ("idle", "off") for entity in (FAST, NATIVE))
                and g.cast.get(FAST, ("away",))[0] in SILENT
                or cls.paused(g)
            )
        )

    def finish(self, result, why=""):
        g = self.guard
        if g.stage is not self:
            return
        g.stage = None
        if self.task is not asyncio.current_task():
            self.task.cancel()
        if result == "started":
            g.start_binding = self.key
            g.verified = self.key, FAST, (self.url, self.sid)
        print("GO! staged startup", result, why or "on fresh WAV")
        g.send(result, self.key)

    def abort(self, why):
        self.finish("cancel", why)
        # A cancelled hold may have no further state changes. Restore
        # sparse pause pacing immediately for a still-matching stream.
        if self.guard.feed and self.guard.feed[0] == FAST:
            self.guard.observe(FAST)

    def unclear(self, why):
        # Over a paused story the hold is an extra. Until our own pause, a start goes on without it.
        if self.old and self.phase in ("waiting", "loading"):
            self.finish("skip", why)
        else:
            self.abort(why)

    def command(self, service, targets, at, tag):
        if tag == self.key and service == "play_media" and targets == {FAST}:
            if (
                self.phase == "waiting"
                and abs(at - time.time()) < 1
                and at >= self.created - 0.3
                and self.eligible(self.guard)
                and self.paused(self.guard) == self.old
            ):
                self.phase = "loading"
                if self.old:
                    # The Cast app is open, so the new stream shows within 1.5 s. The book waits for the answer.
                    self.until = time.monotonic() + 3
            else:
                self.unclear("unexpected load")
        elif (
            not targets
            or targets.intersection((FAST, NATIVE))
            or service in ("join", "unjoin", "select_source", "play_media", "transfer_queue")
        ):
            elsewhere = targets and not targets.intersection((FAST, NATIVE))
            if service.startswith("volume_") or elsewhere and service in ("select_source", "play_media"):
                self.unclear("another command")
            else:
                self.abort("intervention")

    def change(self, entity, state, at):
        if not self.guard.solo(FAST):
            self.abort("group or competing stream")
            return
        if entity not in (FAST, NATIVE):
            return
        if not state or abs(time.time() - at) > 2:
            self.unclear("stale state")
            return
        status = state.get("state")
        attrs = state.get("attributes", {})
        if self.phase in ("waiting", "loading"):
            if status in ("idle", "off") or status == "paused" and self.old:
                if entity in self.active:
                    self.unclear("inactive during load")
                return
            self.active.add(entity)
            if (
                self.phase == "waiting"
                or status not in ("buffering", "playing")
                or entity == NATIVE
                and (
                    attrs.get("app_id") != MA_APP
                    or status == "playing"
                    and (
                        attrs.get("media_title") not in (None, SOURCE_NAME)
                        or self.url
                        and attrs.get("media_content_id") not in (None, self.url)
                    )
                )
                or entity == FAST
                and attrs.get("source") != SOURCE_NAME
            ):
                self.unclear("different load")
            return
        # State and attribute updates from HA can straddle the Cast
        # response. Once an entity makes its transition, never let it revert.
        if self.phase in ("pausing", "resuming"):
            transitioned = (status == "paused") == (self.phase == "pausing")
            if transitioned:
                self.changed.add(entity)
            elif entity in self.changed:
                self.abort("reversed speaker transition")
                return
        if status == "paused" and entity == FAST and self.pause_stamp is None:
            try:
                self.pause_stamp = datetime.fromisoformat(
                    state.get("last_changed") or state["last_updated"]
                ).timestamp()
            except (KeyError, ValueError, TypeError, OSError):
                self.abort("missing pause timestamp")
                return
        snap = self.guard.snapshot(FAST)
        if (
            not snap
            or snap[2:] != (self.url, self.volume)
            or status not in ("playing", "paused", "buffering")
            or self.phase == "holding"
            and status != "paused"
        ):
            self.abort("speaker changed")

    def packet(self, state, url, sid, start, request):
        silent = state in SILENT or (state, url) == ("paused", self.old)
        if self.phase == "waiting":
            if not silent:
                self.unclear("early stream")
            return
        if self.phase == "loading":
            if silent and (self.old or not self.url):
                return
            if (
                state not in ("playing", "buffering")
                or not valid_url(FAST, url)
                or url == self.old
                or self.url
                and self.url != url
                or self.sid
                and self.sid != sid
            ):
                self.unclear("unexpected media")
                return
            if not url.endswith(".wav"):
                self.finish("skip", "other format")
                return
            self.url = url
            if sid and sid[-1] is not None:
                self.sid = sid
            if state == "playing" and self.first is None:
                if not start or not self.sid or url in self.guard.seen:
                    self.finish("skip", "late observation")
                    return
                self.first = start
            return
        if (url, sid) != (self.url, self.sid):
            self.abort("session changed")
        elif self.phase == "pausing":
            if self.ack is not None:
                self.abort("external transition")
            elif (
                state == "paused"
                and type(request) is int
                and request > 0
                and request == self.pause.get("requestId")
            ):
                self.ack = time.monotonic()
            elif state != "playing":
                self.abort("unmatched pause")
        elif self.phase == "holding":
            self.abort("external transition")
        elif self.phase == "resuming" and state not in ("playing", "buffering"):
            self.abort("play interrupted")

    def current(self):
        g = self.guard
        return (
            g.stage is self
            and g.link is self.link
            and g.devices.get(FAST) is self.device
            and not g.session
            and time.monotonic() < self.until
            and (not self.deadline or time.time() + 0.1 < self.deadline)
        )

    def matched(self, state):
        snap = self.guard.snapshot(FAST)
        return bool(
            self.current()
            and snap
            and snap[:3] == (state, state, self.url)
            and (not self.volume or self.volume == snap[3])
            and self.guard.cast.get(FAST) == (state, self.url, self.sid)
        )

    async def wait(self, test):
        while self.current():
            if test():
                return
            await asyncio.sleep(0.01)
        raise InterruptedError

    async def run(self):
        g = self.guard
        try:
            async with asyncio.timeout(13):
                if not await self.link.identity(FAST, NATIVE, TARGETS[FAST]):
                    self.unclear("identity")
                    return
                await self.wait(lambda: self.first is not None)
                await self.wait(
                    lambda: self.matched("playing") or time.monotonic() - self.first >= self.window
                )
                if time.monotonic() - self.first >= self.window:
                    self.finish("skip", "late confirmation")
                    return
                self.volume = g.snapshot(FAST)[3]
                self.phase = "pausing"
                self.until = time.monotonic() + 1.5
                await asyncio.to_thread(self.device.transport, self, "PAUSE", self.pause)
                await self.wait(lambda: self.ack and self.matched("paused"))
                if not self.pause_stamp:
                    raise InterruptedError
                self.phase = "holding"
                self.requested = True
                g.send("staging", self.key, self.pause_stamp)
                await self.wait(lambda: self.permission.is_set() and time.monotonic() - self.ack >= HOLD)
                if not await self.link.refresh() or not self.matched("paused") or self.phase != "holding":
                    raise InterruptedError
                self.changed.clear()
                self.phase = "resuming"
                self.until = min(self.until, time.monotonic() + 0.2)
                await asyncio.to_thread(self.device.transport, self, "PLAY", {})
                # The dispatch budget only applies up to the socket write.
                # A delayed coroutine wakeup is not failed delivery.
                self.until = time.monotonic() + 2
                await self.wait(lambda: self.matched("playing"))
                self.finish("started")
        except InterruptedError:
            if self.deadline and time.time() + 0.1 >= self.deadline:
                self.abort("sleep timer")
            elif self.phase in ("waiting", "loading") and time.monotonic() >= self.until:
                self.finish("skip", "slow load")
            else:
                self.unclear("incomplete " + self.phase)
        except Exception:
            # Never repeat a command, or infer success from a timeout.
            self.unclear("incomplete " + self.phase)
