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

from browser import DIALOG
import catalogue
from errors import ShelfError
from settings import FAST, PROFILES, ORIGIN
import timeline
from timeline import PAUSE, PLAY, Rest, press_pause, wait_until
from bookmarks import Bookmarks
from book_queue import BookQueue
from speaker_sync import SpeakerLink
from rescue import Rescue, play_if_current, undo_play

REWIND = 5
END_WINDOW = 6
# HA noticed a speaker that left the Wi-Fi 13 and 17 s after its audio stopped.
OUTAGE_REWIND = 25
QUICK_PAUSE = 60
FAST_REUSE = 300
STAGE_TIMEOUT = 10
# How long the speaker may take, and how much longer while Firefox starts.
TICKET, COLD = 20, 15
CACHE_SECONDS = 180
START_ACTIONS = ("loan", "preview", "resume", "restart")


@dataclass
class Preparation:
    output: str
    intent: str
    book_id: str | None
    timeline: str
    asked: float
    ticket: str = field(default_factory=lambda: secrets.token_hex(12))
    expires: float = field(default_factory=lambda: time.monotonic() + TICKET)
    last: float = field(default_factory=time.time)
    connected: bool = False
    away: bool = False
    binding: tuple | None = None
    opening: asyncio.Task | None = None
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
        elif state == "paused" or (state == "away" and (self.connected or self.binding or self.stage and (
                # The load ends a story paused there. Any other end is that of the new stream.
                message["before"] != "paused" or self.pause_at is not None))):
            self.expires = 0
        elif state == "away":
            self.away = True
        elif state == "playing":
            self.connected, self.away = True, False


def fail(code, status=409):
    return web.json_response({"error": code}, status=status)


def over(loan):
    return bool(loan["end"] and time.time() >= loan["end"])


def book_fields(book):
    # Never send GO!'s account data, loan numbers or arbitrary links.
    return {"id": book["id"], "title": book["title"], "author": book.get("author") or "",
            "cover": catalogue.cover_url(book.get("cover") or ""),
            "url": catalogue.work_url(book["id"])}


@dataclass
class Opened:
    """A book in GO!'s player, paused at its place. Nobody has chosen it for the shelf yet."""
    book: dict
    sample: bool
    tab: object
    saved: dict | None


async def player_state(page):
    if page is None or isinstance(page, Rest):
        return {"loaded": bool(page and page.duration), "playing": False, **(await timeline.read(page) if page else {})}
    label, point = await timeline.look(page)
    return {"loaded": True, "playing": label == "Pause", **point} if label else {"loaded": False, "playing": False}


async def asking(page):
    """GO! has a question for the listener. Nobody can answer it here, and nothing may play past it."""
    return bool(await page.locator(DIALOG).count())


def finished(state):
    return bool(state.get("loaded") and not state["playing"] and state.get("duration")
                and state["position"] >= state["duration"] - .5)


