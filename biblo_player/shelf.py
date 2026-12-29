"""Private bookshelf, recording positions and controlling GO!'s visible web player."""

import asyncio
import math
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
import secrets
import time

from aiohttp import web
from playwright.async_api import Error as BrowserError

from account import Account, lasting_cookies
import catalogue
import loans
from settings import FAST, PROFILES, ORIGIN
import timeline
from bookmarks import Bookmarks
from book_queue import BookQueue
from speaker_sync import SpeakerLink
from rescue import Rescue, play_if_current, undo_play

PLAY = 'button[aria-label="Afspil"]:visible'
PAUSE = 'button[aria-label="Pause"]:visible'
REWIND = 5
END_WINDOW = 6
# HA noticed a speaker that left the Wi-Fi 13 and 17 s after its audio stopped.
OUTAGE_REWIND = 25
QUICK_PAUSE = 60
FAST_REUSE = 300
STAGE_TIMEOUT = 10
CACHE_SECONDS = 180
START_ACTIONS = ("loan", "preview", "resume", "restart")


@dataclass
class Preparation:
    output: str
    intent: str
    book_id: str | None
    timeline: str
    ticket: str = field(default_factory=lambda: secrets.token_hex(12))
    expires: float = field(default_factory=lambda: time.monotonic() + 20)
    last: float = field(default_factory=time.time)
    connected: bool = False
    away: bool = False
    binding: tuple | None = None
    edition: str | None = None
    page: object = None
    loading: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    stage: str | None = None
    registered: asyncio.Event = field(default_factory=asyncio.Event)
    stage_done: asyncio.Event = field(default_factory=asyncio.Event)
    pause_at: float | None = None
    expected_pause: float | None = None

    def observe(self, message):
        # A LOAD may first idle the old receiver. A subsequent loss of
        # the newly connected source, or a pause, cancels this attempt.
        stamp = message["at"]
        if message["player"] != self.output or message["before"] == "snapshot" or stamp <= self.last:
            return
        self.last = stamp
        state = message["state"]
        if state == "paused" and self.stage:
            # Match our own pause by its exact HA timestamp, even if its
            # confirmation and the speaker report arrive in reverse order.
            if (self.pause_at is not None or
                    self.expected_pause is not None and stamp != self.expected_pause or
                    self.stage_done.is_set() and not self.binding):
                self.expires = 0
            self.pause_at = stamp
        elif state == "paused" or (state == "away" and (self.connected or self.binding or self.stage)):
            self.expires = 0
        elif state == "away":
            self.away = True
        elif state == "playing":
            self.connected, self.away = True, False


def fail(code, status=409):
    return web.json_response({"error": code}, status=status)


def book_fields(book):
    # Never send GO!'s account data, URLs containing loan identifiers or arbitrary links.
    return {"id": book["id"], "title": book["title"], "author": book.get("author") or "",
            "cover": catalogue.cover_url(book.get("cover") or ""),
            "url": catalogue.work_url(book["id"])}


async def player_state(page):
    # The visible Danish controls are under the player's open shadow root.
    button = page.locator(f"{PLAY}, {PAUSE}").first
    if not await button.count():
        return {"loaded": False, "playing": False}
    playing = await button.get_attribute("aria-label", timeout=800) == "Pause"
    return {"loaded": True, "playing": playing, **await timeline.read(page)}


def finished(state):
    return bool(state.get("loaded") and not state["playing"] and state.get("duration")
                and state["position"] >= state["duration"] - .5)


async def press_pause(page):
    pause = page.locator(PAUSE)
    if await pause.count():
        await pause.first.click(timeout=2000)
        await pause.first.wait_for(state="hidden", timeout=2500)


