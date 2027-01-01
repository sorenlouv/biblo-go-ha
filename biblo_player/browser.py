"""GO!'s own player in a private Firefox. It runs only while somebody uses the shelf or listens.

GO!'s page signs in to its player, opens the loan and plays the sound. Nothing here
reads its tokens, the address of its sound or any account data.
"""
import asyncio
from contextlib import AsyncExitStack, suppress
import os
from pathlib import Path
import shutil
import signal
import socket
import time
from urllib.parse import quote, urlsplit

from playwright.async_api import async_playwright, Error as BrowserError, TimeoutError as BrowserTimeout

from catalogue import work_url
from channel import Channel
from errors import ShelfError
from playback_health import report
from policy import HEIGHT, HOME, WALL, WIDTH

RUNTIME = Path("/tmp/biblo")
PROC = Path("/proc")
# GO!'s own page for opening a loan. Without a real loan it stays empty while
# its player signs in, so that the next loan opens at once.
WAITING = HOME + "work/biblo/read?loanId=-"
FRESH = 1500  # Seconds. An older page can hold a login that has ended.
# For the player to be ready. A player that has not come after two thirds of it is
# given up, because GO!'s own button takes 8 s more and a start has 20 s.
QUICK_MS = 12000
HYDRATION_MS = 12000
PLAYER_MS = 15000
SLOW = 3600  # Seconds to leave GO!'s quick way alone after it has failed.
SILENT = 10  # Seconds without an answer, after which a Firefox is as good as closed.
STARTING = 40  # Seconds for GO!'s page to be there once Firefox runs. Loading it has shorter limits.
CLOSING = 8  # Seconds for Firefox to close. The Supervisor allows 20 to stop every profile.
GIVEN_UP = 2  # The same for one that has crashed or hangs. A tap can already be waiting for the next one.
_GUEST = 'button[data-cy="profile-button"][aria-label="Login"]'
_LISTEN = ('button[data-cy="work-page-button-logged-in"][aria-label="Lyt til lydbog"]:visible'
           ':enabled:not([aria-disabled="true"])')
DIALOG = '[role="dialog"]:visible, [role="alertdialog"]:visible, dialog[open]:visible'
_PLAYER = 'button[aria-label="Afspil"]:visible, button[aria-label="Pause"]:visible'
# Give GO!'s page the address of a loan, as a link in it does. Its player then
# opens the loan at the bottom, and the page returns to the empty address.
# First close the player of another loan. GO! would otherwise empty it only once it
# has got the new loan, and lose that too.
_OPEN = """async ({address, limit}) => {
    const wait = ms => new Promise(done => setTimeout(done, ms));
    const before = document.querySelector("wdb-player-bar");
    before?.close?.();
    await wait(0);  // GO! hears of it a moment later.
    history.pushState(null, "", address);
    for (const began = performance.now(); ; await wait(25)) {
        if ([...document.querySelectorAll("[role=dialog],[role=alertdialog],dialog[open]")]
            .some(d => d.getClientRects().length)) return "dialog";
        const root = [...document.querySelectorAll("wdb-player-bar")].find(bar => bar !== before)?.shadowRoot;
        const button = root?.querySelector('button[aria-label="Afspil"], button[aria-label="Pause"]');
        const slider = root?.querySelector('input[type="range"][aria-label="Tidsskyder"]');
        if (button && !button.matches(':disabled, [aria-disabled="true"]') && Number(slider?.max) > 0
            && location.search === "?loanId=-") return "ready";
        if (performance.now() - began > (root ? limit : limit * 2 / 3))
            return root ? "its player is not ready" : "no player came";
    }
}"""
# A Playwright auto-waiting click can hit another button after a navigation.
# Check and press exactly once in the same browser turn.
_PRESS = """(buttons, url) => {
    if (location.href !== url || buttons.length !== 1 ||
        buttons[0].matches(':disabled, [aria-disabled="true"]') ||
        [...document.querySelectorAll("[role=dialog],[role=alertdialog],dialog[open]")]
            .some(d => d.getClientRects().length)) return false;
    buttons[0].click();
    return true;
}"""