class Shelf:
    def __init__(self, remote, send, library, bookmarks=None, *, profile=None):
        self.profile = profile = profile or PROFILES[0]
        self.peers = lambda: ()  # The other profiles' shelves, while in use.
        self.remote = remote
        self.go = library
        self.account = library.account
        self.cache = {}
        self.queue = BookQueue()
        self.library_revision = 0
        self.reported = None
        self.refresh_at = 0  # When GO! last told which loans there are. 0 while nobody knows.
        self.guest_at = 0
        self.suggestions = OrderedDict()
        self.prepared = None
        self.refresh_lock = asyncio.Lock()
        self.marks = bookmarks or Bookmarks(profile.home / "bookmarks.sqlite3")
        self.rescue = Rescue(self, send)
        self.pending = None
        self.waiting = None
        self.claim = None  # The book on its way into GO!'s tab, until it is selected or abandoned.
        self.chores = set()
        self.serial = 0
        self.latest = None  # The newest command from any phone.
        self.sync_error = False
        self.forget()
        self.loading = self.moving = self.advancing = False
        self.cancelled = False

    async def wait(self, work):
        """Wait for GO!'s player, but never past a newer command or the sleep timer."""
        task = asyncio.ensure_future(work)
        self.waiting = asyncio.shield(task)
        try:
            async with asyncio.timeout(max(0, self.sleep_until - time.time()) if self.sleep_until else None):
                return await self.waiting
        except BaseException as error:
            task.cancel()
            if isinstance(error, asyncio.CancelledError) and not asyncio.current_task().cancelling():
                raise ShelfError("changed") from None
            if isinstance(error, TimeoutError) and self.sleep_until and time.time() >= self.sleep_until:
                raise ShelfError("changed") from None
            raise
        finally:
            self.waiting = None

    def cancel_wait(self):
        # Release the lock promptly, also while Firefox starts or a loan page has stalled.
        if self.waiting:
            self.waiting.cancel()

    def later(self, work):
        """Finish something in the background, also when nobody waits for it."""
        task = asyncio.create_task(work)
        self.chores.add(task)
        task.add_done_callback(self.chores.discard)
        return task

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
        # The tab that holds this story, or a Rest. Never another book's player.
        self.page = self.bound_url = None
        self.loan = None  # The loan as it was on the shelf when it opened. None for a sample.
        self.last_point = self.protect_until = self.paused_at = None
        self.recap = REWIND
        self.completed, self.last_seen = False, None
        self.replay_pending = False
        self.last_write = 0
        self.was_playing = self.restore_error = self.save_error = self.need_pause = False

    def matches(self, page):
        return page is not None and page is self.page and page.url == self.bound_url

    @property
    def resting(self):
        return isinstance(self.page, Rest)

    def stale(self):
        """Only a player opened anew can go on. GO!'s sound addresses do not last for ever."""
        return self.resting or self.paused_at is not None and time.monotonic() - self.paused_at >= 1800

    def reusable(self, book, sample):
        """Whether GO!'s player already holds the book that is asked for. Another listener has another loan of it."""
        return bool(self.current and self.matches(self.page) and not self.restore_error and not self.stale()
                    and (self.current["id"], self.current["sample"]) == (book["id"], sample)
                    and (sample or self.loan["loan"] == book["loan"]))

    def lent(self):
        """Whether the current story is a sample or still a loan on this shelf. None while nobody knows."""
        if not self.loan:
            return True
        if over(self.loan):
            return False
        return any(book["loan"] == self.loan["loan"] for book in self.cache.values()) if self.refresh_at else None

    def invalidate_library(self):
        self.library_revision += 1
        self.cache.clear()
        self.refresh_at = self.guest_at = 0

    def clear_library(self):
        self.cancel_wait()
        self.invalidate_library()
        self.account.clear()
        self.queue.clear()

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
        if p.opening:
            self.abandon(p.opening)

    def stage_reply(self, verb, key, value):
        p = self.prepared
        if not p or not p.stage or p.stage != key:
            return
        if (self.timeline_id == p.timeline
                and time.monotonic() < p.expires and not p.stage_done.is_set()
                and (not self.sleep_until or time.time() < self.sleep_until)):
            if verb == "listening" and not p.registered.is_set():
                p.registered.set()
                return
            if verb == "skip" and p.pause_at is None and p.expected_pause is None:
                p.registered.set()
                p.stage_done.set()
                return
            if (verb == "staging" and not p.away and p.expected_pause is None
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

    def report(self, state):
        # Report transitions only, never titles, counts, addresses or replies.
        if state != self.reported:
            print("GO! shelf " + state + ".")
            self.reported = state

    async def library(self, force=False, *, renew=False):
        # Reading the shelf never pauses or takes over a story.
        requested = time.monotonic()
        revision = self.library_revision
        async with self.refresh_lock:
            if revision != self.library_revision:
                raise ShelfError("refresh")
            # A phone opening during startup shares the read already under way.
            # Never reuse a guest result for a later visit or a forced refresh.
            if not force and self.guest_at >= requested:
                raise ShelfError("login")
            fresh = not force and requested - self.refresh_at < CACHE_SECONDS
            if self.cache and (self.refresh_at >= requested or fresh):
                return
            try:
                async with asyncio.timeout(60 if renew else 20):
                    if renew:
                        await self.go.extend()
                    books = await self.go.loans()
                    known = self.account.load()
                    login = None if known and None not in known.values() else await self.go.login()
                # The account may have changed during this read.
                if revision != self.library_revision:
                    raise ShelfError("refresh")
                self.account.save(login)
                self.cache = books
                if self.queue.reconcile(books) and self.advancing:
                    self.cancel_wait()
                self.guest_at = 0
                self.report("ready" if self.cache else "empty")
                self.refresh_at = time.monotonic()
                # GO! may have renewed the login meanwhile.
                self.later(self.settle())
            except ShelfError as err:
                if revision != self.library_revision:
                    raise ShelfError("refresh") from None
                if err.code == "login":
                    self.cancel_wait()
                    self.account.clear()
                    self.cache.clear()
                    self.queue.clear()
                    self.refresh_at, self.guest_at = 0, time.monotonic()
                    self.report("needs sign-in")
                else:
                    self.report("unmatched" if err.code == "unmatched" else "unavailable")
                raise
            except TimeoutError:
                self.report("unavailable")
                raise ShelfError("library") from None

    async def leave(self):
        """Save the place, and end the current book and the Firefox that was signed in. Return whether it is saved."""
        async with self.remote.lock:
            saved = await self.checkpoint()
            self.forget()
            await self.remote.sleep(forget=True)
            return saved

    async def adopt(self, login):
        """Continue as the listener who has just logged in. A book already open plays on."""
        # A book on its way still belongs to the previous listener. It must not start as a loan of the next one.
        self.cancel_wait()
        self.discard(self.prepared)
        await self.go.adopt(login)
        self.account.clear()
        self.account.save(await self.go.login())
        self.later(self.settle())

    async def warm(self, *, renew=False):
        """Have the loans ready before somebody opens the shelf."""
        try:
            await self.library(renew, renew=renew)
        except Exception:
            pass  # Status already reported by library().

    async def stay(self):
        """Keep the listener signed in until they sign out."""
        if self.go.due:
            await self.warm(renew=True)

    def configuration(self):
        return dict(speakers=self.profile.display(ORIGIN), source=self.profile.source, profile=self.profile.id,
                    profiles=[dict(id=p.id, name=p.name) for p in PROFILES])

    def listing(self):
        return dict(books=[book_fields(book) for book in self.cache.values()], points=self.points(),
                    **self.configuration(), refresh=time.monotonic() - self.refresh_at >= CACHE_SECONDS)

    async def books(self, request):
        if request.query.get("points") == "1":
            return web.json_response({"points": self.points()})
        try:
            force = request.query.get("refresh") == "1"
            # Paint the last successful shelf immediately, then revalidate
            # old lists in the background. Opening a book checks GO! again.
            if force or not self.cache:
                await self.library(force)
                self.remote.expect()
            return web.json_response(self.listing())
        except ShelfError as err:
            return fail(err.code, 503 if err.code == "library" else 409)

    async def search(self, request):
        data = await self.remote.input_data(request)
        query, offset = data.get("query"), data.get("offset", 0)
        if not isinstance(query, str) or type(offset) is not int:
            return fail("query", 400)
        # A guest has no loans to wake GO!'s player for, but can still hear samples.
        self.remote.wake()
        try:
            result = await self.go.catalogue.search(query, offset)
        except ValueError:
            return fail("query", 400)
        except catalogue.CatalogueError:
            return fail("search", 503)
        for book in result["books"]:
            self.suggestions[book["id"]] = book
            self.suggestions.move_to_end(book["id"])
        while len(self.suggestions) > 240:
            self.suggestions.popitem(last=False)
        return web.json_response(dict(result, books=[book_fields(book) for book in result["books"]]))

    def points(self):
        return {key: point for key, book in self.cache.items() if (point := self.marks.load(book))}

    def loan_edition(self, book_id):
        return self.cache.get(book_id, {}).get("edition")

    def can_queue(self, held=False):
        # held: the caller ends a held recovery, so the speaker that recovery
        # released and its own unfinished seek do not count against the book.
        return bool(self.loan and (self.link.player or held) and not self.completed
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
                                or not self.matches(self.page)):
            return fail("changed")
        if action == "add" and book_id not in self.cache:
            return fail("refresh")
        if not self.queue.edit(action, book_id, self.cache.get(book_id), target=data.get("target")):
            return fail("changed")
        return web.json_response(self.queue.status())

    async def record(self, page, state=None, *, force=False, continuing=False):
        if not self.current or page is not self.page or self.restore_error or self.replay_pending:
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
        if not self.loan:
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
            ok = self.marks.clear(self.loan)
            if ok:
                self.last_point = None
        else:
            ok = self.marks.save(self.loan, state)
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
        if check_library and not self.lent():
            return False
        timeline_id, pos, duration = self.paused_point
        return (timeline_id == self.timeline_id and duration == state["duration"]
                and abs(pos - state["position"]) < 1)

    async def prepare(self, page, data, serial):
        asked = time.monotonic()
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
        browser = self.remote.wake()
        if not browser:
            return fail("player", 503)
        async with asyncio.timeout(10):
            await self.wait(browser.sound())
        if serial != self.serial or self.sleep_until and time.time() >= self.sleep_until:
            return fail("changed")
        # A fresh load can echo Play before it is ready. Detach first, and
        # accept only the matching follow-up after the MA connection settles.
        self.link.bind(None)
        self.native = None
        await self.pause(page)
        if serial != self.serial:
            return fail("changed")
        p = self.prepared = Preparation(output, intent, book_id, self.timeline_id, asked, binding=binding)
        if not browser.starting.done():
            p.expires += COLD
        p.expiry = asyncio.get_running_loop().call_at(p.expires, self.discard, p)
        # Open the book while the speaker connects. As in GO!'s own player, that
        # stops the listener's other devices. Play waits until the phone redeems
        # the ticket.
        sample = intent == "preview" or intent == "restart" and data.get("sample") is True
        if intent == "resume" and self.current:
            book_id, sample = self.current["id"], self.current["sample"]
        book = self.find(book_id, sample) if isinstance(book_id, str) else None
        if book and not self.reusable(book, sample):
            p.opening = self.begin(book, sample, restart=intent == "restart")
        reply = {"ticket": p.ticket, "reuse": bool(binding), "sleepUntil": self.sleep_until}
        if data.get("stage") is True and output == FAST and not binding:
            p.stage = reply["stage"] = secrets.token_hex(12)
            self.rescue.send("stage", p.stage, self.sleep_until or 0)
            # Do not let HA's service event overtake the permission on the
            # monitor. A missing acknowledgement cannot authorise a hold, so
            # the book starts without one.
            try:
                await asyncio.wait_for(p.registered.wait(), .4)
            except TimeoutError:
                self.rescue.send("cancel", p.stage)
                p.stage = None
                del reply["stage"]
            if p is not self.prepared:
                return fail("changed")
        return web.json_response(reply)

    async def native_resume(self, page, check):
        (serial, until), self.native = self.native, None
        monitor = self.rescue
        if self.serial != serial:
            raise InterruptedError
        # MA can lead the native HA and raw Cast events. Wait only for this
        # session, before clicking or arming, never for a replacement stream.
        if time.monotonic() >= until or not await monitor.confirm("playing", grace=.8):
            raise InterruptedError

        async def verify():
            await check()
            if (serial != self.serial or not self.unchanged_pause(page, state)
                    or self.sleep_until and time.time() >= self.sleep_until):
                raise InterruptedError

        state = await player_state(page)
        # Only the press has to be in time. GO! can react to it later.
        deadline = min(filter(None, (self.sleep_until, time.time() + until - time.monotonic())))
        try:
            await play_if_current(page, deadline, verify)
            if not await monitor.confirm("playing"):
                raise InterruptedError
            await verify()
        except (BrowserError, InterruptedError, ShelfError):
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
            raise ShelfError("restore")
        point = {"position": target, "duration": duration}
        if not await timeline.seek(page, point, rewind=0):
            await press_pause(page)
            raise ShelfError("restore")
        if not self.matches(page):
            raise ShelfError("restore")
        if check:
            try:
                await check()
            except ShelfError:
                # An abandoned move is no failed one. The saved point stands.
                self.restore_error, self.replay_pending = False, bool(self.loan)
                raise
        self.completed = False
        self.last_seen = self.protect_until = None
        self.replay_pending = False
        at_end = target >= duration - .5
        if self.loan:
            saved = self.marks.clear(self.loan) if at_end else self.marks.save(self.loan, point)
            self.save_error = not saved
            if not saved:
                raise ShelfError("save")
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

        async def wanted():
            if check:
                await check()
            if interrupted():
                raise InterruptedError

        if not play or interrupted():
            return
        try:
            try:
                await play_if_current(page, self.sleep_until, wanted)
                await wanted()
            except InterruptedError:
                if not interrupted():
                    raise
                await press_pause(page)
                return
        except (BrowserError, InterruptedError, ShelfError) as error:
            self.cleanup_pause = True
            await undo_play(page)
            raise ShelfError("session" if getattr(error, "code", None) == "session" else "player") from None
        self.paused_at = None
        self.was_playing = True

    async def ensure_playing(self, page, check):
        await wait_until(page.locator(f'{PAUSE}, {PLAY}:enabled:not([aria-disabled="true"])').count, 3)
        if not await page.locator(PAUSE).count():
            await play_if_current(page, self.sleep_until, check)
        if self.sleep_until and time.time() >= self.sleep_until:
            raise InterruptedError
        await check()

    async def resume(self, page, check, *, restart=False):
        if self.restore_error or (self.current and not self.matches(page)):
            raise ShelfError("restore")
        if restart:
            await self.reposition(page, 0, play=True, check=check)
            return
        long_break = self.paused_at is not None and time.monotonic() - self.paused_at >= QUICK_PAUSE
        if self.loan and (long_break or self.replay_pending) and self.last_point:
            await press_pause(page)
            # If seeking cannot be verified leave the saved point intact.
            self.restore_error = True
            if not await timeline.seek(page, self.last_point, rewind=REWIND):
                await press_pause(page)
                raise ShelfError("restore")
            self.restore_error = False
            self.protect_until, self.recap = self.last_point["position"], REWIND
        if self.cancelled or self.pending and self.pending.held:
            return
        try:
            await self.ensure_playing(page, check)
        except (InterruptedError, ShelfError) as error:
            self.cleanup_pause = True
            await undo_play(page)
            raise ShelfError(getattr(error, "code", "changed")) from None
        except BrowserError:
            self.cleanup_pause = True
            await undo_play(page)
            self.restore_error = bool(self.loan)  # next cover tap opens a fresh player
            raise
        self.paused_at = None
        self.was_playing = True
        self.completed, self.last_seen = False, None
        self.replay_pending = False

    def find(self, book_id, sample):
        """A book on the shelf or in the search results. A sample also after its search is gone."""
        if book := (self.suggestions if sample else self.cache).get(book_id):
            return book
        current = self.current
        return current if sample and current and current["sample"] and current["id"] == book_id else None

    def begin(self, book, sample, *, restart=False):
        """Open a book in the background. GO!'s tab is kept for it until it is selected, abandoned or has failed."""
        self.claim = opening = asyncio.create_task(self.open(book, sample, restart=restart))
        # Nobody may be waiting when it fails. Python would then log the error with GO!'s addresses.
        opening.add_done_callback(lambda task: (task.cancelled() or task.exception()) and self.abandon(task))
        return opening

    async def open(self, book, sample, *, restart=False):
        """Put a book in GO!'s player, paused at the place where it was left. The current story makes room for it."""
        saved = None
        if not sample:
            if over(book):
                raise ShelfError("ended")
            try:
                saved = self.marks.load(book, strict=True)
            except OSError:
                raise ShelfError("restore") from None
        browser = self.remote.wake()
        if not browser:
            raise BrowserError("Player unavailable")
        tab = await browser.ready()
        try:
            async with tab.lock:
                await self.rest()
                await tab.open(book, sample)
                page, target = tab.page, saved
                if not sample and (restart or not saved):
                    # GO! can remember the last few seconds of a finished loan
                    # even after the shelf has cleared its bookmark. Keep its
                    # place in the middle of a book.
                    point = await timeline.wait_ready(page)
                    if point["position"] > 0 and (restart or point["duration"] - point["position"] <= END_WINDOW):
                        target = dict(point, position=0)
                    else:
                        target = None
                if target and not await timeline.seek(page, target, rewind=REWIND):
                    raise ShelfError("restore")
                # Only the tap may start it, even if GO! should start its player by itself.
                await press_pause(page)
                tab.clean = True
                return Opened(book, sample, tab, saved)
        except BrowserError:
            self.later(browser.prove())
            raise

    async def arrival(self, opening):
        """Wait for a book that is on its way. GO! can also refuse it after its player is there."""
        opened = await self.wait(opening)
        opened.tab.stop(ready=True)
        return opened

    def abandon(self, opening):
        """Nobody waits for this book any more, or it could not be opened."""
        opening.cancel()
        if self.claim is opening:
            self.claim = None
            self.later(self.settle())

    async def settle(self):
        """Tidy up after the command under way. It can already have another book for GO!'s tab."""
        async with self.remote.lock:
            pass
        await self.tidy()

    async def tidy(self):
        """Have GO!'s page ready for the next book, unless it holds the current story or one on its way."""
        with suppress(BrowserError, TimeoutError):
            if browser := self.remote.browser:
                tab = await browser.ready()
                async with tab.lock:
                    if not self.claim and self.page is not tab.page and not tab.empty:
                        await tab.load()

    async def rest(self):
        """Let go of GO!'s player. The story stays on the shelf, paused at its place, until somebody plays it."""
        page = self.page
        if page is None or self.resting:
            return
        state, lost = {}, self.restore_error or self.replay_pending
        if self.matches(page) and not lost:
            with suppress(BrowserError, TimeoutError):
                async with asyncio.timeout(1):
                    state = await player_state(page)
            if page is not self.page:
                return
        # An abandoned move says nothing about the place. The bookmark does.
        place = (state if state.get("duration") else None if lost else self.last_seen) or self.last_point
        self.page = Rest(place["position"], place["duration"]) if place else Rest(0.0, 0.0)
        self.bound_url = self.page.url
        self.paused_at = self.paused_at or time.monotonic()
        self.was_playing = self.restore_error = self.replay_pending = False
        self.cleanup_pause = self.need_pause = False
        if self.link is not self.pending:
            self.link.bind(None)

    def select(self, opened):
        """Put a newly opened book in place of the current one."""
        # The sleep timer is a bedtime. It outlives the book.
        deadline = self.sleep_until
        self.forget(switching=True)
        self.claim = None
        self.sleep_until = deadline
        self.page = opened.tab.page
        self.bound_url = self.page.url
        self.current = {**book_fields(opened.book), "sample": opened.sample}
        # Even if the speaker pauses during the opening, this book is now the
        # active selection. A subsequent native resume must not queue it again.
        self.queue.selected(self.current)
        if not opened.sample:
            self.loan, self.last_point = opened.book, opened.saved
            self.protect_until = opened.saved and opened.saved["position"]
        self.paused_at = time.monotonic()

    async def start(self, page, book_id, sample, *, restart=False, prepared=None):
        if not isinstance(book_id, str) or not catalogue.WORK_ID.fullmatch(book_id):
            return fail("book", 400)
        book = self.find(book_id, sample)
        if not book:
            return fail("refresh")
        serial, stop_at = self.serial, self.sleep_until

        async def check():
            if prepared and prepared.binding:
                if not await self.rescue.confirm("playing", binding=prepared.binding):
                    raise ShelfError("changed")
            if (serial != self.serial or self.cancelled or self.pending and self.pending.held
                    or stop_at and time.time() >= stop_at
                    or prepared and time.monotonic() >= prepared.expires
                    or not sample and self.cache.get(book_id, {}).get("loan") != book["loan"]):
                raise ShelfError("changed")
            if not sample and over(book):
                raise ShelfError("ended")

        if self.reusable(book, sample):
            state = await player_state(page)
            if state["loaded"] and not await asking(page):
                await self.resume(page, check, restart=restart or self.at_end(state))
                return
        await self.pause(page)
        await check()
        opening = prepared and prepared.opening or self.begin(book, sample, restart=restart)
        if prepared:
            prepared.opening = None
        try:
            # Until this point Stop, cancellation or a failed speaker load
            # leaves the old story paused at its place.
            async with asyncio.timeout(60):
                opened = await self.arrival(opening)
            # The ticket can be for a loan that has since been returned, or was another listener's.
            if opened.sample != sample or not sample and opened.book["loan"] != book["loan"]:
                raise ShelfError("changed")
        except BaseException:
            self.abandon(opening)
            raise
        self.select(opened)
        try:
            if prepared or serial != self.serial:
                await check()
        except ShelfError:
            # Stop or a newer choice is no failed restore. Hold the saved
            # point until the next Play has moved this player to it.
            self.replay_pending = bool(self.loan)
            raise
        if restart:
            await self.reposition(self.page, 0, play=True, check=check)
        else:
            await self.resume(self.page, check)

    async def refusal(self, action, data):
        """Refuse here what the locked handler would refuse, before the caller intervenes.

        A refused request changes nothing, not even monitoring, a recovery or a waiting ticket.
        """
        output, book_id = data.get("output"), data.get("id")
        intent = data.get("intent") if action == "prepare" else action
        page, state = self.page, None
        serial = self.serial
        with suppress(BrowserError, TimeoutError):
            if action in ("seek", "release") or action == "timer" and data["minutes"]:
                # Bounded: a valid request must still cancel a recovery promptly.
                # Without a reading, the locked handler decides as before.
                # A move without one is refused, so give a busy browser longer.
                async with asyncio.timeout(2 if action == "release" else .5):
                    state = await player_state(page)
        if self.page is not page:
            # Another book took over during the reading. The locked handler decides.
            page, state = self.page, None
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
        if action == "resume" and self.loan:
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
            if not sample and over(self.cache[book_id]):
                return fail("ended")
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
            # The frontend may see the new stream before the speaker report.
            until = time.monotonic() + 1
            while p is self.prepared and p.away and time.monotonic() < min(until, p.expires):
                await asyncio.sleep(.025)
            if p is not self.prepared or p.away or time.monotonic() >= p.expires:
                self.discard(p)
                return fail("changed")
            began = time.monotonic()
        else:
            error = await self.refusal(action, data)
            if error is not None:
                return error
            # Ending a held recovery leaves its speaker released and its seek
            # unfinished. The locked handler must not take those for a change.
            held = self.rescue.held
            self.intervene()
            self.latest = data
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
            page = self.page
            try:
                if not p and (starting or action == "seek") and self.latest is not data:
                    return fail("changed")  # A newer command came while this one was in line.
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
                    if action == "resume":
                        # Require a current loan and re-open stale playback sessions.
                        if not self.current or not self.matches(page):
                            return fail("refresh")
                        action = "preview" if self.current["sample"] else "loan"
                        data = {"id": self.current["id"]}
                    sample = action == "preview" or (action == "restart" and data["sample"])
                    error = await self.start(page, data.get("id"), sample, restart=action == "restart", prepared=p)
                    if error is not None:
                        return error
                    self.need_pause = self.cleanup_pause = False
                    self.sync_error = False
                    self.link = self.pending
                    if self.cancelled or self.link.held:
                        await self.pause(self.page)
                    elif p:
                        print(f"GO! plays {time.monotonic() - p.asked:.1f} s after the phone asked. "
                              f"The speaker began after {began - p.asked:.1f} s.")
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
                    self.cleanup_pause = True  # The timer tick tries again if GO! does not pause.
                    await self.pause(page)
                    if action == "release":
                        # Before the old speaker reports away, which would clear the queue.
                        # A tap there still counts until now. See speaker_event.
                        self.link.bind(None)
                    if (action == "release" and self.loan and self.last_point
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
            except ShelfError as err:
                return fail(err.code)
            except (BrowserError, TimeoutError):
                return fail("preview" if action == "preview" else "player", 503)
            finally:
                # A place this request leaves unrestored is a failed move from here on.
                self.moving = False
                if p and p.opening:
                    self.abandon(p.opening)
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
            heard = self.pending.hear(message)
            if (heard and message["state"] == "playing" and self.link.held
                    and self.pending is self.link and not self.advancing):
                return True  # Somebody moves a paused story. It goes on from its new place.
            event = self.pending.accept(message)
            if event == "pause":
                self.pending.held = True
            elif event == "detach":
                if self.advancing and not message["taken"]:
                    self.queue.clear()
                self.cancelled = True
            if self.advancing and event in ("pause", "detach"):
                self.cancel_wait()
            return False
        return self.link.hear(message)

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
            page = self.page
            if self.resting or not self.matches(page) or page.is_closed():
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
                    if held and event == "pause":
                        return  # Somebody can have pressed Play on the phone since.
                    self.intervene()
                    if not held:
                        await self.pause(page)
                        self.link.held = event == "pause"
                        print("GO! paused with speaker.")
                elif event == "resume":
                    if self.lent() is False:
                        # The loan has ended, or somebody else has signed in. Only a tap on the shelf goes on.
                        self.link.bind(None)
                        return

                    async def check():
                        # A command from the phone is next in line, and sees to GO! itself.
                        if self.link.over(message):
                            raise InterruptedError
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
                        await self.native_resume(page, check)
                    else:
                        await self.resume(page, check)
                    self.cleanup_pause = False  # A Pause that had failed is over.
                    self.rescue.arm(resumed=native or continuous)
                    if not (native or continuous):
                        await self.rescue.publish_title(timing_only=True)
                    print("GO! resumed with speaker.")
            except (BrowserError, TimeoutError, ShelfError, InterruptedError):
                if event == "resume" and self.link.over(message) and not self.restore_error:
                    # That is no fault. GO! only has to be paused like the speaker. Its Pause is
                    # next in line, and perhaps another Play after it.
                    with suppress(BrowserError):
                        await self.pause(page)
                        self.link.held = True
                        return
                self.link.bind(None)
                self.need_pause = True
                print("GO! speaker control unavailable.")

    async def advance_queue(self, previous, state):
        """Continue once on the same live source. Never load or resume a speaker."""
        item = self.queue.items[0]
        book_id = item["id"]
        book = self.cache.get(book_id)
        monitor, binding = self.rescue, self.rescue.binding
        serial, deadline = self.serial, self.sleep_until
        opening = None
        self.pending = self.link
        self.loading = self.advancing = True

        def verify():
            if (serial != self.serial or self.cancelled or monitor.held
                    or monitor.key != binding[2] or self.pending.held or self.pending.expired()
                    or self.pending.player != binding[1] or deadline and time.time() >= deadline
                    or not self.queue.items or self.queue.items[0] is not item
                    or self.current["id"] == book_id or not book or book["edition"] != item["edition"]
                    or self.cache.get(book_id, {}).get("loan") != book["loan"] or over(book)):
                raise ShelfError("changed")

        async def check():
            verify()
            if not await monitor.confirm("playing", grace=.8, binding=binding):
                raise ShelfError("changed")
            verify()

        try:
            # Finalise the bookmark without retiring the current stream or bedtime.
            await self.record(previous, state, continuing=True)
            if self.save_error or not binding or binding[:2] != (self.timeline_id, self.link.player):
                raise InterruptedError
            verify()
            async with asyncio.timeout(min(45, deadline - time.time()) if deadline else 45):
                opening = self.begin(book, False)
                opened = await self.arrival(opening)
                await check()
                await self.ensure_playing(opened.tab.page, check)
            # Commit without an await. Until here the old, finished book stays visible.
            link = self.pending
            self.select(opened)
            self.link, self.paused_at = link, None
            self.was_playing, self.sync_error = True, False
        except (BrowserError, ShelfError, OSError, TimeoutError, InterruptedError):
            if opening:
                self.abandon(opening)
                # Loading GO!'s page again also takes back a late Play.
                await self.tidy()
            expired = deadline and time.time() >= deadline
            self.queue.failed = bool(self.queue.items and serial == self.serial
                                     and not self.pending.held and not expired)
            self.complete(switching=serial != self.serial and not self.cancelled and not expired)
            return
        finally:
            self.pending = None
            self.loading = self.cancelled = self.advancing = False
        monitor.arm()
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
                    await self.pause(self.page)
                except BrowserError:
                    self.sync_error = True
                    return  # retry on next tick, without logging page content
                self.need_pause = False
                if expired:
                    self.sleep_until = None
                return
            if self.current and not self.restore_error and not self.rescue.held:
                try:
                    page = self.page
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
                    if browser := self.remote.browser:
                        self.later(browser.prove())

    async def checkpoint(self):
        if self.loan and self.page and not self.page.is_closed():
            try:
                await self.record(self.page, force=True)
            except BrowserError:
                return False
        return not self.save_error

    async def lost(self):
        """GO!'s player has disappeared. Keep the story, but never start it again unasked."""
        playing = self.was_playing
        self.intervene()
        self.link.bind(None)
        await self.rest()
        self.sync_error = self.sync_error or playing

    async def status(self):
        """What every phone on this shelf shows."""
        page, timeline_id = self.page, self.timeline_id
        player = await player_state(page)
        bound = self.matches(page) and timeline_id == self.timeline_id
        if player["playing"]:
            # Keep GO! transport state for Pause and control logic. The shelf
            # separately displays what has likely reached this specific Nest.
            mode, position = self.rescue.display() if bound else ("unknown", None)
            player.update(playout=mode, listenPosition=position, output=self.link.player)
            if mode == "waiting" and self.rescue.playout.first is not None:
                player["startPosition"] = self.rescue.playout.first
        end = self.at_end(player) if bound else finished(player)
        return dict(**player, finished=end, canQueue=bound and player["loaded"] and not end and self.can_queue(),
                    **self.queue.status(), **self.configuration(), guest=bool(self.guest_at),
                    book=self.current if bound else None, timelineId=self.timeline_id if bound else None,
                    point=self.last_point if bound else None, syncError=self.sync_error, loading=self.loading,
                    handoff=self.handoff, sleepUntil=self.sleep_until, saveError=self.save_error,
                    restoreError=self.restore_error)

    async def idle(self, *, paused=False):
        """Nothing is playing or under way. A paused story only counts on request, or once GO!'s player has let it go."""
        if self.remote.lock.locked():
            return False
        page = self.page
        state = await player_state(page)
        # Stop leaves the paused controls on screen. Merely losing a
        # speaker while paused is not a Stop.
        ended = not self.current or self.matches(page) and (self.stopped or self.completed or self.resting or paused)
        return bool(ended and not state["playing"] and self.page is page) and not (
            self.remote.lock.locked() or self.loading or self.prepared or self.need_pause
            or self.pending or self.queue.items or self.sleep_until or self.rescue.held
            or self.cleanup_pause or self.save_error or self.link.player)