class Shelf:
    def __init__(self, remote, send, bookmarks=None, *, profile=None):
        self.profile = profile = profile or PROFILES[0]
        self.peers = lambda: ()  # The other profiles' shelves, while in use.
        self.remote = remote
        self.cache = {}
        self.queue = BookQueue()
        self.library_revision = 0
        self.account = Account(profile.home)
        self.login_lock = asyncio.Lock()
        self.reported = None
        self.refresh_at = 0
        self.guest_at = 0
        self.suggestions = OrderedDict()
        self.hidden = set()
        self.opening = None
        self.open_lock = asyncio.Lock()
        self.prepared = None
        self.refresh_lock = asyncio.Lock()
        self.marks = bookmarks or Bookmarks(profile.home / "bookmarks.sqlite3")
        self.rescue = Rescue(self, send)
        self.pending = None
        self.queue_wait = None
        self.serial = 0
        self.sync_error = False
        self.forget()
        self.loading = self.moving = False
        self.cancelled = False

    def cancel_queue_wait(self):
        # Release the browser lock promptly even if a loan page has stalled.
        if self.queue_wait and not self.queue_wait.expired():
            self.queue_wait.reschedule(asyncio.get_running_loop().time())

    def intervene(self):
        self.serial += 1
        self.stopped = False
        self.handoff = None
        self.discard(self.prepared)
        self.rescue.cancel()

    def at_end(self, state):
        if self.replay_pending and self.last_point:
            # An abandoned open or move left the player somewhere arbitrary,
            # which says nothing while a saved place waits to be restored.
            return self.completed
        if finished(state):
            return True
        if not state.get("loaded") or state["playing"] or not state.get("duration") or state["position"] != 0:
            return False
        previous = self.last_seen or self.last_point
        return self.completed or bool(previous and previous["position"] > 0
                and timeline.same_duration(previous["duration"], state["duration"])
                and previous["position"] >= previous["duration"] - END_WINDOW)

    def complete(self, *, switching=False):
        if not self.completed:
            print("GO! book finished.")
            if not switching and not self.queue.failed:
                self.sleep_until = None
        self.completed = True
        if self.rescue.key:
            self.intervene()
        self.link.bind(None)

    def forget(self, *, switching=False):
        if not switching:
            self.queue.clear()
        if self.rescue.key:
            self.intervene()
        self.cleanup_pause = False
        self.handoff = None
        self.discard(self.prepared)
        self.paused_point = self.native = None
        self.current = None
        self.stopped = False
        self.timeline_id = secrets.token_hex(12)
        self.sleep_until = None

        self.link = SpeakerLink()
        self.edition = self.bound_page = self.bound_url = None
        self.last_point = self.protect_until = self.paused_at = None
        self.recap = REWIND
        self.completed, self.last_seen = False, None
        self.replay_pending = False
        self.last_write = 0
        self.was_playing = self.restore_error = self.save_error = self.need_pause = False

    def matches(self, page):
        return page is self.bound_page and page.url == self.bound_url

    def stale(self):
        return self.paused_at is not None and time.monotonic() - self.paused_at >= 1800

    def invalidate_library(self):
        self.library_revision += 1
        self.cache.clear()
        self.guest_at = 0

    def clear_library(self):
        self.cancel_queue_wait()
        self.invalidate_library()
        self.account.clear()
        self.queue.clear()

    def visible(self, page):
        # Firefox publishes a new page before new_page() returns it. Neither
        # the profile nor an uncommitted book may become the active player.
        return page not in self.hidden and (self.opening is None or page in self.opening)

    async def background_page(self):
        # Playwright can finish opening a tab after its caller times out.
        # Keep the visibility barrier in place until the tab is registered.
        opening = asyncio.create_task(self._open_hidden())
        try:
            return await asyncio.shield(opening)
        except asyncio.CancelledError:
            def discard(task):
                if not task.cancelled() and task.exception() is None:
                    asyncio.create_task(self.close_background(task.result()))
            opening.add_done_callback(discard)
            raise

    async def _open_hidden(self):
        async with self.open_lock:
            self.opening = self.remote.context.pages
            try:
                page = await self.remote.context.new_page()
                self.hidden.add(page)
                return page
            finally:
                self.opening = None

    async def close_background(self, page):
        with suppress(BrowserError):
            await page.close()
            self.hidden.discard(page)

    def discard(self, p):
        if p is None or p is not self.prepared:
            return
        self.prepared = None
        if p.stage:
            p.registered.set()
            p.stage_done.set()
            if p.binding and self.rescue.binding == p.binding:
                self.rescue.binding = None
            self.rescue.send("cancel", p.stage)
        if p.expiry:
            p.expiry.cancel()
        if p.page:
            # Closing the tab interrupts a pending goto. If new_page() is
            # still in progress, preload() will close the tab on arrival.
            asyncio.create_task(self.close_background(p.page))
            p.page = None

    def stage_reply(self, verb, key, value):
        p = self.prepared
        if not p or not p.stage or p.stage != key:
            return
        if (self.timeline_id == p.timeline and not p.away
                and time.monotonic() < p.expires and not p.stage_done.is_set()
                and (not self.sleep_until or time.time() < self.sleep_until)):
            if verb == "listening" and not p.registered.is_set():
                p.registered.set()
                return
            if verb == "skip" and p.pause_at is None and p.expected_pause is None:
                p.registered.set()
                p.stage_done.set()
                return
            if (verb == "staging" and p.expected_pause is None
                    and type(value) in (float, int) and 0 < value <= time.time() + 2
                    and (p.pause_at == value or p.pause_at is None and p.last < value)):
                p.expected_pause = value
                self.rescue.send("proceed", key)
                return
            if verb == "started" and p.expected_pause is not None:
                # The guard now recognises this one stream for read-only
                # checks. The usual arm after GO! Play replaces this binding.
                self.rescue.binding = p.binding = (p.timeline, p.output, key)
                p.stage_done.set()
                return
        self.discard(p)

    async def preload(self, p):
        # Navigation only. No account action, checkout or playback until
        # the user-selected speaker is connected and the ticket redeemed.
        try:
            page = await self.background_page()
            if self.prepared is not p:
                await self.close_background(page)
                return
            p.page = page
            url = loans.edition_url(p.book_id, p.edition)
            await page.goto(url, wait_until="commit", timeout=15000)
        except BrowserError:
            if p.page:
                failed, p.page = p.page, None
                await self.close_background(failed)

    def report(self, state):
        # Report transitions only, never titles, counts, URLs or browser errors.
        if state != self.reported:
            print("GO! shelf " + state + ".")
            self.reported = state

    async def library(self, force=False):
        # Keep the catalogue and loan discovery off the playback page. Reading
        # the shelf must never navigate, pause or take over a story.
        requested = time.monotonic()
        revision = self.library_revision
        async with self.refresh_lock:
            if revision != self.library_revision:
                raise loans.LoanError("refresh")
            # A phone opening during startup shares the in-flight profile
            # check, including its full wait for GO! to finish signing in.
            # Never reuse a guest result for a later visit or a forced refresh.
            if not force and self.guest_at >= requested:
                raise loans.LoanError("login")
            fresh = not force and requested - self.refresh_at < CACHE_SECONDS
            if self.cache and (self.refresh_at >= requested or fresh):
                return
            profile = await self.background_page()
            try:
                async with asyncio.timeout(45):
                    books = await loans.get_loans(profile)
                await self.remember_login(profile, revision)
                # The account may have changed during this read.
                if revision != self.library_revision:
                    raise loans.LoanError("refresh")
                self.cache = books
                if self.queue.reconcile(books):
                    self.cancel_queue_wait()
                self.guest_at = 0
                self.report("ready" if self.cache else "empty")
                self.refresh_at = time.monotonic()
            except loans.LoanError as err:
                if revision != self.library_revision:
                    raise
                if err.code == "login":
                    self.cancel_queue_wait()
                    self.account.clear()
                    self.cache.clear()
                    self.queue.clear()
                    self.guest_at = time.monotonic()
                    self.report("needs sign-in")
                elif err.code == "unmatched":
                    # GO! did show loans, so somebody is signed in.
                    await self.remember_login(profile, revision)
                    self.report("unmatched")
                else:
                    self.report("unavailable")
                raise
            except (BrowserError, TimeoutError, ValueError):
                self.report("unavailable")
                raise
            finally:
                await self.close_background(profile)

    async def remember_login(self, page, revision):
        """Keep the login confirmed on this page across restarts, unless it has ended meanwhile."""
        login = await loans.login(page)
        if revision != self.library_revision:
            raise loans.LoanError("refresh")
        self.account.save(login)
        await self.keep_login()

    async def keep_login(self):
        """Let the login outlive Firefox. The library can also send its cookie again without an end."""
        async with self.login_lock:
            if self.account.load():
                await self.remote.context.add_cookies(await lasting_cookies(self.remote.context))

    async def drop_login(self):
        """Forget the login. A profile read already under way must not bring it back."""
        async with self.login_lock:
            self.clear_library()
            await self.remote.context.clear_cookies()

    async def warm(self):
        try:
            await self.library()
        except loans.LoanError:
            pass  # Status already reported by library().
        except Exception:
            self.report("unavailable")

    def configuration(self):
        return dict(speakers=self.profile.display(ORIGIN), source=self.profile.source, profile=self.profile.id,
                    profiles=[dict(id=p.id, name=p.name) for p in PROFILES])

    async def books(self, request):
        if request.query.get("points") == "1":
            return web.json_response({"points": self.points()})
        try:
            force = request.query.get("refresh") == "1"
            # Paint the last successful shelf immediately, then revalidate
            # old lists in the background. Opening a book checks GO! again.
            if force or not self.cache:
                await self.library(force)
            return web.json_response({
                "books": [book_fields(book) for book in self.cache.values()],
                "points": self.points(), **self.configuration(),
                "refresh": time.monotonic() - self.refresh_at >= CACHE_SECONDS,
            })
        except loans.LoanError as err:
            return fail(err.code)
        except (BrowserError, TimeoutError, ValueError):
            return fail("library", 503)

    async def search(self, request):
        data = await self.remote.input_data(request)
        query, offset = data.get("query"), data.get("offset", 0)
        if not isinstance(query, str) or type(offset) is not int:
            return fail("query", 400)
        try:
            result = await catalogue.search(request.app[catalogue.CLIENT], query, offset)
        except ValueError:
            return fail("query", 400)
        except (catalogue.CatalogueError, TimeoutError):
            return fail("search", 503)
        for book in result["books"]:
            self.suggestions[book["id"]] = book
            self.suggestions.move_to_end(book["id"])
        while len(self.suggestions) > 240:
            self.suggestions.popitem(last=False)
        return web.json_response(result)

    def points(self):
        return {key: point for key, book in self.cache.items()
                if (point := self.marks.load(key, book["edition"]))}

    def loan_edition(self, book_id):
        return self.cache.get(book_id, {}).get("edition")

    def mark_key(self):
        if self.current and not self.current["sample"]:
            return self.current["id"], self.edition
        return None

    def can_queue(self, held=False):
        # held: the caller ends a held recovery, so the speaker that recovery
        # released and its own unfinished seek do not count against the book.
        return bool(self.mark_key() and (self.link.player or held) and not self.completed
                    and not self.loading and not self.prepared and (held or not self.restore_error))

    def valid_selection(self, data, page, held=False):
        if data["fromTimeline"] != self.timeline_id or not self.matches(page):
            return False
        # A failed handoff can be retried explicitly from the queue page.
        if self.can_queue(held):
            return True
        if not self.completed or not self.queue.failed or self.loading or self.prepared or not self.queue.items:
            return False
        first = self.queue.items[0]
        return first["id"] == data.get("id") and first["edition"] == self.loan_edition(first["id"])

    async def edit_queue(self, request):
        # No browser or speaker commands. Reject stale taps from another phone
        # without interrupting playback, a pending start or recovery.
        data = await self.remote.input_data(request)
        action, book_id = data.get("action"), data.get("id")
        if action not in ("add", "remove", "move") or not isinstance(book_id, str):
            return fail("queue", 400)
        if (self.loading or self.prepared or type(data.get("version")) is not int
                or data["version"] != self.queue.version
                or self.current and data.get("timelineId") != self.timeline_id):
            return fail("changed")
        if action == "add" and (not self.can_queue() or self.current["id"] == book_id
                                or not self.matches(self.remote.page)):
            return fail("changed")
        if action == "add" and book_id not in self.cache:
            return fail("refresh")
        if not self.queue.edit(action, book_id, self.cache.get(book_id), target=data.get("target")):
            return fail("changed")
        return web.json_response(self.queue.status())

    async def record(self, page, state=None, *, force=False, continuing=False):
        key = self.mark_key()
        if not self.current or page is not self.bound_page or self.restore_error or self.replay_pending:
            return
        if state is None:
            state = await player_state(page)
        if not state.get("loaded") or not state.get("duration"):
            return
        # Navigation can replace the player while its position is being read.
        if page.url != self.bound_url:
            return
        pos, duration = state["position"], state["duration"]
        if self.last_point and not timeline.same_duration(self.last_point["duration"], duration):
            self.save_error = True
            return
        # Some GO! players reset to zero at the end. Remember the last
        # moving time even between saves, including for unsaved previews.
        at_end = self.at_end(state)
        if at_end and not continuing:
            self.complete()
        elif state["playing"] and pos > 0:
            self.last_seen = {"position": pos, "duration": duration}
        if not key:
            return
        if not at_end and not force and self.last_point and not state["playing"] and not self.was_playing:
            # A parent can move the chapter slider while the player is paused.
            if abs(self.last_point["position"] - pos) < 1:
                return
            force = True
        immediate = at_end or force or (self.was_playing and not state["playing"])
        self.was_playing = state["playing"]
        if not immediate and time.monotonic() - self.last_write < 5:
            return
        # Do not let a transient zero or repeated Pause/Play erode a checkpoint.
        if not at_end and self.last_point and self.protect_until is not None:
            if self.protect_until - self.recap - 1 <= pos < self.protect_until:
                return
            self.protect_until = None
        if pos == 0 and self.last_point and not at_end:
            return
        if at_end:
            if not self.last_point:
                return
            ok = self.marks.clear(*key)
            if ok:
                self.last_point = None
        else:
            ok = self.marks.save(*key, state)
            if ok:
                self.last_point = {"position": pos, "duration": duration}
        self.save_error = not ok
        self.last_write = time.monotonic()

    async def pause(self, page):
        await press_pause(page)
        self.cleanup_pause = False
        if self.current and self.matches(page):
            state = await player_state(page)
            await self.record(page, state, force=True)
            if self.paused_at is None:
                self.paused_point = self.timeline_id, state.get("position"), state.get("duration")
        self.paused_at = self.paused_at or time.monotonic()

    def unchanged_pause(self, page, state, *, check_library=True):
        if (not self.current or not self.matches(page) or not self.paused_point
                or not state.get("duration") or state["playing"] or self.at_end(state)
                or self.completed or self.replay_pending or self.cleanup_pause or self.need_pause
                or self.restore_error or self.save_error or self.sync_error):
            return False
        if check_library and self.mark_key() and self.loan_edition(self.current["id"]) != self.edition:
            return False
        timeline_id, pos, duration = self.paused_point
        return (timeline_id == self.timeline_id and duration == state["duration"]
                and abs(pos - state["position"]) < 1)

    async def prepare(self, page, data, serial):
        output, intent = data["output"], data["intent"]
        book_id = data.get("id")
        binding = None
        if intent in ("loan", "preview"):
            if not isinstance(book_id, str) or not catalogue.WORK_ID.fullmatch(book_id):
                return fail("book", 400)
            if book_id not in (self.suggestions if intent == "preview" else self.cache):
                return fail("refresh")
        paused_id = data.get("pausedId")
        if paused_id:
            if (paused_id != self.timeline_id or not self.current or
                    data.get("sleepUntil") != self.sleep_until or self.link.player not in (output, None)):
                return fail("changed")
            same = (intent == "resume" or intent in ("loan", "preview")
                    and (book_id, intent == "preview") == (self.current["id"], self.current["sample"]))
            # Only the fast output has been tested after longer pauses. A different
            # selection always needs a new, explicit book-side command.
            reuse = output == FAST and intent in ("loan", "resume", "preview")
            limit = FAST_REUSE if reuse else QUICK_PAUSE
            monitor = self.rescue
            # An earlier Play with no speaker confirmation must not loop. A
            # subsequent explicit request may instead make a fresh connection.
            if ((same or reuse) and not self.native and self.link.held and self.link.player == output
                    and self.paused_at is not None and time.monotonic() - self.paused_at < limit
                    and self.unchanged_pause(page, await player_state(page))
                    and await monitor.confirm("paused", grace=.15)):
                if (serial != self.serial or self.sleep_until and time.time() >= self.sleep_until
                        or time.monotonic() - self.paused_at >= limit):
                    return fail("changed")
                if same and time.monotonic() - self.paused_at < QUICK_PAUSE:
                    # Only the subsequent speaker transition may play GO!.
                    self.native = serial, time.monotonic() + 4
                    return web.json_response({"native": True, "sleepUntil": self.sleep_until})
                binding = monitor.binding
        if serial != self.serial or self.sleep_until and time.time() >= self.sleep_until:
            return fail("changed")
        # A fresh load can echo Play before it is ready. Detach first, and
        # accept only the matching follow-up after the MA connection settles.
        self.link.bind(None)
        self.native = None
        await self.pause(page)
        if serial != self.serial:
            return fail("changed")
        p = self.prepared = Preparation(output, intent, book_id, self.timeline_id, binding=binding)
        p.expiry = asyncio.get_running_loop().call_later(20, self.discard, p)
        if intent == "resume" and self.current:
            p.edition = self.edition
        elif intent in ("loan", "restart") and isinstance(book_id, str):
            p.edition = self.loan_edition(book_id)
        if (intent in ("loan", "preview") and len(self.remote.tabs) == 1
                and (not self.current or self.current["id"] != book_id)):
            p.loading = asyncio.create_task(self.preload(p))
        reply = {"ticket": p.ticket, "reuse": bool(binding), "sleepUntil": self.sleep_until}
        if (data.get("stage") is True and output == FAST and not paused_id):
            p.stage = reply["stage"] = secrets.token_hex(12)
            self.rescue.send("stage", p.stage, self.sleep_until or 0)
            # Do not let HA's service event overtake the permission on the
            # monitor. A missing acknowledgement cannot authorise a hold.
            try:
                await asyncio.wait_for(p.registered.wait(), .4)
            except TimeoutError:
                self.discard(p)
            if p is not self.prepared:
                return fail("changed")
        return web.json_response(reply)

    async def native_resume(self, page):
        (serial, until), self.native = self.native, None
        monitor = self.rescue
        if self.serial != serial:
            raise InterruptedError
        # MA can lead the native HA and raw Cast events. Wait only for this
        # session, before clicking or arming, never for a replacement stream.
        if time.monotonic() >= until or not await monitor.confirm("playing", grace=.8):
            raise InterruptedError

        def verify():
            if (serial != self.serial or not self.unchanged_pause(page, state)
                    or time.monotonic() >= until or self.sleep_until and time.time() >= self.sleep_until):
                raise InterruptedError

        state = await player_state(page)
        verify()
        try:
            await play_if_current(page, self.sleep_until)
            if not await monitor.confirm("playing"):
                raise InterruptedError
            verify()
        except (BrowserError, InterruptedError):
            self.cleanup_pause = True
            await undo_play(page)
            raise
        self.paused_at = None
        self.was_playing = True
        self.last_seen = None
        print("GO! resumed on existing Cast session.")

    async def reposition(self, page, target, *, play, check=None):
        """Only explicit shelf controls may replace a saved point with zero."""
        self.timeline_id = secrets.token_hex(12)
        await press_pause(page)
        self.paused_at = time.monotonic()
        self.was_playing = False
        # A failed or unconfirmed move must not leak into a later checkpoint.
        # While its request runs it is a move under way, which a newer tap may end.
        self.restore_error = self.moving = True
        state = await timeline.wait_ready(page)
        duration = state["duration"]
        if (not self.matches(page) or target > duration or
                self.last_point and not timeline.same_duration(self.last_point["duration"], duration)):
            raise loans.LoanError("restore")
        point = {"position": target, "duration": duration}
        if not await timeline.seek(page, point, rewind=0):
            await press_pause(page)
            raise loans.LoanError("restore")
        if not self.matches(page) or page is not self.remote.page:
            raise loans.LoanError("restore")
        if check:
            try:
                await check()
            except loans.LoanError:
                # An abandoned move is no failed one. The saved point stands.
                self.restore_error, self.replay_pending = False, bool(self.mark_key())
                raise
        self.completed = False
        self.last_seen = self.protect_until = None
        self.replay_pending = False
        key = self.mark_key()
        at_end = target >= duration - .5
        if key:
            saved = self.marks.clear(*key) if at_end else self.marks.save(*key, point)
            self.save_error = not saved
            if not saved:
                raise loans.LoanError("save")
            self.last_point = None if at_end else point
            self.last_write = time.monotonic()
        self.restore_error = False
        if at_end:
            self.complete()
            return
        # Speaker events can arrive while GO! applies the slider change.
        def interrupted():
            return (self.cancelled or self.pending and self.pending.held or
                    self.sleep_until and time.time() >= self.sleep_until)

        if not play or interrupted():
            return
        try:
            await play_if_current(page, self.sleep_until)
            if check:
                await check()
            if interrupted():
                await press_pause(page)
                return
        except (BrowserError, InterruptedError, loans.LoanError):
            self.cleanup_pause = True
            await undo_play(page)
            raise loans.LoanError("player") from None
        self.paused_at = None
        self.was_playing = True

    async def ensure_playing(self, page, check):
        await page.locator(f'{PAUSE}, {PLAY}:enabled:not([aria-disabled="true"])').first.wait_for(timeout=3000)
        if check:
            await check()
        if not await page.locator(PAUSE).count():
            await play_if_current(page, self.sleep_until)
        if self.sleep_until and time.time() >= self.sleep_until:
            raise InterruptedError
        if check:
            await check()

    async def resume(self, page, *, fresh=False, restart=False, check=None):
        if self.restore_error or (self.current and not self.matches(page)):
            raise loans.LoanError("restore")
        if restart:
            await self.reposition(page, 0, play=True, check=check)
            return
        key = self.mark_key()
        long_break = self.paused_at is not None and time.monotonic() - self.paused_at >= QUICK_PAUSE
        if key and (fresh or long_break or self.replay_pending) and self.last_point:
            await press_pause(page)
            # If seeking cannot be verified leave the saved point intact.
            self.restore_error = True
            if not await timeline.seek(page, self.last_point, rewind=REWIND):
                await press_pause(page)
                raise loans.LoanError("restore")
            self.restore_error = False
            self.protect_until, self.recap = self.last_point["position"], REWIND
        if self.cancelled or self.pending and self.pending.held:
            return
        try:
            await self.ensure_playing(page, check)
        except (InterruptedError, loans.LoanError):
            self.cleanup_pause = True
            await undo_play(page)
            raise loans.LoanError("changed") from None
        except BrowserError:
            self.cleanup_pause = True
            await undo_play(page)
            self.restore_error = bool(key)  # next cover tap opens a fresh player
            raise
        self.paused_at = None
        self.was_playing = True
        self.completed, self.last_seen = False, None
        self.replay_pending = False

    async def start(self, page, book_id, sample, *, restart=False, prepared=None):
        if not isinstance(book_id, str) or not catalogue.WORK_ID.fullmatch(book_id):
            return fail("book", 400)
        book = (self.suggestions if sample else self.cache).get(book_id)
        if (not book and sample and prepared and prepared.intent == "resume" and self.current
                and self.current["sample"] and self.current["id"] == book_id and self.matches(page)):
            book = self.current
        if not book:
            return fail("refresh")
        edition = None if sample else book["edition"]
        serial, stop_at = self.serial, self.sleep_until

        async def check():
            if prepared and prepared.binding:
                if not await self.rescue.confirm("playing", binding=prepared.binding):
                    raise loans.LoanError("changed")
            if (serial != self.serial or self.cancelled or self.pending and self.pending.held
                    or stop_at and time.time() >= stop_at
                    or prepared and time.monotonic() >= prepared.expires
                    or not sample and edition != self.loan_edition(book_id)):
                raise loans.LoanError("changed")

        if prepared and not sample and prepared.edition != edition:
            return fail("changed")
        same = (self.current and self.current["id"] == book_id and self.current["sample"] == sample
                and self.edition == edition and self.matches(page))
        if same and not self.restore_error and not self.stale():
            state = await player_state(page)
            if state["loaded"]:
                await self.resume(page, restart=restart or self.at_end(state), check=check)
                return
        await self.pause(page)
        if not sample:
            try:
                saved = self.marks.load(book_id, edition, strict=True)
            except OSError:
                return fail("restore")
        navigated = bool(prepared and prepared.page)
        await check()
        if navigated:
            if (page is not self.remote.page or len(self.remote.tabs) != 1
                    or prepared.page.url != loans.edition_url(book_id, edition)):
                return fail("changed")
            # Only now replace the paused player. Until this point Stop,
            # cancellation or a failed speaker load leaves the old tab intact.
            previous = page
            page, prepared.page = prepared.page, None
            self.hidden.remove(page)
            await previous.close()
        # The sleep timer is a bedtime. It outlives the book, even if this open fails.
        deadline = self.sleep_until
        self.forget(switching=True)
        self.sleep_until = deadline
        if sample:
            if not navigated:
                await page.goto(catalogue.work_url(book_id), wait_until="commit", timeout=10000)
            preview = page.get_by_role("button", name="Prøv lydbog", exact=True).first
            await preview.wait_for()
            await check()
            if page.url != catalogue.work_url(book_id):
                return fail("changed")
            await preview.click(timeout=5000)
            await page.locator(f"{PLAY}, {PAUSE}").first.wait_for(timeout=10000)
        else:
            await loans.open_loan(page, book_id, edition, navigated=navigated, check=check)
        self.current = {**book_fields(book), "sample": sample}
        # Even if the speaker pauses during mounting, this loan is now the
        # active selection. A subsequent native resume must not queue it again.
        self.queue.selected(self.current)
        self.bound_page, self.bound_url = page, page.url
        self.edition = edition
        if not sample:
            self.last_point = saved
        if prepared:
            try:
                await check()
            except loans.LoanError:
                # Stop or a newer choice is no failed restore. Hold the saved
                # point until the next Play has moved this player to it.
                self.replay_pending = bool(self.mark_key())
                await press_pause(page)
                self.paused_at = time.monotonic()
                raise
        await self.resume(page, fresh=True, restart=restart, check=check)

    async def refusal(self, action, data):
        """Refuse here what the locked handler would refuse, before the caller intervenes.

        A refused request changes nothing, not even monitoring, a recovery or a waiting ticket.
        """
        output, book_id = data.get("output"), data.get("id")
        intent = data.get("intent") if action == "prepare" else action
        page = state = None
        serial = self.serial
        with suppress(BrowserError, TimeoutError):
            page = self.remote.page
            if action in ("seek", "release") or action == "timer" and data["minutes"]:
                # Bounded: a valid request must still cancel a recovery promptly.
                # Without a reading, the locked handler decides as before.
                # A move without one is refused, so give a busy browser longer.
                async with asyncio.timeout(2 if action == "release" else .5):
                    state = await player_state(page)
        latest = None
        with suppress(BrowserError):
            latest = self.remote.page
        if latest is not page:
            # Another tab took over during the reading, or none is left. The locked handler decides.
            page, state = latest, None
        # No await below: the caller intervenes on exactly the state checked here.
        moved = page is not None and not self.matches(page)
        # As after intervene(): cancelling a held recovery releases its speaker
        # and ends its own seek, which is all that marks the place unrestored
        # or hides the time bar meanwhile.
        held = self.rescue.held
        bound = None if held else self.link.player
        unrestored = self.restore_error and not held
        if action == "release":
            # Another phone, a tap or the timer may have acted since this phone last looked.
            seen = None if page is None or moved else self.timeline_id
            linked = self.prepared.output if self.prepared else bound
            if (serial != self.serial or self.loading or data.get("timelineId") != seen
                    or data.get("sleepUntil") != self.sleep_until or linked not in (output, None)
                    or not state or state["playing"] != data.get("playing")):
                return fail("changed")
        if "handoff" in data and (not self.handoff or data["handoff"] != self.handoff):
            # Each move allows one automatic start. Any later command or timer revokes it.
            return fail("changed")
        if action == "timer" and state and not state["loaded"]:
            return fail("book")
        if action == "seek":
            if (self.loading or not self.current or moved or unrestored
                    or data.get("timelineId") != self.timeline_id or bound and output != bound):
                return fail("changed")
            duration = state and state.get("duration")
            if held and not duration:
                # The shelf knows the length from recovery's pause or the saved place.
                duration = (self.paused_point and self.paused_point[2]
                            or self.last_point and self.last_point["duration"])
            if (data["position"] > duration) if duration else (state and not held):
                return fail("position", 400)
        if "fromTimeline" in data and (not page or not self.valid_selection(data, page, held)):
            return fail("changed")
        if action == "prepare" and self.sleep_until and time.time() >= self.sleep_until:
            return fail("changed")
        if action == "resume" and self.mark_key():
            if moved:
                return fail("refresh")
            intent, book_id = "loan", self.current["id"]
        elif action == "resume" and (unrestored and not self.moving or self.current and moved):
            # A move still under way is ended by this request, not a failed one.
            return fail("restore")
        if intent in ("loan", "preview") or action == "restart":
            if not isinstance(book_id, str) or not catalogue.WORK_ID.fullmatch(book_id):
                return fail("book", 400)
            sample = intent == "preview" or action == "restart" and data["sample"]
            if book_id not in (self.suggestions if sample else self.cache):
                return fail("refresh")
        paused_id = data.get("pausedId")
        if action == "prepare" and paused_id and (
                paused_id != self.timeline_id or not self.current
                or data.get("sleepUntil") != self.sleep_until or bound not in (output, None)):
            return fail("changed")

    async def play(self, request):
        data = await self.remote.input_data(request)
        action = data.get("action")
        output = data.get("output")
        starting = action in START_ACTIONS
        if action == "prepare" and data.get("intent") not in START_ACTIONS:
            return fail("action", 400)
        if (starting or action == "prepare" or output is not None) and output not in self.profile.players:
            return fail("speaker", 400)
        if not starting and action not in ("prepare", "seek", "pause", "stop", "release", "timer"):
            return fail("action", 400)
        target = data.get("position")
        if action == "seek":
            if type(target) not in (int, float) or not 0 <= target < math.inf:
                return fail("position", 400)
            if self.loading or data.get("timelineId") != self.timeline_id:
                return fail("changed")
        if action == "restart" and type(data.get("sample")) is not bool:
            return fail("book", 400)
        minutes = data.get("minutes")
        if action == "timer" and (type(minutes) is not int or minutes not in (0, 15, 30, 45, 60)):
            return fail("timer", 400)
        if action == "prepare" and data.get("pausedId"):
            if self.native and self.native[0] == self.serial and time.monotonic() < self.native[1]:
                return fail("changed")
            # Pause can reach the phone just before the speaker report.
            serial = self.serial
            until = time.monotonic() + .25
            while (self.link.player == output and not self.link.held and self.paused_at
                   and time.monotonic() < until):
                await asyncio.sleep(.025)
            if serial != self.serial and not self.link.held:
                return fail("changed")
        p, held = None, False
        if "ticket" in data:
            p = self.prepared
            if (not p or data["ticket"] != p.ticket or output != p.output or action != p.intent
                    or data.get("id") != p.book_id or self.timeline_id != p.timeline):
                return fail("changed")
            if p.stage:
                try:
                    async with asyncio.timeout(STAGE_TIMEOUT):
                        await p.stage_done.wait()
                except TimeoutError:
                    self.discard(p)
                if self.prepared is not p:
                    return fail("changed")
            if p.loading:
                await asyncio.shield(p.loading)
            # The frontend may see the new stream before the speaker report.
            until = time.monotonic() + 1
            while p is self.prepared and p.away and time.monotonic() < min(until, p.expires):
                await asyncio.sleep(.025)
            if p is not self.prepared or p.away or time.monotonic() >= p.expires:
                self.discard(p)
                return fail("changed")
        else:
            error = await self.refusal(action, data)
            if error is not None:
                return error
            # Ending a held recovery leaves its speaker released and its seek
            # unfinished. The locked handler must not take those for a change.
            held = self.rescue.held
            self.intervene()
        serial = self.serial
        revision = self.rescue.revision
        if action in ("pause", "stop") and self.loading:
            self.cancelled = True
        async with self.remote.lock:
            # Keep observing the ticket while queued behind an earlier
            # browser command. Transfer to pending with no await in between.
            if p:
                if p is not self.prepared:
                    return fail("changed")
                if p.binding and not await self.rescue.confirm("playing", grace=.8, binding=p.binding):
                    self.discard(p)
                    return fail("changed")
                if (p is not self.prepared or p.away or time.monotonic() >= p.expires
                        or self.timeline_id != p.timeline or serial != self.serial):
                    self.discard(p)
                    return fail("changed")
                self.prepared = None
                p.expiry.cancel()
            page = self.remote.page
            try:
                if "fromTimeline" in data and not p and (
                        serial != self.serial or not self.valid_selection(data, page, held)):
                    return fail("changed")
                if (action == "prepare" or p) and (serial != self.serial or
                        self.sleep_until and time.time() >= self.sleep_until):
                    return fail("changed")
                if action == "seek":
                    if (not self.current or not self.matches(page) or self.restore_error or
                            data.get("timelineId") != self.timeline_id or
                            self.link.player and output != self.link.player):
                        return fail("changed")
                    # Capture Stop and speaker taps even during the first DOM read.
                    self.loading = True
                    self.pending = self.link
                    state = await player_state(page)
                    until = time.monotonic() + 2
                    while (held and not state.get("duration") and serial == self.serial
                            and time.monotonic() < until):
                        # The seek of the recovery just ended can hide the time bar a moment longer.
                        await asyncio.sleep(.1)
                        state = await player_state(page)
                    if serial != self.serial and not state.get("duration"):
                        # Never keep a later Stop or sign-out waiting for the time bar.
                        return fail("changed")
                    if not state.get("duration") or target > state["duration"]:
                        return fail("position", 400)
                    play = (state["playing"] and not self.cleanup_pause and not self.need_pause
                            and not self.link.expired())
                    await self.reposition(page, target, play=play)
                elif starting:
                    self.native = None
                    self.loading = True
                    self.cancelled = False
                    self.pending = SpeakerLink()
                    self.pending.bind(output)
                    if action == "resume" and (self.mark_key() or p and p.binding):
                        # Require a current loan and re-open stale playback sessions.
                        if not self.current or not self.matches(page):
                            return fail("refresh")
                        action = "preview" if self.current["sample"] else "loan"
                        data = {"id": self.current["id"]}
                    if action == "resume":
                        await self.resume(page)
                    else:
                        sample = action == "preview" or (action == "restart" and data["sample"])
                        error = await self.start(page, data.get("id"), sample, restart=action == "restart",
                                                 prepared=p)
                        if error is not None:
                            return error
                    self.need_pause = self.cleanup_pause = False
                    self.sync_error = False
                    self.link = self.pending
                    if self.cancelled or self.link.held:
                        await self.pause(self.remote.page)
                    if self.was_playing:
                        self.queue.failed = False
                elif action == "prepare":
                    return await self.prepare(page, data, serial)
                elif action in ("pause", "stop", "release"):
                    if action == "release":
                        # A Stop or tap ahead of this move in line has now taken effect.
                        playing = (await player_state(page))["playing"]
                        # Ending a held recovery asks for the pause this move makes anyway.
                        if playing != data["playing"] or playing and (
                                self.cleanup_pause and not held or self.need_pause):
                            return fail("changed")
                    if action == "stop":
                        self.queue.clear()
                        self.link.bind(None)
                        self.sleep_until = None
                    if action != "pause":
                        # The timer tick retries if GO! fails to pause a book nobody can hear.
                        self.cleanup_pause = True
                    await self.pause(page)
                    if action == "release":
                        # Before the old speaker reports away, which would clear the queue.
                        # A tap there still counts until now. See speaker_event.
                        self.link.bind(None)
                    if (action == "release" and self.mark_key() and self.last_point
                            and not (self.completed or self.restore_error or self.save_error)):
                        # The next speaker never got the last seconds buffered on this one.
                        self.replay_pending = True
                    self.stopped = action == "stop" and serial == self.serial
                    if action == "release" and serial == self.serial:
                        self.handoff = secrets.token_hex(12)
                elif action == "timer":
                    if minutes and not (await player_state(page))["loaded"]:
                        return fail("book")
                    self.sleep_until = time.time() + minutes * 60 if minutes else None
            except loans.LoanError as err:
                return fail(err.code)
            except (BrowserError, TimeoutError):
                return fail("preview" if action == "preview" else "player", 503)
            finally:
                # A place this request leaves unrestored is a failed move from here on.
                self.moving = False
                if p and p.page:
                    await self.close_background(p.page)
                self.loading = False
                self.pending = None
                cancelled, self.cancelled = self.cancelled, False
            if (self.rescue.revision == revision and
                    (starting or action in ("timer", "seek")) and not cancelled):
                self.rescue.arm(continuous=action == "timer")
                if starting or action == "seek":
                    await self.rescue.publish_title(timing_only=not starting)
            return await self.remote.status(request)

    def taken_over(self, player):
        # A takeover can idle the speaker before the new source connects.
        # Keep the interrupted profile's queue throughout the other start.
        return any(player == (peer.prepared.output if peer.prepared else (peer.pending or peer.link).player)
                   for peer in self.peers())

    def capture_speaker(self, message):
        # Capture Pause and Stop immediately, even when an earlier tap
        # is still waiting for the browser to finish loading a book.
        stamp = message["at"]
        # Decide on arrival. Another profile can stop before the browser lock is free.
        message["taken"] = message["state"] == "away" and self.taken_over(message["player"])
        if self.prepared:
            self.prepared.observe(message)
            if self.prepared.stage and not self.prepared.expires:
                self.discard(self.prepared)
        if (self.rescue.held and message["player"] == self.rescue.player
                and (message["state"] == "paused" or
                     (message["state"] == "away" and self.link.player == self.rescue.player))
                and stamp > self.link.last):
            self.intervene()
        if self.pending:
            event = self.pending.accept(message)
            if event == "pause":
                self.pending.held = True
            elif event == "detach":
                if self.queue_wait and not message["taken"]:
                    self.queue.clear()
                self.cancelled = True
            if event in ("pause", "detach"):
                self.cancel_queue_wait()
            return False
        return self.link.player == message["player"]

    async def speaker_event(self, message):
        # Only the already-open book on the selected speaker can respond.
        async with self.remote.lock:
            held = self.link.held
            event = self.link.accept(message)
            if message["state"] == "paused" and not self.link.player:
                # Paused by hand just before the book let go. It must not play on elsewhere.
                self.handoff = None
            if not event or not self.current or self.restore_error:
                return
            page = self.bound_page
            if page is None or page.is_closed() or page.url != self.bound_url:
                self.link.bind(None)
                return
            try:
                if self.sleep_until and time.time() >= self.sleep_until:
                    self.link.bind(None)
                    await self.pause(page)
                    self.sleep_until = None
                elif event == "detach" and not held and self.rescue.key:
                    self.rescue.hold(detached=not message["taken"])
                elif event in ("pause", "detach"):
                    if event == "detach" and not message["taken"]:
                        self.queue.clear()
                    if held and event == "pause" and message["before"] == "snapshot":
                        return
                    self.intervene()
                    if not held:
                        await self.pause(page)
                        self.link.held = event == "pause"
                        print("GO! paused with speaker.")
                elif event == "resume" and self.remote.page is page:
                    state = await player_state(page)
                    if self.at_end(state):
                        await self.record(page, state, force=True)
                        if self.link.player:
                            self.complete()
                        return
                    if not state["loaded"]:
                        return
                    native = self.native is not None
                    continuous = (self.paused_at is not None
                                  and time.monotonic() - self.paused_at < QUICK_PAUSE
                                  and self.unchanged_pause(page, state))
                    if native:
                        await self.native_resume(page)
                    else:
                        await self.resume(page)
                    self.rescue.arm(resumed=native or continuous)
                    if not (native or continuous):
                        await self.rescue.publish_title(timing_only=True)
                    print("GO! resumed with speaker.")
            except (BrowserError, TimeoutError, loans.LoanError, InterruptedError):
                self.link.bind(None)
                self.need_pause = True
                print("GO! speaker control unavailable.")

    async def advance_queue(self, previous, state):
        """Continue once on the same live source. Never load or resume a speaker."""
        item = self.queue.items[0]
        book_id, edition = item["id"], item["edition"]
        monitor, binding = self.rescue, self.rescue.binding
        serial, deadline = self.serial, self.sleep_until
        page = None
        self.pending = self.link
        self.loading = True

        def verify():
            if (serial != self.serial or self.cancelled or monitor.held
                    or monitor.key != binding[2] or self.pending.held or self.pending.expired()
                    or self.pending.player != binding[1] or deadline and time.time() >= deadline
                    or self.remote.page is not previous or not self.matches(previous)
                    or not self.queue.items or self.queue.items[0] is not item
                    or self.current["id"] == book_id or self.loan_edition(book_id) != edition):
                raise loans.LoanError("changed")

        async def check():
            verify()
            if not await monitor.confirm("playing", grace=.8, binding=binding):
                raise loans.LoanError("changed")
            verify()

        try:
            # Finalise the bookmark without retiring the current stream or bedtime.
            await self.record(previous, state, continuing=True)
            if self.save_error or not binding or binding[:2] != (self.timeline_id, self.link.player):
                raise InterruptedError
            verify()
            saved = self.marks.load(book_id, edition, strict=True)
            page = await self.background_page()
            try:
                async with asyncio.timeout(min(45, deadline - time.time()) if deadline else 45) as wait:
                    self.queue_wait = wait
                    await check()
                    await loans.open_loan(page, book_id, edition, navigated=False, check=check)
                    target = saved
                    if not target:
                        # GO! can remember the last few seconds of a finished
                        # loan even after the shelf has cleared its bookmark.
                        # Keep a genuine mid-book position and always honour
                        # an explicit shelf bookmark, even near the end.
                        point = await timeline.wait_ready(page)
                        if point["position"] > 0 and point["duration"] - point["position"] <= END_WINDOW:
                            target = dict(point, position=0)
                    if target:
                        await press_pause(page)
                        await check()
                        if not await timeline.seek(page, target, rewind=REWIND):
                            raise loans.LoanError("restore")
                    await self.ensure_playing(page, check)
                    if page.url != loans.edition_url(book_id, edition):
                        raise InterruptedError
            finally:
                self.queue_wait = None
            # Commit without an await. Until here the old, finished book stays
            # visible and closing the private tab rolls back even a late Play.
            self.forget(switching=True)
            self.link, self.sleep_until = self.pending, deadline
            self.hidden.add(previous)
            self.hidden.remove(page)
            self.bound_page, self.bound_url = page, page.url
            self.current = {**book_fields(self.cache[book_id]), "sample": False}
            self.edition, self.last_point = edition, saved
            self.protect_until = saved["position"] if saved else None
            self.was_playing, self.sync_error = True, False
            self.queue.selected(self.current)
            page = None
        except (BrowserError, loans.LoanError, OSError, TimeoutError, InterruptedError):
            expired = deadline and time.time() >= deadline
            self.queue.failed = bool(self.queue.items and serial == self.serial
                                     and not self.pending.held and not expired)
            self.complete(switching=serial != self.serial and not self.cancelled and not expired)
            return
        finally:
            if page is not None:
                await self.close_background(page)
            self.pending = None
            self.loading = self.cancelled = False
        monitor.arm()
        await self.close_background(previous)
        await monitor.publish_title()

    async def check_timer(self):
        async with self.remote.lock:
            expired = self.sleep_until and time.time() >= self.sleep_until
            if expired or self.cleanup_pause or self.need_pause or self.link.expired():
                if expired:
                    print("GO! sleep timer expired.")
                elif self.link.expired():
                    print("GO! speaker reports timed out.")
                if expired or self.need_pause or self.link.expired() or self.rescue.key:
                    self.intervene()
                # Otherwise this only finishes the pause of a recovery that a
                # request has ended. That request may be next in line.
                if self.link.expired() or self.need_pause:
                    self.sync_error = True
                self.link.bind(None)
                self.need_pause = True
                try:
                    await self.pause(self.remote.page)
                except BrowserError:
                    self.sync_error = True
                    return  # retry on next tick, without logging page content
                self.need_pause = False
                if expired:
                    self.sleep_until = None
                return
            if self.current and not self.restore_error and not self.rescue.held:
                try:
                    page = self.remote.page
                    if not self.matches(page):
                        return
                    serial = self.serial
                    state = await player_state(page)
                    # Only the regular tick can advance. Pause, Stop, seek,
                    # recovery and shutdown checkpoints never start a book.
                    if (self.queue.items and self.can_queue() and self.was_playing and self.at_end(state)
                            and serial == self.serial and not self.rescue.held
                            and not (self.sleep_until and time.time() >= self.sleep_until)):
                        if self.rescue.tracking():
                            await self.advance_queue(page, state)
                            return
                        self.queue.failed = True
                    await self.record(page, state)
                    if not self.rescue.held:
                        self.rescue.observe(state)
                except BrowserError:
                    pass

    async def checkpoint(self):
        if self.mark_key() and self.bound_page and not self.bound_page.is_closed():
            try:
                await self.record(self.bound_page, force=True)
            except BrowserError:
                return False
        return not self.save_error
