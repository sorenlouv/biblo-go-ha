"""HA ingress for the Biblo shelves and their players. Start via run.sh."""

import asyncio
from contextlib import AsyncExitStack, suppress
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import time

from aiohttp import ClientSession, ClientTimeout, web
from playwright.async_api import Error as BrowserError

from account import Account, Credentials
from browser import Browser, Driver, forget_login
from catalogue import Catalogue
from channel import Channel, PACING
from library import Library
import local_login
import onboarding
from policy import authorized
from settings import HOMES, NATIVE, PROFILES, TARGETS, USERS
from shelf import Shelf, player_state
from signin import SignIn

HERE = Path(__file__).parent
HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'; "
                               "img-src 'self' https://fbiinfo-present.dbc.dk; base-uri 'none'; form-action 'none'; object-src 'none'",
}
# The page names the exact version of each of these, so a phone can keep them until the next update.
ASSETS = {name: hashlib.sha256((HERE / name).read_bytes()).hexdigest()[:16]
          for name in ("shelf.css", "speakers.js", "volume.js", "queue.js", "rooms.js", "shelf.js")}
PAGE = re.sub(r'="([a-z]+\.(?:css|js))"', lambda name: f'="../{name[1]}?v={ASSETS[name[1]]}"',
              (HERE / "index.html").read_text())
# Each running profile has a speaker monitor of about 50 MB. Keep the two
# used last ready, and start any other when somebody opens it.
READY = 2
# Firefox takes over 500 MB and a fifth of a core, and needs about 9 s to start. It
# starts when somebody opens the shelf, and ends this long after they were last there.
UNUSED = 600
AWAY = 60
RETRY = 30
# A shelf that is busy for this long may be waiting for a Firefox that never answers.
STUCK = 30
# How often to see whether a login should be renewed.
CHECK = 3600


def rendered(known):
    """The page with everything already known, so that a phone shows the shelf at once."""
    # A "<" in a title must not end the element that holds the data.
    data = json.dumps(known, ensure_ascii=False).replace("<", "\\u003c")
    return PAGE.replace(">{}<", f">{data}<", 1)


@web.middleware
async def ingress(request, handler):
    user = request.headers.get("X-Remote-User-Name")
    if not authorized(request.remote, user, USERS):
        raise web.HTTPForbidden()
    try:
        response = await handler(request)
    except BrowserError:
        response = web.json_response({"ok": False}, status=503)
    for name, value in HEADERS.items():
        response.headers.setdefault(name, value)
    return response