class Tab:
    """The one tab with GO!'s page. It waits for a book, and then holds that book's player.

    Take the lock before opening or loading anything.
    """
    slow = 0  # Until then, open loans with GO!'s own button. The profiles share what one of them has learnt.

    def __init__(self, context, library):
        self.context, self.library = context, library
        self.page = context.pages[0]
        self.lock = asyncio.Lock()
        self.clean = False  # GO!'s page is loaded, and nothing has gone wrong on it since.
        self.loaded = 0
        self.login = self.loan = None
        self.refused = 0, ""  # 1 if the sound service has said no since a book began to open, 2 if that is final. And to what.
        context.set_default_timeout(6000)
        self.page.on("response", self.answer)

    def answer(self, response):
        url = urlsplit(response.url)
        # The sound service gives these answers when it will not serve this Firefox or this login.
        if response.status in (401, 403) and (url.hostname or "").endswith(".cloudfunctions.net"):
            service = url.path.strip("/").partition("/")[0]
            # GO!'s player can renew an outdated login by itself and get through after all. It also
            # plays without its smaller calls, such as the note of when a loan was last opened.
            final = response.status == 403 and service.startswith(("Devices-", "Streaming-"))
            # A login that ends after a refusal does not undo it.
            self.refused = max(self.refused, (1 + final, service))

    @property
    def empty(self):
        """GO!'s page can take the next loan at once."""
        return self.clean and self.loan is None and self.page.url == WAITING and self.login == self.library.stamp

    async def sign_in(self):
        """Be the listener who is signed in now."""
        self.login = self.library.stamp
        await self.context.clear_cookies()
        if cookies := self.library.cookies():
            await self.context.add_cookies(cookies)

    async def load(self):
        """Load the empty page. This also ends any sound."""
        self.clean, self.loan = False, None
        await self.sign_in()
        await self.page.goto(WAITING, wait_until="commit", timeout=15000)
        await self.page.wait_for_function("document.readyState === 'complete' && !!window.next?.router",
                                          polling=50, timeout=HYDRATION_MS)
        self.clean, self.loaded = True, time.monotonic()

    async def open(self, book, sample):
        """Put a book in GO!'s player, paused. The caller marks the tab clean once all has gone well."""
        clean, self.clean, self.refused = self.clean, False, (0, "")
        if sample:
            self.loan = None
            await self.sign_in()
            await self.sample(book)
            return
        loan = book["loan"]
        if time.monotonic() >= Tab.slow:
            # The same loan opens again after trouble with its player. A fresh page helps most.
            if (not clean or self.loan == loan or self.page.url != WAITING or self.login != self.library.stamp
                    or time.monotonic() - self.loaded > FRESH):
                await self.load()
                self.clean = False
            self.loan = loan
            found = await self.page.evaluate(_OPEN, {"address": "?loanId=" + quote(loan, safe=""), "limit": QUICK_MS})
            self.stop(found == "dialog", ready=found == "ready")
            if found == "ready":
                # Playwright can hear of the address a moment after the page itself.
                await self.page.wait_for_url(WAITING, wait_until="commit")
                return
            print(f"GO! opens loans from the page of each book for now ({found}).")
            Tab.slow = time.monotonic() + SLOW
        self.loan = loan
        await self.sign_in()
        await self.press_listen(book)

    def stop(self, dialog=False, *, ready=False):
        """Never try another way round a refusal or a question to the listener."""
        refused, service = self.refused
        if refused == 2 or refused and not ready:
            print(f"GO! refused to play here ({service}).")
            raise ShelfError("refused")
        if dialog:
            raise ShelfError("session")

    async def sample(self, book):
        page, url = self.page, work_url(book["id"])
        await page.goto(url, wait_until="commit", timeout=15000)
        preview = page.get_by_role("button", name="Prøv lydbog", exact=True).first
        try:
            await preview.wait_for()
            if page.url != url:
                raise ShelfError("preview")
            await preview.click(timeout=5000)
            await page.locator(_PLAYER).first.wait_for(timeout=10000)
        except BrowserTimeout:
            self.stop(await page.locator(DIALOG).count())
            raise

    async def press_listen(self, book):
        """Open a loan as a person does it, on the page of the book."""
        page, dialog = self.page, self.page.locator(DIALOG)
        url = work_url(book["id"]) + "&edition=" + quote(book["edition"], safe="")
        await page.goto(url, wait_until="commit", timeout=15000)
        # GO! only shows this control when there is an active audiobook loan.
        # It shows Login while it looks for the listener, so give it the full time.
        try:
            await page.locator(f"{_LISTEN}, {DIALOG}").first.wait_for(timeout=HYDRATION_MS)
        except BrowserTimeout:
            guest = await page.locator(_GUEST).is_visible()
            raise ShelfError("login" if guest else "unavailable") from None
        self.stop(await dialog.count())
        if not await page.locator(_LISTEN).evaluate_all(_PRESS, url):
            raise ShelfError()
        try:
            await page.locator(f"{_PLAYER}, {DIALOG}").first.wait_for(timeout=PLAYER_MS)
        except BrowserTimeout:
            self.stop()
            raise
        asked = await dialog.count()
        self.stop(asked, ready=not asked)


