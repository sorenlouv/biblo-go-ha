"""One profile's real shelf, login and GO! page, in a muted Firefox against an offline GO!.

Only the private sound, Music Assistant, the speakers and Home Assistant are missing.
Closing the browser and making a new shelf stand in for a restart of the app.
"""
import asyncio
import atexit
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from go import Go
from playwright.async_api import async_playwright

from browser import Browser
from catalogue import Catalogue
from library import Library
from main import Remote
from recovery import NATIVE, Guard
from settings import PLAYERS, PROFILES, SOURCE
from shelf import player_state
from test_cast_watch import source

NEST, MINI = PLAYERS
TIMER = "timer.example"
BOOK = {"id": "work-of:870970-basis:1001", "title": "En bog", "edition": "870970-basis:1003"}
OTHER = {"id": "work-of:870970-basis:1002", "title": "En anden bog", "edition": "870970-basis:1004"}
THIRD = {"id": "work-of:870970-basis:1005", "title": "Tredje", "edition": "870970-basis:1006"}
LOAN, OTHER_LOAN, THIRD_LOAN = "loan-1001", "loan-1002", "loan-1005"
MUTED = {"media.volume_scale": "0.0"}


def pair(player, url, state):
    """One speaker as Music Assistant and the Cast integration each show it in HA."""
    return {player: {"state": state, "attributes": {"source": "Biblo GO!", "media_content_id": SOURCE,
                                                    "group_members": []}},
            NATIVE[player]: {"state": state, "attributes": {
                "app_name": "Music Assistant", "app_id": "C35B0678", "media_content_id": url,
                "media_title": "Biblo GO!", "is_volume_muted": False, "volume_level": .35}}}


async def until(check, timeout=8):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.01)


class FakeLink:
    """HA and one Cast speaker, as the speaker monitor sees them. A new stream only appears when asked for."""

    def __init__(self, guard, player=MINI):
        self.guard, self.player = guard, player
        self.calls = []
        self.answers = [True]
        self.ready = True
        self.url = source(player)
        self.sid = (1, 1)
        self.guard.online(self, {TIMER: {"state": "idle"}, **pair(player, self.url, "playing")})
        self.guard.report(player, "playing", self.url, self.sid)

    def state(self, name):
        for entity, item in pair(self.player, self.url, name).items():
            self.guard.update(entity, item, time.time())

    def error(self):
        self.guard.report(self.player, "error", self.url, self.sid)
        self.state("idle")

    async def identity(self, player, native, expected):
        return player == self.player and native == NATIVE[player]

    async def refresh(self):
        return True

    async def play(self, player):
        self.calls.append((player, time.monotonic()))
        self.guard.command("play_media", {player}, True, time.time())
        answer = self.answers.pop(0)
        if answer and self.ready:
            self.replace()
        return answer

    def replace(self):
        self.url = source(self.player, token=hex(len(self.calls) + 10)[-1])
        self.sid = (1, len(self.calls) + 1)
        self.guard.report(self.player, "buffering", self.url, self.sid)
        self.state("playing")
        self.guard.report(self.player, "playing", self.url, self.sid)

    def cast_state(self, state):
        # MA can still report playing throughout a Cast rebuffer.
        native = NATIVE[self.player]
        self.guard.report(self.player, state, self.url, self.sid)
        self.guard.update(native, pair(self.player, self.url, state)[native], time.time())


class Window(Browser):
    """GO!'s tab in the one Firefox of the test, where the app would start its own with a private sound."""
    firefox = go = None

    async def launch(self, stack):
        context = await self.firefox.new_context(locale="da-DK", viewport={"width": 412, "height": 740},
                                                 service_workers="block")
        await context.route("**/*", self.go.route)
        await context.new_page()
        return context

    async def sound(self):
        pass


class Shared(unittest.IsolatedAsyncioTestCase):
    """One Firefox for every test of a process. Starting it takes longer than most of them."""
    runner = playwright = browser = None

    def _setupAsyncioRunner(self):
        Shared.runner = Shared.runner or asyncio.Runner(debug=True)
        self._asyncioRunner = Shared.runner

    def _tearDownAsyncioRunner(self):
        pass  # Firefox answers on this event loop until the last test.

    @staticmethod
    async def new_firefox():
        if not Shared.playwright:
            Shared.playwright = await async_playwright().start()
            atexit.register(lambda: Shared.runner.run(Shared.playwright.stop()))
        return await Shared.playwright.firefox.launch(headless=True, firefox_user_prefs=MUTED)

    async def start_firefox(self):
        Shared.browser = Shared.browser or await self.new_firefox()
        self.firefox = Shared.browser