class Remote:
    """One profile's shelf and login, and GO!'s player while somebody needs it."""

    def __init__(self, send, library, driver=None, profile=None):
        self.profile = profile or PROFILES[0]
        self.lock = asyncio.Lock()
        self.driver, self.turn = driver, asyncio.Lock()
        self.browser = None
        self.wanted, self.failed = 0, float("-inf")
        self.free = time.monotonic()  # When the lock was last seen free, or there was no Firefox.
        self.checked = time.monotonic()
        self.shelf = Shelf(self, send, library, profile=self.profile)
        self.signin = SignIn(self)

    def wake(self):
        """Have Firefox on its way. None if it has just failed to start."""
        self.wanted = time.monotonic()
        if not self.browser and time.monotonic() - self.failed >= RETRY:
            self.browser = Browser(self.profile, self.driver, self.turn, self.shelf.go)
        return self.browser

    def expect(self):
        """Somebody looks at the shelf. Have the player ready before they choose a book."""
        self.wanted = time.monotonic()
        if self.shelf.cache:
            self.wake()

    async def sleep(self, *, forget=False):
        """End Firefox. A story that is still on the shelf keeps its place there."""
        await self.shelf.rest()
        if browser := self.browser:
            self.browser = None
            await browser.close()
        if forget and not self.browser:
            # Otherwise somebody has started the next one meanwhile. For a guest it forgets the login first.
            async with self.turn:
                forget_login(self.profile)

    async def tend(self):
        """End a Firefox that has failed, or that nobody needs any more. Without one, look after the login."""
        browser = self.browser
        if not (browser and self.lock.locked()):
            self.free = time.monotonic()
        elif time.monotonic() - self.free > STUCK:
            self.free = time.monotonic()
            self.shelf.later(browser.prove())
        if not browser:
            if time.monotonic() - self.checked > CHECK:
                self.checked = time.monotonic()
                self.shelf.later(self.shelf.stay())
            return
        if browser.broken():
            try:
                # Whoever has the lock can be waiting for this very Firefox. Look again later.
                async with asyncio.timeout(3), self.lock:
                    if self.browser is browser:
                        await self.shelf.lost()
            except TimeoutError:
                return
            if browser.tab:
                print("GO! player stopped unexpectedly. It starts again when somebody needs it.")
            else:
                self.failed = time.monotonic()
        elif not await self.unneeded():
            return
        # A sign-out can have ended it meanwhile, and somebody can have started the next one.
        if self.browser is browser:
            # Nobody waits for the lock while Firefox ends. The next one starts after it.
            self.browser = None
            await browser.close()

    async def unneeded(self):
        """Take a story nobody has played for long out of Firefox. False if somebody still needs the player."""
        if time.monotonic() - self.wanted <= UNUSED:
            return False
        try:
            async with asyncio.timeout(3):
                if not await self.shelf.idle(paused=True):
                    return False
                async with self.lock:
                    await self.shelf.rest()
        except (BrowserError, TimeoutError):
            return False
        # Somebody may have come back during that check.
        return time.monotonic() - self.wanted > UNUSED

    def pace(self, *hint):
        if self.browser:
            self.browser.pace(*hint)

    async def state(self):
        return dict(await self.shelf.status(), signIn=self.signin.generation)

    async def status(self, request):
        return web.json_response(await self.state())

    @staticmethod
    async def input_data(request):
        if request.headers.get("X-Biblo") != "1" or request.content_type != "application/json":
            raise web.HTTPForbidden()
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    @staticmethod
    def same_origin(request):
        headers = request.headers
        host = headers.get("X-Forwarded-Host")
        scheme = headers.get("X-Forwarded-Proto")
        return (host and scheme in ("http", "https")
                and headers.get("Origin") == f"{scheme}://{host}"
                and headers.get("Sec-Fetch-Site", "same-origin") == "same-origin")

    async def login(self, request):
        if not self.same_origin(request):
            raise web.HTTPForbidden()
        data = await self.input_data(request)
        owner = "ingress:" + request.headers["X-Remote-User-Name"]
        if data == {"action":"logout"}:
            return web.json_response(await self.signin.logout(owner))
        if data == {"action":"prepare"}:
            return web.json_response(await self.signin.prepare(owner))
        ticket = data.pop("ticket", None)
        if not isinstance(ticket, str):
            raise web.HTTPBadRequest()
        if data == {"action":"cancel"}:
            await self.signin.cancel(owner, ticket)
            return web.json_response({"state":"cancelled"})
        if data.pop("action", None) != "submit":
            raise web.HTTPBadRequest()
        # A page that was opened before version 2.2 still promises that the app does not keep the login.
        remember = data.pop("remember", None) is True
        return web.json_response({"state":await self.signin.submit(owner, ticket, data, remember)})

    async def speaker(self, request):
        """Check the live registry pair without publishing configured device IDs."""
        data = await self.input_data(request)
        matched = any(data == dict(player=p, cast=NATIVE[p], ma_id=ma, cast_uuid=uid)
                      for p, (ma, uid) in TARGETS.items() if p in self.profile.players)
        return web.json_response({"matched": matched})

    async def room(self):
        s = self.shelf
        # The picker can only resume the existing Cast session. A finished
        # external timer invalidates the observer even if Cast stays paused.
        resume = False
        if (s.link.held and s.link.player and not self.lock.locked()
                and not (s.loading or s.prepared or s.native)):
            async with self.lock:
                page, serial = s.page, s.serial
                try:
                    # A slow tab must not hold up controls on the other shelf.
                    async with asyncio.timeout(.5):
                        state = await player_state(page)
                    resume = (s.unchanged_pause(page, state) and await s.rescue.confirm("paused")
                              and serial == s.serial and s.page is page
                              and not (s.sleep_until and s.sleep_until <= time.time()))
                except (BrowserError, TimeoutError):
                    pass
        bound = bool(s.link.player and s.current and s.matches(s.page))
        return dict(**s.configuration(), output=s.link.player, loading=s.loading or bool(s.prepared),
                    book=s.current if bound else None, timelineId=s.timeline_id if bound else None,
                    held=s.link.held, canResume=bool(resume), sleepUntil=s.sleep_until,
                    playout=s.rescue.display()[0] if bound else None)


