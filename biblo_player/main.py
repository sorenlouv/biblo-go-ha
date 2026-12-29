"""HA ingress remote for each persistent Biblo browser. Start via run.sh."""

import asyncio
import logging
import os
from pathlib import Path
import signal
import socket
import time

from aiohttp import web
from playwright.async_api import async_playwright, Error as BrowserError

from channel import Channel, PACING
from playback_health import report, SECOND_SIGNAL
import catalogue
import local_login
import onboarding
from signin import SignIn
from settings import NATIVE, PROFILES, TARGETS, USERS
import shelf
from policy import HEIGHT, WIDTH, LINKS, HOME, allowed, authorized, valid

HERE = Path(__file__).parent
FOCUS = """() => {
    const el = document.activeElement;
    return !!el && (el.isContentEditable || el.tagName === 'TEXTAREA' ||
      (el.tagName === 'INPUT' && ['text', 'search', 'tel', 'number',
       'email', 'password', 'url'].includes(el.type)));
}"""
HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'; "
                               "img-src 'self' https://fbiinfo-present.dbc.dk; base-uri 'none'; form-action 'none'; object-src 'none'",
}


async def guard(route, request):
    top = request.is_navigation_request() and request.frame.parent_frame is None
    if allowed(request.url, top):
        await route.continue_()
    else:
        await route.abort()


