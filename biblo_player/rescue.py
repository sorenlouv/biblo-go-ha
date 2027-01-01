"""Book side of recovery. Only an already-playing, bound page can resume."""
import asyncio
import secrets
import time

from channel import OUTAGE_LIMIT, READY_TIMEOUT, RECOVERY_TIMEOUT, book_title, valid_section
from errors import ShelfError
from playback_health import Playout, Progress, fresh, report
import timeline

VERIFY_AUDIO = 6
# Seconds a press on Play may be under way, and how long to go on asking a busy Firefox for it.
PERMISSION, PATIENCE = .8, 10
# The page and time of a click that may have reached GO! with no Pause control seen yet.
unconfirmed = None


async def play_if_current(page, deadline, check=None):
    """Check time and GO!'s questions in the same browser turn as the click. No delayed auto-wait click.

    A busy browser can get to the click too late. By then the listener may want something else, so
    it does not click. With a check, which raises if Play is no longer wanted, ask it again.
    """
    global unconfirmed
    until = time.monotonic() + PATIENCE
    while True:
        if check:
            await check()
        # Also expire permission if the browser was stalled after HA's last check.
        limit = min(time.time() + PERMISSION, deadline or float("inf"))
        # A Stop can cancel this call while the click is on its way. A busy
        # browser may still dispatch it as late as the limit.
        unconfirmed = page, time.monotonic() + limit - time.time()
        done = await page.locator(timeline.PLAY).evaluate_all("""(buttons, limit) => {
            if ([...document.querySelectorAll("[role=dialog],[role=alertdialog],dialog[open]")]
                .some(d => d.getClientRects().length)) return "asked";
            if (Date.now() >= limit) return "late";
            const [button] = buttons;
            if (buttons.length !== 1 || !button.isConnected
                    || !button.matches('[aria-label="Afspil"]:enabled:not([aria-disabled="true"])')) return "";
            button.click();
            return "pressed";
        }""", limit * 1000)
        if done == "pressed":
            break
        unconfirmed = None
        if done == "asked":
            raise ShelfError("session")
        if (not (done and check) or time.monotonic() >= until
                or deadline and time.time() >= deadline):
            raise InterruptedError
    unconfirmed = page, time.monotonic()
    await timeline.wait_until(page.locator(timeline.PAUSE).count, timeline.ALLOWANCE)
    unconfirmed = None


async def undo_play(page):
    # A click can reach GO! before the Pause control appears. Retain the
    # browser lock through one bounded cleanup so a user click cannot be
    # mistaken for the delayed transition we are trying to undo.
    from playwright.async_api import TimeoutError as BrowserTimeout
    global unconfirmed
    # An unconfirmed click keeps the rest of its allowance. Otherwise a Stop
    # finds nothing to pause, and GO! starts the book after it.
    wait = .7
    if unconfirmed and unconfirmed[0] is page:
        wait = max(wait, unconfirmed[1] + timeline.ALLOWANCE - time.monotonic())
    try:
        async with asyncio.timeout(wait + 1.3):
            try:
                await page.locator(timeline.PAUSE).first.wait_for(timeout=wait * 1000)
            except BrowserTimeout:
                pass
            await timeline.press_pause(page)
            unconfirmed = None
    except Exception:
        # The independent timer tick will check again. Preserve cancellation.
        pass