def application(players):
    """Bind every URL to one profile. Choosing another on a phone cannot retarget its outstanding requests."""
    by_id = {str(player.profile.id): player for player in players}
    opening = set()

    def accounts():
        return [dict(id=p.profile.id, name=p.profile.name, **p.login()) for p in players]

    async def start(player):
        with suppress(BrowserError):
            await player.open()

    async def home(request):
        return web.Response(status=302, headers={"Location": f"{players[0].profile.id}/"})

    async def page(request):
        player = by_id.get(request.match_info["id"])
        if not player:
            # A phone can still show a profile that has been removed.
            return web.Response(status=302, headers={"Location": "../"})
        known = {"accounts": accounts()}
        if remote := player.remote:
            player.used = time.monotonic()
            remote.shelf.later(remote.shelf.warm())
            remote.expect()
            with suppress(BrowserError, TimeoutError):
                async with asyncio.timeout(.25):
                    known["status"] = await remote.state()
            if remote.shelf.cache:
                known["shelf"] = remote.shelf.listing()
        else:
            # Have it on its way by the time the page asks for it.
            task = asyncio.create_task(start(player))
            opening.add(task)
            task.add_done_callback(opening.discard)
        return web.Response(text=rendered(known), content_type="text/html")

    async def asset(request):
        # Only the names registered below reach this handler.
        name = request.path[1:]
        kept = request.query.get("v") == ASSETS[name]
        return web.FileResponse(HERE / name, headers={
            "Cache-Control": "private, max-age=31536000, immutable"} if kept else None)

    def control(handler):
        async def handle(request):
            player = by_id.get(request.match_info["id"])
            if not player:
                return web.json_response({"error": "retired"}, status=410)
            away = time.monotonic() - player.used > AWAY
            remote = await player.open()
            # A shelf left open on a desk asks for the status for ever. Only a
            # person who comes back, or does something, needs GO!'s player.
            if away or request.method == "POST":
                remote.expect()
            return await handler(remote)(request)
        return handle

    async def rooms(request):
        return web.json_response({"rooms": await asyncio.gather(*(p.remote.room() for p in players if p.remote))})

    async def idle(request):
        return web.json_response({"idle": all(await asyncio.gather(*(p.idle() for p in players)))})

    async def logins(request):
        return web.json_response({"accounts": accounts()})

    app = web.Application(middlewares=[ingress], client_max_size=2048)
    app.router.add_get("/", home)
    app.router.add_get("/{id}/", page)
    for name in ASSETS:
        app.router.add_get("/" + name, asset)
    for method, name, handler in (
            ("GET", "status", lambda r: r.status), ("GET", "books", lambda r: r.shelf.books),
            ("POST", "login", lambda r: r.login), ("POST", "speaker", lambda r: r.speaker),
            ("POST", "search", lambda r: r.shelf.search), ("POST", "queue", lambda r: r.shelf.edit_queue),
            ("POST", "play", lambda r: r.shelf.play)):
        app.router.add_route(method, "/{id}/" + name, control(handler))
    app.router.add_get("/rooms", rooms)
    app.router.add_get("/idle", idle)
    app.router.add_get("/accounts", logins)
    onboarding.register_setup(app, USERS, profiles=True)
    return app