class Driver:
    """Playwright's own process. The profiles' Firefoxes share it, and it only runs while one of them does."""

    def __init__(self):
        self.door, self.users, self.running = asyncio.Lock(), 0, None

    async def __aenter__(self):
        async with self.door:
            if not self.running:
                self.running = await async_playwright().start()
            self.users += 1
            return self.running

    async def __aexit__(self, *_):
        async with self.door:
            self.users -= 1
            if not self.users:
                running, self.running = self.running, None
                with suppress(Exception):
                    async with asyncio.timeout(5):
                        await running.stop()


async def _end(process):
    # The next Firefox of this profile waits for this one's programs to end.
    with suppress(ProcessLookupError, TimeoutError):
        if process.returncode is None:
            process.terminate()
            async with asyncio.timeout(3):
                await process.wait()
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    await process.wait()


def forget_login(profile):
    """Remove both logins from the folder of a Firefox that has ended, but not this device's number."""
    folder = profile.home / "profile"
    shutil.rmtree(folder / "storage/default" / ("https+++" + urlsplit(HOME).hostname) / "idb", ignore_errors=True)
    for file in folder.glob("cookies.sqlite*"):
        file.unlink(missing_ok=True)


def _kill(folder):
    """End a Firefox that does not close, with all its processes. It has noted its number in its folder."""
    with suppress(OSError, ValueError):
        number = int(os.readlink(folder / "lock").rpartition("+")[2])
        # Another program can have that number by now. Only this Firefox was started with this folder.
        if os.fsencode(folder) in (PROC / str(number) / "cmdline").read_bytes().split(b"\0"):
            os.killpg(number, signal.SIGKILL)