class Rescue:
    def __init__(self, shelf, send):
        self.s = shelf
        self.send = send
        self.key = self.task = None
        self.binding = self.probe = None
        self.playout = self.output_probe = None
        self.held = False
        self.detached = False
        self.stalled = False
        self.revision = 0

    def meter(self):
        return report(self.s.profile.signal)

    def cancel(self):
        # Runs before taking the browser lock, even during a seek.
        self.revision += 1
        self.s.cancel_wait()
        if self.key:
            self.send("cancel", self.key)
        # A concurrent cancellation must never swallow the original away.
        # check_timer retries Pause independently even if our task has not run.
        if self.detached:
            # The speaker left the source without a matching Cast failure.
            self.s.queue.clear()
            self.detached = False
        if self.held:
            self.s.cleanup_pause = True
            self.s.link.bind(None)
        task = self.task
        self.key = self.task = None
        self.output_probe = None
        self.held = self.stalled = False
        if task and task is not asyncio.current_task():
            task.cancel()

    def arm(self, *, continuous=False, resumed=False):
        self.cancel()
        s = self.s
        if (s.link.player in s.profile.players and s.current and not s.link.held and s.was_playing
                and not (s.restore_error or s.save_error or s.need_pause or s.paused_at)):
            self.key = secrets.token_hex(12)
            if not ((continuous or resumed) and self.playout and self.binding and
                    self.binding[:2] == (s.timeline_id, s.link.player)):
                self.playout = Playout()
            elif resumed:
                self.playout.resume()
            self.playout.output = None
            self.binding = (s.timeline_id, s.link.player, self.key)
            self.player = s.link.player
            self.page = s.page
            self.book = s.current
            self.progress = Progress()
            self.pending_stall = False
            self.inbox = asyncio.Queue()
            self.send("arm", self.key, self.player)

    async def publish_title(self, *, timing_only=False):
        # Send once per selection or verified reposition. A running clock
        # needs no periodic PLAY, and a paused player must never receive it.
        if not self.tracking() or not (title := book_title(self.book.get("title"))):
            return
        key, page = self.key, self.page
        section = None
        try:
            # Use GO!'s actual slider, including its initial rewind. As in
            # Playout, silence withheld or added by the sender shifts the
            # sample on the wire. The guard checks the feed against Cast.
            async with asyncio.timeout(.25):
                point = await timeline.read(page)
            tick = time.monotonic()
            data = self.meter()
            offset = data.get("offset")
            wire = tick + offset if type(offset) in (float, int) else None
            timing = [point["position"], point["duration"], wire, data.get("feed")]
            if (valid_section(timing, tick) and 0 <= time.time() - data["updated_at"] < 1
                    and (not self.s.last_point or timeline.same_duration(
                        point["duration"], self.s.last_point["duration"]))):
                section = timing
        except Exception:
            # Missing timing must never lose a title or interrupt a book.
            pass
        if timing_only and section is None:
            return
        if (key == self.key and self.tracking() and self.s.matches(page)
                and self.binding[0] == self.s.timeline_id):
            self.send("title", key, [title, self.s.sleep_until or 0, section])

    async def confirm(self, state, grace=0, *, binding=None):
        until = time.monotonic() + grace
        revision = self.revision
        while not await self.query(state, binding):
            if self.revision != revision or time.monotonic() >= until:
                return False
            await asyncio.sleep(.025)
        return self.revision == revision

    async def query(self, state, binding=None):
        """One read-only query under the browser lock. Late replies cannot authorize another tap."""
        # A book switch detaches the old speaker relay before native Play.
        # Only the one-use server ticket can retain that exact observation.
        if not self.binding or (self.binding != binding if binding else
                                self.binding[:2] != (self.s.timeline_id, self.s.link.player)):
            return False
        nonce = secrets.token_hex(12)
        result = asyncio.get_running_loop().create_future()
        self.probe = nonce, result
        try:
            self.send(state, nonce, self.binding[2])
            return await asyncio.wait_for(result, .25)
        except TimeoutError:
            return False
        finally:
            self.probe = None

    def tracking(self):
        s = self.s
        return (self.key and not self.held and s.link.player == self.player and not s.link.held
                and s.current is self.book and not s.loading and not s.paused_at and not s.need_pause
                and not (s.restore_error or s.save_error or s.link.expired() or s.sync_error)
                and not (s.sleep_until and time.time() >= s.sleep_until))

    def display(self):
        if not self.tracking() or self.binding[0] != self.s.timeline_id:
            return "unknown", None
        return self.playout.display(time.monotonic())

    def observe(self, state):
        if not self.tracking():
            return
        data, now, tick = self.meter(), time.time(), time.monotonic()
        self.playout.sample(state, data, now, tick)
        # The local timer owns these observations, even with no shelf
        # open. Keep them separate from Play authorisation and its nonce.
        self.output_probe = secrets.token_hex(12)
        self.send("output", self.output_probe, self.key)
        if self.progress.observe(state, data, now, tick) and not self.pending_stall:
            # Request permission to repair Firefox only. The stall signal
            # carries no URL or position. A Cast error has a separate path.
            self.pending_stall = True
            self.send("stall", self.key)

    def message(self, verb, key, value=""):
        if verb in ("staging", "listening", "started", "skip") or verb == "cancel" and key != self.key:
            self.s.stage_reply(verb, key, value)
            return
        if verb in ("waiting", "unmeasured", "delay"):
            if self.output_probe == key and self.tracking():
                self.output_probe = None
                self.playout.output = time.monotonic(), verb, value
            return
        if verb in ("matched", "unmatched"):
            if self.probe and self.probe[0] == key and not self.probe[1].done():
                self.probe[1].set_result(verb == "matched")
            return
        if not self.key or self.key != key:
            return
        if verb == "cancel":
            self.cancel()
        elif verb == "defer" and not self.held:
            self.pending_stall = False
        elif verb == "stalled" and self.pending_stall and not self.held:
            self.inbox.put_nowait((verb, value))
            self.hold(stalled=True)
        elif verb in ("error", "outage", "check", "seek", "resume", "committed"):
            self.inbox.put_nowait((verb, value))
            if verb in ("error", "outage"):
                self.detached = False
                self.hold()

    def hold(self, *, stalled=False, detached=False):
        # The speaker's away report and the Cast error may arrive
        # in either order. Pause exactly once. Away alone cannot trigger Play.
        if self.key and not self.held:
            self.s.cancel_wait()
            self.output_probe = None
            self.held = True
            self.detached = detached
            self.stalled = stalled
            if not stalled:
                self.s.link.bind(None)
            self.task = asyncio.create_task(self.run(self.key))

    def verify(self, key, deadline=None):
        s = self.s
        if key == self.key and self.stalled and s.link.expired():
            s.sync_error = True
        if (key != self.key or s.current is not self.book or not s.matches(self.page)
                or self.page.is_closed() or s.loading
                or s.restore_error or s.save_error or s.need_pause or s.lent() is False
                or self.stalled and (s.link.player != self.player or s.link.held or s.sync_error)
                or s.sleep_until and time.time() >= s.sleep_until
                or deadline and time.time() >= deadline):
            raise InterruptedError

    async def expect(self, key, verb, timeout):
        message, value = await asyncio.wait_for(self.inbox.get(), timeout)
        if message != verb:
            raise InterruptedError
        self.verify(key)
        return value

    async def position(self, key, expected, duration):
        from shelf import player_state
        state = await player_state(self.page)
        self.verify(key)
        if (state["playing"] or not state.get("duration") or
                not timeline.same_duration(state["duration"], duration)
                or abs(state["position"] - expected) >= 1):
            raise InterruptedError
        return state["position"]

    async def confirm_audio(self, key, deadline, start, duration, clicked, baseline):
        from shelf import player_state
        async with asyncio.timeout(VERIFY_AUDIO):
            while True:
                state = await player_state(self.page)
                self.verify(key, deadline)
                if (not state["playing"] or not state.get("duration")
                        or not timeline.same_duration(state["duration"], duration)
                        or not start - 1 <= state["position"] <= start + 15):
                    raise InterruptedError
                data = self.meter()
                if (state["position"] >= start + .5 and fresh(data, time.time())
                        and data["last_signal_at"] > clicked
                        and data["packets"] > baseline["packets"]
                        and data["dropped"] == baseline["dropped"]):
                    print("GO! source moving with fresh audio after rewind.")
                    return
                await asyncio.sleep(.2)

    async def run(self, key):
        from shelf import player_state, OUTAGE_REWIND, REWIND
        s = self.s
        page = self.page
        try:
            async with s.remote.lock:
                if key != self.key or s.current is not self.book or s.page is not page:
                    return
                before = await player_state(page)
                if self.stalled:
                    self.verify(key)
                    if not self.progress.still_stalled(before, self.meter()):
                        # The evidence changed before we touched anything.
                        # Leave playback and the current speaker link alone.
                        self.held = self.stalled = self.pending_stall = False
                        self.task = None
                        if before["playing"]:
                            self.inbox = asyncio.Queue()
                            self.progress.since = time.monotonic()
                            self.send("cleared", key)
                        else:
                            self.cancel()
                        return
                await s.pause(page)
                self.verify(key)
                state = await player_state(page)
                # The current player survives a sign-in, which clears the shelf's loan list.
                if (not before["playing"] or not s.unchanged_pause(page, state, check_library=False)
                        or not 0 < state["position"] < state["duration"] - .5):
                    raise InterruptedError
                checkpoint = s.last_point if s.loan else state
                if not checkpoint or not timeline.same_duration(checkpoint["duration"], state["duration"]):
                    raise InterruptedError
                # All later checks must agree with the original pause, even if
                # the web player's slider moved before the second reading.
                _, pos, duration = s.paused_point
            cause, _ = await asyncio.wait_for(self.inbox.get(), 2)
            if cause not in (("stalled",) if self.stalled else ("error", "outage")):
                raise InterruptedError
            self.verify(key)
            # The story played on unheard until HA noticed the missing speaker.
            outage = cause == "outage"
            rewind = OUTAGE_REWIND if outage else REWIND
            self.send("held", key, s.sleep_until or 0)
            async with asyncio.timeout(RECOVERY_TIMEOUT + (OUTAGE_LIMIT if outage else 0)) as overall:
                while True:
                    message, _ = await self.inbox.get()
                    self.verify(key)
                    if message == "seek":
                        break
                    if message != "check":
                        raise InterruptedError
                    async with s.remote.lock:
                        await self.position(key, pos, duration)
                        self.send("checked", key)
                async with s.remote.lock:
                    await self.position(key, pos, duration)
                    # Hold the last durable point until the recap catches up,
                    # even if a tap, timeout or failed seek interrupts it.
                    if s.loan:
                        s.protect_until, s.recap = checkpoint["position"], rewind
                        s.restore_error = True
                    try:
                        async with asyncio.timeout(5):
                            if not await timeline.seek(page, checkpoint, rewind=rewind):
                                raise InterruptedError
                    except asyncio.CancelledError:
                        # A tap or Stop is no failed seek. The next Play seeks again.
                        if key != self.key and s.restore_error:
                            s.restore_error, s.replay_pending = False, True
                        raise
                    s.restore_error = False
                    self.verify(key)
                    self.send("seeked", key)
                # This permission belongs to one attempt. A later monitor
                # deadline must never extend the book's own timer.
                # The same replacement stream may buffer during the seek.
                # Allow the guard's remaining window and one HA round trip.
                until = await self.expect(key, "resume", READY_TIMEOUT + 4)
                deadline = min(filter(None, (until, s.sleep_until)), default=None)
                async with s.remote.lock:
                    self.verify(key, deadline)
                    start = await self.position(key, max(0, checkpoint["position"] - rewind), duration)
                    self.verify(key, deadline)
                    if self.stalled:
                        # Keep the original relay watermark so a delayed tap
                        # still wins. Only count new packets after this Play.
                        baseline = self.meter()
                        if not fresh(baseline, time.time()) or baseline["packets"] < self.progress.packets:
                            raise InterruptedError
                    else:
                        s.link.bind(self.player)
                    # The clock may run past the bookmark during a silent
                    # confirmation. Until commit, no tick or shutdown may
                    # replace it. A later manual resume will seek it again.
                    s.replay_pending = bool(s.loan)
                    try:
                        # Undo a pending click at expiry even if the guard
                        # cannot deliver its cancellation promptly.
                        remaining = deadline - time.time() if deadline else None
                        async with asyncio.timeout(remaining):
                            async with asyncio.timeout(3):
                                clicked = time.time()
                                await play_if_current(page, deadline)
                                self.verify(key, deadline)
                                after = await player_state(page)
                                if not after["playing"]:
                                    raise InterruptedError
                                self.verify(key, deadline)
                            if self.stalled:
                                await self.confirm_audio(key, deadline, start, duration, clicked, baseline)
                            self.send("done", key)
                            # Stay cancellable until the guard accepts this binding.
                            await self.expect(key, "committed", 1)
                            self.verify(key, deadline)
                    except BaseException:
                        s.link.bind(None)
                        # A later Stop must wait for this undo, never cancel it.
                        if self.task is asyncio.current_task():
                            self.task = None
                        # Nor may recovery's own time limit cut it short. One that has
                        # already passed cancels nothing more. The undo has its own.
                        if not overall.expired():
                            overall.reschedule(None)
                        await undo_play(page)
                        raise
                    s.paused_at = None
                    s.was_playing = True
                    s.replay_pending = False
                    reconnected = not self.stalled
                    self.held = self.stalled = self.pending_stall = False
                    self.playout = Playout()
                    self.progress = Progress()
                    self.task = None
                    # The next stream can fail in the same socket read as
                    # 'committed', before this task had a chance to release
                    # the hold. A new run still requires its own 'error' or 'outage'.
                    if not self.inbox.empty():
                        self.hold()
                    elif reconnected:
                        await self.publish_title()
        except (Exception, asyncio.CancelledError) as error:
            if key == self.key:
                print("GO! recovery held at bookmark.")
                self.cancel()
            if isinstance(error, asyncio.CancelledError):
                raise