async def listen(channel, books, pace):
    # A speaker tap can await a reply from this same channel. Process taps
    # in order without blocking the reader that delivers those replies.
    # SpeakerLink checks the age of each report after acquiring the lock.
    reports = asyncio.Queue()
    feed = None

    def receive(verb, key, value):
        nonlocal feed
        if verb == "speaker":
            if books.capture_speaker(value):
                reports.put_nowait(value)
        elif verb in PACING or (verb == "cancel" and key == feed):
            if verb in ("begin_pcm", "lead_pcm"):
                feed = key
            elif key == feed and verb in ("cancel", "end_pcm"):
                feed = None
            pace(verb, key, value)
        else:
            books.rescue.message(verb, key, value)

    async def deliver():
        while True:
            await books.speaker_event(await reports.get())

    try:
        async with asyncio.TaskGroup() as tasks:
            worker = tasks.create_task(deliver())
            await channel.read(receive)
            worker.cancel()
    except* Exception as errors:
        # Report the cause here, before the observer reacts to the closed socket.
        for error in errors.exceptions:
            print(f"GO! speaker listener failed ({type(error).__name__}).")
        raise


async def finish(remote):
    """Save the place in the book before Firefox closes."""
    with suppress(BrowserError, TimeoutError):
        async with asyncio.timeout(5):
            await remote.shelf.checkpoint()
    await remote.sleep()
    # A look at the loans can still be under way. Somebody may have signed out by the time it ends.
    remote.shelf.invalidate_library()


class Player:
    """One profile's shelf and speaker monitor. Started when somebody opens the profile."""

    def __init__(self, profile, catalogue=None, driver=None, monitor=None):
        self.profile, self.catalogue, self.driver, self.monitor = profile, catalogue, driver, monitor
        self.peers = lambda: ()
        self.door = asyncio.Lock()
        self.remote = self.resources = self.watching = None
        self.used, self.failed = 0, float("-inf")

    def login(self):
        """The name is only for the list of profiles, never for shared room listings or status updates."""
        login, saved = Account(self.profile.home).load(), Credentials(self.profile.home).load()
        # As long as the app can sign in by itself, somebody must be able to sign out.
        return dict(signedIn=bool(login or saved), account=login and login["name"])

    async def open(self):
        self.used = time.monotonic()
        async with self.door:
            if not self.remote:
                if time.monotonic() - self.failed < RETRY:
                    raise BrowserError("Player unavailable")
                try:
                    await self.start()
                except Exception as error:
                    self.failed = time.monotonic()
                    print(f"GO! profile could not start ({type(error).__name__}).")
                    raise BrowserError("Player unavailable") from None
            return self.remote

    async def close(self):
        async with self.door:
            if self.remote:
                self.remote = None
                await self.resources.aclose()

    async def idle(self, **kwargs):
        remote = self.remote
        return not self.door.locked() and (
            not remote or await remote.shelf.idle(**kwargs) and not remote.signin.active)

    def unused(self):
        return time.monotonic() - self.used > UNUSED

    async def start(self):
        async with AsyncExitStack() as stack:
            guard = Channel(await self.monitor(self.profile.id))
            stack.callback(guard.socket.close)
            library = Library(self.profile.home, self.catalogue)
            stack.push_async_callback(library.close)
            library.open()
            remote = Remote(guard.send, library, self.driver, self.profile)
            remote.shelf.peers = self.peers
            stack.push_async_callback(finish, remote)
            self.watching = asyncio.create_task(self.watch(remote, guard))
            stack.push_async_callback(self.unwatch)
            self.remote, self.resources = remote, stack.pop_all()

    async def unwatch(self):
        self.watching.cancel()
        await asyncio.gather(self.watching, return_exceptions=True)

    async def watch(self, remote, channel):
        monitor = asyncio.create_task(listen(channel, remote.shelf, remote.pace))
        warm = asyncio.create_task(remote.shelf.warm())
        try:
            while True:
                if monitor.done():
                    raise RuntimeError("Speaker monitor stopped")
                await remote.shelf.check_timer()
                if remote.shelf.link.player:
                    self.used = remote.wanted = time.monotonic()
                book = remote.shelf.rescue
                starting = book.tracking() and time.monotonic() - book.playout.started < 3
                await asyncio.sleep(.3 if starting else 1)
        finally:
            remote.shelf.intervene()
            monitor.cancel()
            warm.cancel()
            await asyncio.gather(monitor, warm, return_exceptions=True)