class Browser:
    """One profile's Firefox with its private sound and the sender to Music Assistant.

    It starts in the background as soon as it is made. The sound is ready first.
    """

    def __init__(self, profile, driver, turn, library):
        self.profile, self.driver, self.turn, self.library = profile, driver, turn, library
        self.processes, self.lost = [], False
        self.ending = asyncio.Lock()
        self.pacing = self.tab = self.resources = None
        self.starting = asyncio.create_task(self.start())
        self.starting.add_done_callback(lambda task: task.cancelled() or task.exception())

    def pace(self, *hint):
        if self.pacing:
            self.pacing.send(*hint)

    async def ready(self):
        """The tab, once GO!'s page is there. Whoever stops waiting does not stop the start."""
        await asyncio.shield(self.starting)
        return self.tab

    async def sound(self):
        """Wait until Music Assistant gets this profile's sound. Without it a stream misses its first hints."""
        while time.time() - report(self.profile.signal).get("updated_at", 0) > 1:
            if self.broken():
                raise BrowserError("Player unavailable")
            await asyncio.sleep(.05)

    def broken(self):
        starting = self.starting
        return (self.lost or any(process.returncode is not None for process in self.processes)
                or starting.done() and (starting.cancelled() or starting.exception() is not None))

    async def prove(self):
        """Close a Firefox that no longer answers. That also ends whatever waits for it, and so frees the shelf."""
        if not self.tab:
            return  # Its start has limits of its own.
        with suppress(TimeoutError):
            async with asyncio.timeout(SILENT):
                while not self.lost:
                    with suppress(BrowserError):  # It cannot answer while it loads another page.
                        await self.tab.page.evaluate("1")
                        return
                    await asyncio.sleep(.5)
        self.lost = True
        await self.shut(self.tab.context)

    async def shut(self, context):
        """End Firefox. One that hangs must not hold up the app, or keep its folder from the next one."""
        async with self.ending:
            closing = asyncio.gather(context.close(), return_exceptions=True)
            await asyncio.wait({closing}, timeout=GIVEN_UP if self.lost else CLOSING)
            if not closing.done():
                _kill(self.profile.home / "profile")
                await asyncio.wait({closing}, timeout=3)

    async def start(self):
        try:
            async with AsyncExitStack() as stack:
                # The previous Firefox of this profile has the same folder, sound and port.
                await stack.enter_async_context(self.turn)
                if self.library.stamp is None:
                    forget_login(self.profile)  # Somebody has signed out.
                context = await self.launch(stack)
                stack.push_async_callback(self.shut, context)
                async with asyncio.timeout(STARTING):
                    await self.show(context)
                self.resources = stack.pop_all()
        except Exception as error:
            print(f"GO! player could not start ({type(error).__name__}).")
            raise BrowserError("Player unavailable") from None

    async def launch(self, stack):
        """Start the sound and Firefox. The stack ends whatever has started, also after a failure."""
        # Separate servers prevent even a browser using the default sink
        # from mixing two rooms.
        profile = self.profile
        runtime = RUNTIME / str(profile.id)
        runtime.mkdir(mode=0o700, exist_ok=True)
        audio = runtime / "audio"
        audio.unlink(missing_ok=True)
        env = dict(os.environ, HOME=str(profile.home), PULSE_SERVER="unix:" + str(audio),
                   XDG_RUNTIME_DIR=str(runtime), BIBLO_PROFILE=str(profile.id))

        async def run(*args, stdin=asyncio.subprocess.DEVNULL):
            process = await asyncio.create_subprocess_exec(*args, stdin=stdin, env=env,
                                                           stdout=asyncio.subprocess.DEVNULL)
            stack.push_async_callback(_end, process)
            self.processes.append(process)

        # Nothing in this container could give it a higher priority. Each attempt only logs an error.
        await run("pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disable-shm=yes",
                  "--high-priority=no", "--realtime=no", "--log-level=error",
                  f"--load=module-native-protocol-unix socket={audio} auth-anonymous=1",
                  "--load=module-null-sink sink_name=biblo rate=44100 channels=2 format=s16le")
        async with asyncio.timeout(10):
            while not audio.is_socket():
                await asyncio.sleep(.02)
        writer, reader = socket.socketpair(type=socket.SOCK_DGRAM)
        self.pacing = Channel(writer.detach(), hints=True)
        stack.callback(self.pacing.socket.close)
        with reader:
            await run("python3", "-B", "/app/sender.py", stdin=reader)
        playwright = await stack.enter_async_context(self.driver)
        return await playwright.firefox.launch_persistent_context(
            str(profile.home / "profile"), env=env, headless=True, locale="da-DK",
            viewport={"width": WIDTH, "height": HEIGHT}, accept_downloads=False,
            service_workers="block", firefox_user_prefs=PREFERENCES)

    async def show(self, context):
        for page in context.pages[1:]:
            await page.close()
        self.tab = Tab(context, self.library)
        for source, event in ((context, "close"), (self.tab.page, "close"), (self.tab.page, "crash")):
            source.on(event, self.gone)
        try:
            async with self.tab.lock:
                await self.tab.load()
        except BrowserError:
            print("GO! did not answer. The next book tries again.")

    def gone(self, *_):
        self.lost = True

    async def close(self):
        """End Firefox and the sound."""
        await asyncio.wait({self.starting}, timeout=12)
        self.starting.cancel()
        await asyncio.wait({self.starting}, timeout=5)
        if self.resources:
            await self.resources.aclose()


PREFERENCES = {
    "network.proxy.type": 2, "network.proxy.autoconfig_url": WALL, "network.proxy.allow_hijacking_localhost": True,
    "signon.rememberSignons": False, "browser.formfill.enable": False,
    # Keep neither the sound of a loan nor a login on the disk.
    "browser.cache.disk.enable": False, "browser.sessionstore.privacy_level": 2,
    "browser.sessionstore.resume_from_crash": False,
    "media.peerconnection.enabled": False, "media.autoplay.default": 0,
    "browser.tabs.warnOnClose": False,
    # There is only ever one site. A second content process would sit unused.
    "dom.ipc.processCount": 1, "dom.ipc.processPrelaunch.enabled": False,
}
