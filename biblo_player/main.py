"""HA ingress for the Biblo shelves and headless players. Start via run.sh."""

import asyncio
from contextlib import AsyncExitStack, suppress
import logging
import os
from pathlib import Path
import shutil
import signal
import socket
import time

from aiohttp import web
from playwright.async_api import async_playwright, Error as BrowserError

from account import Account
from channel import Channel, PACING
from playback_health import report
import catalogue
import local_login
import onboarding
from signin import SignIn
from settings import HOMES, NATIVE, PROFILES, TARGETS, USERS
import shelf
from policy import HEIGHT, WIDTH, HOME, allowed, authorized

HERE = Path(__file__).parent
HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'; "
                               "img-src 'self' https://fbiinfo-present.dbc.dk; base-uri 'none'; form-action 'none'; object-src 'none'",
}
PAGES = ("", "shelf.js", "shelf.css", "speakers.js", "volume.js", "queue.js", "rooms.js")
# Each running profile takes about 400 MB and a fifth of a core. Keep the
# two used last ready, and start any other when somebody opens it.
READY = 2
UNUSED = 300
RETRY = 30
RUNTIME = Path("/tmp/biblo")


async def guard(route, request):
    top = request.is_navigation_request() and request.frame.parent_frame is None
    if allowed(request.url, top):
        await route.continue_()
    else:
        await route.abort()


@web.middleware
async def ingress(request, handler):
    user = request.headers.get("X-Remote-User-Name")
    if not authorized(request.remote, user, USERS):
        raise web.HTTPForbidden()
    try:
        response = await handler(request)
    except BrowserError:
        response = web.json_response({"ok": False}, status=503)
    response.headers.update(HEADERS)
    return response


class Remote:
    def __init__(self, context, send, profile=None):
        self.profile = profile or PROFILES[0]
        self.context = context
        self.shelf = shelf.Shelf(self, send, profile=self.profile)
        self.lock = asyncio.Lock()
        self.signin = SignIn(self)

    @property
    def tabs(self):
        return [page for page in self.context.pages if self.shelf.visible(page)]

    @property
    def page(self):
        tabs = self.tabs
        if not tabs:
            raise BrowserError("Player closed")
        return tabs[-1]

    async def open(self):
        await self.context.route("**/*", guard)
        for page in self.tabs[1:]:
            await page.close()
        if not self.tabs:
            await self.context.new_page()
        self.context.set_default_timeout(6000)
        try:
            await self.page.goto(HOME, wait_until="commit", timeout=15000)
        except BrowserError:
            print("Library unavailable at startup. Refresh the shelf to retry.")

    async def status(self, request):
        data = report(self.profile.signal)
        now = time.time()
        active = now - (data.get("last_signal_at") or 0) < 3
        ready = now - data.get("updated_at", 0) < 4 and bool(self.tabs)
        page = self.page if self.tabs else None
        timeline = self.shelf.timeline_id
        player = await shelf.player_state(page) if page else {"loaded": False, "playing": False}
        bound = bool(self.tabs and self.page is page and self.shelf.matches(page)
                     and timeline == self.shelf.timeline_id)
        if player["playing"]:
            # Keep GO! transport state for Pause and control logic. The shelf
            # separately displays what has likely reached this specific Nest.
            monitor = self.shelf.rescue
            mode, position = monitor.display() if bound else ("unknown", None)
            player.update(playout=mode, listenPosition=position, output=self.shelf.link.player)
            if mode == "waiting" and monitor.playout.first is not None:
                player["startPosition"] = monitor.playout.first
        finished = self.shelf.at_end(player) if bound else shelf.finished(player)
        can_queue = bound and player["loaded"] and not finished and self.shelf.can_queue()
        return web.json_response(dict(ready=ready, signIn=self.signin.generation, guest=bool(self.shelf.guest_at),
                                      **player, finished=finished, canQueue=can_queue,
                                      **self.shelf.queue.status(),
                                      signal=active, **self.shelf.configuration(),
                                      book=self.shelf.current if bound else None,
                                      timelineId=self.shelf.timeline_id if bound else None,
                                      point=self.shelf.last_point if bound else None,
                                      syncError=self.shelf.sync_error, loading=self.shelf.loading,
                                      handoff=self.shelf.handoff, sleepUntil=self.shelf.sleep_until, saveError=self.shelf.save_error,
                                      restoreError=self.shelf.restore_error))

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
        return web.json_response({"state":await self.signin.submit(owner, ticket, data)})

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
                and not (s.loading or s.prepared or s.native) and self.tabs):
            async with self.lock:
                page, serial = self.page, s.serial
                try:
                    # A slow tab must not hold up controls on the other shelf.
                    async with asyncio.timeout(.5):
                        state = await shelf.player_state(page)
                    resume = (s.unchanged_pause(page, state) and await s.rescue.confirm("paused")
                              and serial == s.serial and bool(self.tabs) and self.page is page
                              and not (s.sleep_until and s.sleep_until <= time.time()))
                except (BrowserError, TimeoutError):
                    pass
        linked = s.link.player
        bound = bool(linked and self.tabs and s.matches(self.page) and s.current)
        return dict(**s.configuration(), output=linked, loading=s.loading or bool(s.prepared),
                    book=s.current if bound else None, timelineId=s.timeline_id if bound else None,
                    held=s.link.held, canResume=bool(resume), sleepUntil=s.sleep_until,
                    playout=s.rescue.display()[0] if bound else None)