class PlayerFixture(Shared):
    async def asyncSetUp(self):
        self.homes = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("settings.HOMES", self.homes))
        self.go = await self.enterAsyncContext(Go())
        self.enterContext(patch("library.ClientSession", self.go.session))
        self.log = []
        self.enterContext(patch("builtins.print", lambda *text, **_: self.log.append(" ".join(map(str, text)))))
        await self.start_firefox()
        self.enterContext(patch("main.Browser", self.window))
        # GO! is never slow here, so a test of a failure need not wait for long. Its answers
        # still take a while on a busy machine: go lower only where none will come.
        self.enterContext(patch.multiple("browser", QUICK_MS=3000, HYDRATION_MS=3000, PLAYER_MS=3000))
        self.enterContext(patch("browser.Tab.slow", 0))
        self.catalogue = Catalogue(self.go.session())
        self.remotes = []
        self.addAsyncCleanup(self.close)
        for book in (BOOK, OTHER):
            self.go.lend(book)
        await self.fresh()

    def window(self, *args):
        browser = Window.__new__(Window)
        browser.firefox, browser.go = self.firefox, self.go
        browser.__init__(*args)
        return browser

    async def close(self):
        for remote in self.remotes:
            remote.shelf.intervene()
            await asyncio.gather(*remote.shelf.chores, return_exceptions=True)
            await remote.sleep()
        self.remotes.clear()

    async def new_remote(self, profile=PROFILES[0]):
        """As after a start of the app. The login and the bookmarks are still there."""
        profile.home.mkdir(exist_ok=True)
        library = Library(profile.home, self.catalogue)
        library.open()
        self.go.sign_in(library.browser.jar)
        remote = Remote(Mock(), library, None, profile)
        remote.input_data = AsyncMock(side_effect=lambda body: body)
        await remote.shelf.library()
        self.remotes.append(remote)
        return remote

    async def fresh(self):
        await self.close()
        self.remote = await self.new_remote()
        self.s = self.remote.shelf
        self.marks = self.s.marks

    @property
    def page(self):
        """GO!'s page, as Firefox shows it."""
        return self.remote.browser.tab.page

    # Commands and reports.

    async def play(self, action, shelf=None, **data):
        """One command from a phone. Return its HTTP status and answer."""
        response = await (shelf or self.s).play(dict(action=action, **data))
        return response.status, json.loads(response.body)

    async def start(self, book=BOOK, output=NEST, *, duration=None, restart=False, **extra):
        if duration:
            self.go.recordings["loan-" + book["id"][-4:]]["seconds"] = duration
        return await self.s.play({"action": "restart" if restart else "loan",
                                  "sample": False, "id": book["id"], "output": output, **extra})

    async def refuse(self, body, status, code):
        response = await self.s.play(body)
        self.assertEqual((response.status, json.loads(response.body)["error"]), (status, code))

    async def seek(self, position, **override):
        return await self.s.play({"action": "seek", "timelineId": self.s.timeline_id,
                                  "output": NEST, "position": position, **override})

    async def speaker_event(self, message, shelf=None):
        shelf = shelf or self.s
        if shelf.capture_speaker(message):
            await shelf.speaker_event(message)

    async def event(self, before, state, speaker=NEST, age=0, shelf=None):
        await self.speaker_event(dict(player=speaker, before=before, state=state, at=time.time() - age), shelf)

    def relay(self):
        """Pass on reports as the app does: each is noted on arrival, and handled after the one before."""
        line = asyncio.Queue()

        async def deliver():
            while True:
                await self.s.speaker_event(await line.get())
                line.task_done()

        def report(before, state, speaker=NEST, age=0):
            message = dict(player=speaker, before=before, state=state, at=time.time() - age)
            if self.s.capture_speaker(message):
                line.put_nowait(message)
        self.addCleanup(asyncio.create_task(deliver()).cancel)
        return report, line.join

    async def status(self):
        return json.loads((await self.remote.status(None)).body)

    # The story.

    async def move(self, position, page=None):
        await (page or self.page).evaluate('p => slider.setAttribute("aria-valuenow", p)', str(position))

    async def busy(self, *spells, press=False, page=None):
        """GO!'s page has no time for these seconds, from now or the next press. It answers once in between."""
        await (page or self.page).evaluate("""([spells, press]) => {
            const {port1, port2} = new MessageChannel(), next = () => port2.postMessage(0);
            port1.onmessage = () => {
                for (const end = performance.now() + spells.shift() * 1000; performance.now() < end;);
                if (spells.length) next();
            };
            if (press) addEventListener("click", next, {once: true}); else next();
        }""", [spells, press])

    async def playing(self, shelf=None):
        return (await player_state((shelf or self.s).page))["playing"]

    async def played(self, page=None):
        """The places where GO!'s present player has been started."""
        return await (page or self.page).evaluate("played")

    def saved(self, book=BOOK):
        return (self.marks.load(book) or {}).get("position")

    def lend_sample(self, book=BOOK, **recording):
        """Find a free sample, as a search does."""
        isbn = "978" + book["id"][-4:].zfill(10)
        self.go.samples[isbn] = {"seconds": 7200, "start": 0, "wait": 0, **recording}
        self.s.suggestions[book["id"]] = {**book, "author": "", "cover": ""}

    # Doing something else while GO! has yet to answer.

    def hold(self, part="checkoutId="):
        """Let GO!'s answers wait until the test releases them. Without a part, those for a loan's player."""
        self.go.gates[part] = asyncio.Event()

    def release(self, part="checkoutId="):
        self.go.gates.pop(part).set()

    async def asked(self, count=1, part="checkoutId="):
        await until(lambda: self.go.count(part) >= count)


class GuardedFixture(PlayerFixture):
    """With the real speaker monitor, a call away instead of in a process of its own."""

    async def fresh(self):
        await super().fresh()
        self.g = Guard(lambda *args: self.s.rescue.message(*args))
        self.s.rescue.send = lambda *args: self.g.message(*args)
        self.link = FakeLink(self.g, NEST)

        async def offline(guard=self.g):
            guard.offline()
        self.addAsyncCleanup(offline)

    async def prepare(self, book=BOOK, **extra):
        data = dict(action="prepare", intent="loan", output=NEST, id=book["id"])
        return json.loads((await self.s.play({**data, **extra})).body)

    async def redeem(self, reply, book=BOOK, intent="loan"):
        return await self.s.play(dict(action=intent, id=book["id"], output=NEST, ticket=reply["ticket"]))

    async def paused(self):
        self.assertEqual((await self.start()).status, 200)
        await self.move(610)
        self.link.state("paused")
        self.link.cast_state("paused")
        await self.event("playing", "paused")
        self.assertEqual(self.saved(), 610)

    def speaker_plays(self):
        self.link.state("playing")
        self.link.cast_state("playing")