async def tend(players):
    """Close a player that has failed, and those nobody uses beyond the two used last.

    Only the place in a book survives that, so never close one with a queue or a timer.
    """
    running = sorted((p for p in players if p.remote), key=lambda p: p.used, reverse=True)
    for place, player in enumerate(running):
        if player.watching.done():
            print("GO! speaker monitor stopped unexpectedly. It starts again on the next visit.")
            player.failed = time.monotonic()
            await player.close()
            continue
        await player.remote.tend()
        if place >= READY and player.unused():
            with suppress(BrowserError, TimeoutError):
                async with asyncio.timeout(3):
                    idle = await player.idle(paused=True)
                # Somebody may have opened it during that check.
                if idle and player.unused():
                    await player.close()


def arrange(homes, numbers):
    """One folder per profile. A removed profile must not leave its login or bookmarks to the next one."""
    for number in numbers:
        (homes / str(number)).mkdir(mode=0o700, exist_ok=True)
    for folder in homes.iterdir():
        if folder.name.isdecimal() and int(folder.name) not in numbers:
            shutil.rmtree(folder)


async def run():
    control = socket.socket(fileno=int(os.environ.pop("CONTROL_FD")))
    control.set_inheritable(False)
    login_fd = os.environ.pop("LOGIN_FD", None)
    login_socket = socket.socket(fileno=int(login_fd)) if login_fd is not None else None
    if login_socket:
        login_socket.set_inheritable(False)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    asking = asyncio.Lock()

    def ask(number):
        control.sendall(bytes([number]))
        return socket.recv_fds(control, 1, 1)[1]

    async def monitor(number):
        # Only PID 1 can give a speaker monitor access to HA. The player
        # gets one end of a new private pipe to it.
        async with asking:
            fds = await asyncio.to_thread(ask, number)
        if not fds:
            raise RuntimeError("Speaker monitor missing")
        return fds[0]

    arrange(HOMES, {profile.id for profile in PROFILES})
    async with ClientSession(timeout=ClientTimeout(total=7)) as visitor:
        catalogue, driver = Catalogue(visitor), Driver()
        players = [Player(profile, catalogue, driver, monitor) for profile in PROFILES]
        for player in players:
            player.peers = lambda own=player: [p.remote.shelf for p in players if p.remote and p is not own]
        runner = web.AppRunner(application(players), access_log=None, shutdown_timeout=3)
        local = None
        try:
            await asyncio.gather(*(player.open() for player in players[:READY]), return_exceptions=True)
            if not any(player.remote for player in players):
                raise RuntimeError("No player")
            await runner.setup()
            await web.TCPSite(runner, "172.30.32.1", 8973).start()
            if login_socket:
                local = await asyncio.start_unix_server(lambda r, w: local_login.serve(players, r, w),
                                                        sock=login_socket, limit=4096, cleanup_socket=False)
            print("Biblo GO! ready via Supervisor ingress.")
            while not stop.is_set():
                await tend(players)
                await asyncio.sleep(.3)
        finally:
            if local:
                local.close()
                local.close_clients()
            await runner.cleanup()
            await asyncio.gather(*(player.close() for player in players), return_exceptions=True)
            control.close()


if __name__ == "__main__":
    # Playwright's and other exceptions can include an address, a title or a selector.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run())
    except Exception as error:
        print(f"Biblo failed ({type(error).__name__}). Check the network connection and restart the app.")
        raise SystemExit(1) from None