def application(players):
    """Bind every URL to one profile. Choosing another on a phone cannot retarget its outstanding requests."""
    by_id = {str(player.profile.id): player for player in players}

    async def home(request):
        return web.Response(status=302, headers={"Location": f"{players[0].profile.id}/"})

    async def page(request):
        if request.match_info["id"] not in by_id:
            # A phone can still show a profile that has been removed.
            return web.Response(status=302, headers={"Location": "../"})
        # Only the names registered below reach this handler.
        return web.FileResponse(HERE / (request.path.rsplit("/", 1)[1] or "index.html"))

    def control(handler):
        async def handle(request):
            player = by_id.get(request.match_info["id"])
            if not player:
                return web.json_response({"error": "retired"}, status=410)
            return await handler(await player.open())(request)
        return handle

    async def rooms(request):
        return web.json_response({"rooms": await asyncio.gather(*(p.remote.room() for p in players if p.remote))})

    async def idle(request):
        return web.json_response({"idle": all(await asyncio.gather(*(p.idle() for p in players)))})

    async def accounts(request):
        return web.json_response({"accounts": [dict(id=p.profile.id, name=p.profile.name, **p.login()) for p in players]})

    app = web.Application(middlewares=[ingress], client_max_size=2048)
    app.cleanup_ctx.append(catalogue.lifecycle)
    app.router.add_get("/", home)
    for name in PAGES:
        app.router.add_get("/{id}/" + name, page)
    for method, name, handler in (
            ("GET", "status", lambda r: r.status), ("GET", "books", lambda r: r.shelf.books),
            ("POST", "login", lambda r: r.login), ("POST", "speaker", lambda r: r.speaker),
            ("POST", "search", lambda r: r.shelf.search), ("POST", "queue", lambda r: r.shelf.edit_queue),
            ("POST", "play", lambda r: r.shelf.play)):
        app.router.add_route(method, "/{id}/" + name, control(handler))
    app.router.add_get("/rooms", rooms)
    app.router.add_get("/idle", idle)
    app.router.add_get("/accounts", accounts)
    onboarding.register_setup(app, USERS, profiles=True)
    return app


async def listen(channel, books, pacing):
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
            pacing.send(verb, key, value)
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


async def end(process):
    if process.returncode is None:
        process.terminate()
    await process.wait()


async def finish(remote):
    """Save the place in the book and the login before Firefox closes."""
    with suppress(BrowserError, TimeoutError):
        async with asyncio.timeout(5):
            await remote.shelf.checkpoint()
            await remote.shelf.keep_login()
    # The Supervisor allows 20 s to stop every profile. A Firefox that hangs
    # must not hold up the app.
    with suppress(BrowserError, TimeoutError):
        async with asyncio.timeout(8):
            await remote.context.close()