class Remote:
    def __init__(self, context, send, profile=PROFILES[0]):
        self.profile = profile
        self.context = context
        self.shelf = shelf.Shelf(self, send, profile=profile)
        self.lock = asyncio.Lock()
        self.signin = SignIn(self, profile.home / "manual-login")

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
            print("Library unavailable at startup. Retry with Home.")

    @web.middleware
    async def ingress(self, request, handler):
        user = request.headers.get("X-Remote-User-Name")
        if not authorized(request.remote, user, USERS):
            raise web.HTTPForbidden()
        try:
            response = await handler(request)
        except BrowserError:
            response = web.json_response({"ok": False}, status=503)
        response.headers.update(HEADERS)
        return response

    async def static(self, request):
        # Only the explicit static routes registered below reach this handler.
        route = request.path.removeprefix(self.profile.prefix)
        if route == "/browser":
            await self.signin.dismiss_own_form("ingress:" + request.headers["X-Remote-User-Name"])
            if self.signin.active:
                raise web.HTTPConflict()
            # A parent may sign out or change account in GO!. Leave the
            # development login paused across restarts until confirmed.
            self.pause_local_login()
            self.shelf.clear_library()
        name = {"/": "index.html", "/browser": "browser.html"}.get(route, route[1:])
        return web.FileResponse(HERE / name)

    async def frame(self, request):
        if self.signin.active:
            raise web.HTTPConflict()
        async with self.lock:
            page = self.page
            focused = await page.evaluate(FOCUS)
            image = await page.screenshot(type="jpeg", quality=78, timeout=3000)
        return web.Response(body=image, content_type="image/jpeg",
                            headers={"X-Biblo-Input": "1" if focused else "0"})

    async def status(self, request):
        data = report(SECOND_SIGNAL) if self.profile.second else report()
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
                                      sleepUntil=self.shelf.sleep_until, saveError=self.shelf.save_error,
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
    def same_origin(request, *, allow_http=False):
        headers = request.headers
        host = headers.get("X-Forwarded-Host")
        scheme = headers.get("X-Forwarded-Proto")
        return (host and (scheme == "https" or (allow_http and scheme == "http"))
                and headers.get("Origin") == f"{scheme}://{host}"
                and headers.get("Sec-Fetch-Site", "same-origin") == "same-origin")

    async def login(self, request):
        if not self.same_origin(request, allow_http=True):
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

    def pause_local_login(self):
        try:
            if not self.signin.manual.exists():
                self.signin.manual.touch()
        except OSError:
            raise web.HTTPServiceUnavailable() from None

    async def control(self, request):
        data = await self.input_data(request)
        if not valid(data):
            raise web.HTTPBadRequest()
        if data["action"] == "text" and not self.same_origin(request):
            raise web.HTTPForbidden()
        if self.signin.active:
            raise web.HTTPConflict()
        # A status check may have confirmed the old account since this
        # browser was opened. Never undo a subsequent deliberate sign-out.
        if data["action"] in ("click", "key", "text"):
            self.pause_local_login()
        self.shelf.intervene()
        async with self.lock:
            if self.shelf.cleanup_pause:
                await self.shelf.pause(self.page)
            await self.perform(data)
        return web.json_response({"ok": True})

    async def perform(self, data):
        action = data["action"]
        page = self.page
        if action in LINKS or action in ("back", "reload"):
            await self.shelf.checkpoint()
            self.shelf.forget()
        if action in LINKS:
            # Close any authentication popup before intentionally changing the book.
            for popup in self.tabs[1:]:
                await popup.close()
            page = self.page
            await page.goto(LINKS[action], wait_until="commit")
        elif action == "reload":
            await page.reload(wait_until="commit")
        elif action == "back":
            if len(self.tabs) > 1:
                await page.close()
            else:
                await page.go_back(wait_until="commit")
        elif action == "click":
            await page.mouse.click(data["x"], data["y"])
        elif action == "scroll":
            await page.mouse.move(data["x"], data["y"])
            await page.mouse.wheel(0, data["dy"])
        elif action == "pause":
            await self.shelf.pause(page)
        elif action == "key":
            await page.keyboard.press(data["key"])
        elif action == "text":
            if not allowed(page.url, True) or not await page.evaluate(FOCUS):
                raise web.HTTPConflict()
            await page.keyboard.insert_text(data["text"])

    def routes(self, app):
        # Bind each URL to one immutable account. Selecting a room on one
        # phone cannot retarget another client's outstanding requests.
        prefix = self.profile.prefix
        for route in ["/", "/browser", "/app.js", "/app.css", "/shelf.js", "/shelf.css",
                      "/speakers.js", "/volume.js", "/queue.js", "/rooms.js"]:
            app.router.add_get(prefix + route, self.static)
        for route, handler in (("/frame", self.frame), ("/status", self.status), ("/books", self.shelf.books)):
            app.router.add_get(prefix + route, handler)
        for route, handler in (("/login", self.login), ("/control", self.control), ("/speaker", self.speaker),
                               ("/search", self.shelf.search), ("/queue", self.shelf.edit_queue),
                               ("/play", self.shelf.play)):
            app.router.add_post(prefix + route, handler)

    def room(self):
        shelf = self.shelf
        linked = shelf.link.player
        bound = bool(linked and self.tabs and shelf.matches(self.page) and shelf.current)
        return dict(**shelf.configuration(), output=linked, loading=shelf.loading or bool(shelf.prepared),
                    book=shelf.current if bound else None, timelineId=shelf.timeline_id if bound else None,
                    held=shelf.link.held, sleepUntil=shelf.sleep_until,
                    playout=shelf.rescue.display()[0] if bound else None)


def application(remotes):
    async def rooms(request):
        return web.json_response({"rooms": [r.room() for r in remotes]})

    async def idle(request):
        return web.json_response({"idle": await all_idle(remotes)})

    app = web.Application(middlewares=[remotes[0].ingress], client_max_size=2048)
    app.cleanup_ctx.append(catalogue.lifecycle)
    for remote in remotes:
        remote.routes(app)
    app.router.add_get("/rooms", rooms)
    app.router.add_get("/idle", idle)
    onboarding.register_setup(app, USERS, profiles=True)
    return app


async def all_idle(remotes):
    return (all(await asyncio.gather(*(r.signin.idle() for r in remotes)))
            and not any(r.signin.active or r.shelf.loading or r.shelf.prepared for r in remotes))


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


async def watch_player(remote, channel, pacing):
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
            book = remote.shelf.rescue
            starting = book.tracking() and time.monotonic() - book.playout.started < 3
            await asyncio.sleep(.3 if starting else 1)
    finally:
        remote.shelf.intervene()
        monitor.cancel()
        warm.cancel()
        await asyncio.gather(monitor, warm, return_exceptions=True)