class Player:
    """One profile's Firefox, private audio and speaker monitor. Started when somebody opens the profile."""

    def __init__(self, profile, pw=None, monitor=None):
        self.profile, self.pw, self.monitor = profile, pw, monitor
        self.peers = lambda: ()
        self.door = asyncio.Lock()
        self.remote = self.resources = self.watching = None
        self.processes, self.closed = [], False
        self.used, self.failed = 0, float("-inf")

    def login(self):
        """The name is only for the list of profiles, never for shared room listings or status updates."""
        login = Account(self.profile.home).load()
        return dict(signedIn=bool(login), account=login and login["name"])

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
            not remote or await remote.signin.idle(**kwargs) and not remote.signin.active)

    def unused(self):
        return time.monotonic() - self.used > UNUSED

    def broken(self):
        return self.closed or self.watching.done() or any(p.returncode is not None for p in self.processes)

    async def start(self):
        # Separate servers prevent even a browser using the default sink
        # from mixing two rooms. Never inherit another profile's guard pipe.
        profile = self.profile
        runtime = RUNTIME / str(profile.id)
        for folder in (runtime, profile.home):
            folder.mkdir(mode=0o700, exist_ok=True)
        audio = runtime / "audio"
        audio.unlink(missing_ok=True)
        env = dict(os.environ, HOME=str(profile.home), PULSE_SERVER="unix:" + str(audio),
                   XDG_RUNTIME_DIR=str(runtime), BIBLO_PROFILE=str(profile.id))
        self.processes, self.closed = [], False

        async with AsyncExitStack() as stack:
            async def start(*args, stdin=asyncio.subprocess.DEVNULL):
                process = await asyncio.create_subprocess_exec(*args, stdin=stdin, env=env,
                                                               stdout=asyncio.subprocess.DEVNULL)
                stack.push_async_callback(end, process)
                self.processes.append(process)

            guard = Channel(await self.monitor(profile.id))
            stack.callback(guard.socket.close)
            await start("pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disable-shm=yes",
                        f"--load=module-native-protocol-unix socket={audio} auth-anonymous=1",
                        "--load=module-null-sink sink_name=biblo rate=44100 channels=2 format=s16le")
            for _ in range(100):
                if audio.is_socket():
                    break
                await asyncio.sleep(.1)
            else:
                raise RuntimeError("Private audio missing")
            writer, reader = socket.socketpair(type=socket.SOCK_DGRAM)
            pacing = Channel(writer.detach(), hints=True)
            stack.callback(pacing.socket.close)
            with reader:
                await start("python3", "-B", "/app/sender.py", stdin=reader)
            context = await self.pw.firefox.launch_persistent_context(
                str(profile.home / "profile"), env=env, headless=True, locale="da-DK",
                viewport={"width": WIDTH, "height": HEIGHT}, accept_downloads=False,
                service_workers="block", firefox_user_prefs={
                    "signon.rememberSignons": False, "browser.formfill.enable": False,
                    "browser.cache.disk.enable": False, "browser.sessionstore.resume_from_crash": False,
                    "media.peerconnection.enabled": False, "media.autoplay.default": 0,
                    "browser.tabs.warnOnClose": False,
                })
            context.on("close", self.lost)
            remote = Remote(context, guard.send, profile)
            stack.push_async_callback(finish, remote)
            remote.shelf.peers = self.peers
            await remote.open()
            self.watching = asyncio.create_task(self.watch(remote, guard, pacing))
            stack.push_async_callback(self.unwatch)
            self.remote, self.resources = remote, stack.pop_all()

    def lost(self, *_):
        self.closed = True

    async def unwatch(self):
        self.watching.cancel()
        await asyncio.gather(self.watching, return_exceptions=True)

    async def watch(self, remote, channel, pacing):
        monitor = asyncio.create_task(listen(channel, remote.shelf, pacing))
        warm = asyncio.create_task(remote.shelf.warm())
        try:
            while True:
                if monitor.done():
                    raise RuntimeError("Speaker monitor stopped")
                if not remote.tabs:
                    remote.shelf.forget()
                    await remote.open()
                await remote.shelf.check_timer()
                if remote.shelf.link.player:
                    self.used = time.monotonic()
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
        if player.broken():
            print("GO! player stopped unexpectedly. It starts again on the next visit.")
            player.failed = time.monotonic()
            await player.close()
        elif place >= READY and player.unused():
            with suppress(BrowserError, TimeoutError):
                async with asyncio.timeout(3):
                    idle = await player.idle(paused=True)
                # Somebody may have opened it during that check.
                if idle and player.unused():
                    await player.close()


def arrange(homes, numbers):
    """One folder per profile. A removed profile must not leave its login or bookmarks to the next one."""
    # Until version 2 the first profile lived in the top folder, and the other one in "second".
    first = ("profile", "bookmarks.sqlite3-journal", "bookmarks.sqlite3", "login-incomplete")
    for number, old, new in ((2, "second", "2"), *((1, name, "1/" + name) for name in first)):
        if number in numbers and (homes / old).exists() and not (homes / new).exists():
            (homes / new).parent.mkdir(mode=0o700, exist_ok=True)
            (homes / old).rename(homes / new)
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
    async with async_playwright() as pw:
        players = [Player(profile, pw, monitor) for profile in PROFILES]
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
    # Playwright exceptions can include a URL, a selector or text typed into a form.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run())
    except Exception as error:
        print(f"Biblo failed ({type(error).__name__}). Check audio and browser startup.")
        raise SystemExit(1) from None