async def run():
    channels = [Channel(int(os.environ.pop("SECOND_GUARD_FD" if p.second else "GUARD_FD")))
                for p in PROFILES]
    login_fd = os.environ.pop("LOGIN_FD", None)
    login_socket = socket.socket(fileno=int(login_fd)) if login_fd is not None else None
    if login_socket:
        login_socket.set_inheritable(False)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    children, pacers, remotes, tasks = [], [], [], []

    async def launch(pw, profile):
        # Separate servers prevent even a browser using the default sink
        # from mixing two rooms. Never inherit either account's guard pipe.
        runtime = Path("/tmp/biblo/second" if profile.second else "/tmp/biblo")
        runtime.mkdir(mode=0o700, exist_ok=True)
        profile.home.mkdir(mode=0o700, exist_ok=True)
        audio = runtime / "audio"
        env = dict(os.environ, HOME=str(profile.home), PULSE_SERVER="unix:" + str(audio),
                   XDG_RUNTIME_DIR=str(runtime), BIBLO_SECOND="1" if profile.second else "0")

        async def start(*args, stdin=asyncio.subprocess.DEVNULL):
            children.append(await asyncio.create_subprocess_exec(*args, stdin=stdin, env=env,
                                                                  stdout=asyncio.subprocess.DEVNULL))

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
        pacers.append(Channel(writer.detach(), hints=True))
        with reader:
            await start("python3", "-B", "/app/sender.py", stdin=reader)
        context = await pw.firefox.launch_persistent_context(
            str(profile.home / "profile"), env=env, headless=True, locale="da-DK",
            viewport={"width": WIDTH, "height": HEIGHT}, accept_downloads=False,
            service_workers="block", firefox_user_prefs={
                "signon.rememberSignons": False, "browser.formfill.enable": False,
                "browser.cache.disk.enable": False, "browser.sessionstore.resume_from_crash": False,
                "media.peerconnection.enabled": False, "media.autoplay.default": 0,
                "browser.tabs.warnOnClose": False,
            })
        context.on("close", lambda *_: stop.set())
        remotes.append(Remote(context, channels[len(remotes)].send, profile))

    try:
        async with async_playwright() as pw:
            for profile in PROFILES:
                await launch(pw, profile)
            await asyncio.gather(*(r.open() for r in remotes))
            runner = web.AppRunner(application(remotes), access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "172.30.32.1", 8973).start()
            local = None
            if login_socket:
                # The opt-in Mac helper only signs in the original account.
                local = await asyncio.start_unix_server(
                    lambda r, w: local_login.serve(remotes[0].signin, r, w,
                                                   others=[other.signin for other in remotes[1:]]),
                    sock=login_socket, limit=4096, cleanup_socket=False)
            print("Biblo GO! ready via Supervisor ingress.")
            tasks = [asyncio.create_task(watch_player(*args)) for args in zip(remotes, channels, pacers)]
            try:
                while not stop.is_set():
                    if any(task.done() for task in tasks) or any(p.returncode is not None for p in children):
                        raise RuntimeError("A helper stopped")
                    await asyncio.sleep(.3)
            finally:
                if local:
                    local.close()
                    local.close_clients()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await runner.cleanup()
                await asyncio.gather(*(r.shelf.checkpoint() for r in remotes), return_exceptions=True)
                await asyncio.gather(*(r.context.close() for r in remotes), return_exceptions=True)
    finally:
        for pipe in channels + pacers:
            pipe.socket.close()
        for process in reversed(children):
            if process.returncode is None:
                process.terminate()
            await process.wait()


if __name__ == "__main__":
    # Playwright exceptions can include a URL, a selector or text typed into a form.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run())
    except Exception as error:
        print(f"Biblo failed ({type(error).__name__}). Check audio and browser startup.")
        raise SystemExit(1) from None
