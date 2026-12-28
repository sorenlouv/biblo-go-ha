"""HA ingress remote for one persistent Biblo tab. Start via run.sh."""

import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import socket
import time

from aiohttp import web
from playwright.async_api import async_playwright, Error as BrowserError

import bridge
from channel import Channel, PACING
from playback_health import report
from rescue import Rescue
import catalogue
from settings import DISPLAY, NATIVE, TARGETS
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
    def __init__(self, context):
        self.context = context
        self.controller = shelf
        self.assets = HERE
        self.shelf = shelf.Shelf(self)
        self.requests = 0
        self.lock = asyncio.Lock()
        options = json.loads(Path("/tmp/biblo/options.json").read_text())
        self.users = options["users"]
        self.source = options["source"]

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
        if not authorized(request.remote, user, self.users):
            raise web.HTTPForbidden()
        self.requests += 1
        try:
            response = await handler(request)
        except BrowserError:
            response = web.json_response({"ok": False}, status=503)
        finally:
            self.requests -= 1
        response.headers.update(HEADERS)
        return response

    async def static(self, request):
        # Only the explicit static routes registered below reach this handler.
        if request.path == "/browser":
            # The visitor may sign out or change account in GO!.
            self.shelf.clear_library()
        name = {"/": "index.html", "/browser": "browser.html"}.get(request.path, request.path[1:])
        return web.FileResponse(self.assets / name)

    async def frame(self, request):
        async with self.lock:
            page = self.page
            focused = await page.evaluate(FOCUS)
            image = await page.screenshot(type="jpeg", quality=78, timeout=3000)
        return web.Response(body=image, content_type="image/jpeg",
                            headers={"X-Biblo-Input": "1" if focused else "0"})

    async def status(self, request):
        data = report()
        now = time.time()
        active = now - (data.get("last_signal_at") or 0) < 3
        ready = now - data.get("updated_at", 0) < 4 and bool(self.tabs)
        page = self.page if self.tabs else None
        timeline = self.shelf.timeline_id
        player = await self.controller.player_state(page) if page else {"loaded": False, "playing": False}
        bound = bool(self.tabs and self.page is page and self.shelf.matches(page)
                     and timeline == self.shelf.timeline_id)
        if player["playing"]:
            # Keep GO! transport state for Pause and control logic. The shelf
            # separately displays what has likely reached this specific Nest.
            monitor = self.shelf.rescue
            mode, position = monitor.display() if bound and monitor else ("unknown", None)
            player.update(playout=mode, listenPosition=position, output=self.shelf.link.player)
            if mode == "waiting" and monitor.playout.first is not None:
                player["startPosition"] = monitor.playout.first
        return web.json_response(dict(ready=ready, **player,
                                      finished=self.shelf.at_end(player) if bound else self.controller.finished(player),
                                      signal=active, source=self.source, speakers=DISPLAY,
                                      book=self.shelf.current if bound else None,
                                      timelineId=self.shelf.timeline_id if bound else None,
                                      point=self.shelf.last_point if bound else None,
                                      syncError=self.shelf.sync_error, loading=self.shelf.loading,
                                      sleepUntil=self.shelf.sleep_until, saveError=self.shelf.save_error,
                                      restoreError=self.shelf.restore_error,
                                      packets=data.get("packets"), dropped=data.get("dropped"),
                                      peak=data.get("peak")))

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

    async def speaker(self, request):
        """Check the live registry pair without publishing configured device IDs."""
        data = await self.input_data(request)
        matched = any(data == dict(player=p, cast=NATIVE[p], ma_id=ma, cast_uuid=uid)
                      for p, (ma, uid) in TARGETS.items())
        return web.json_response({"matched": matched})

    async def control(self, request):
        data = await self.input_data(request)
        if not valid(data):
            raise web.HTTPBadRequest()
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

    async def speaker_event(self, message):
        await self.shelf.speaker_event(message)

    async def books(self, request):
        return await self.shelf.books(request)

    async def search(self, request):
        return await self.shelf.search(request)

    async def play(self, request):
        return await self.shelf.play(request)

    def app(self):
        app = web.Application(middlewares=[self.ingress], client_max_size=2048)
        app.cleanup_ctx.append(catalogue.lifecycle)
        for route in ["/", "/browser", "/app.js", "/app.css", "/shelf.js", "/shelf.css", "/speakers.js", "/volume.js"]:
            app.router.add_get(route, self.static)
        app.router.add_get("/frame", self.frame)
        app.router.add_get("/status", self.status)
        app.router.add_post("/control", self.control)
        app.router.add_post("/speaker", self.speaker)
        app.router.add_get("/books", self.books)
        app.router.add_post("/search", self.search)
        app.router.add_post("/play", self.play)
        return app


async def run():
    channel = Channel(int(os.environ.pop("GUARD_FD")))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    children = []
    pacing = None

    async def start(*args, stdin=asyncio.subprocess.DEVNULL):
        process = await asyncio.create_subprocess_exec(*args, stdin=stdin,
                                                       stdout=asyncio.subprocess.DEVNULL)
        children.append(process)

    try:
        await start("Xvfb", ":99", "-screen", "0", "800x1000x24", "-nolisten", "tcp")
        await start("pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disable-shm=yes",
                    "--load=module-native-protocol-unix socket=/tmp/biblo/audio auth-anonymous=1",
                    "--load=module-null-sink sink_name=biblo rate=44100 channels=2 format=s16le")
        for _ in range(100):
            if Path("/tmp/biblo/audio").is_socket() and Path("/tmp/.X11-unix/X99").is_socket():
                break
            await asyncio.sleep(.1)
        else:
            raise RuntimeError("Private display or audio missing")
        # A separate one-way pipe carries only pacing hints. The sender
        # never receives HA state, the stream URL or browser commands.
        writer, reader = socket.socketpair(type=socket.SOCK_DGRAM)
        pacing = Channel(writer.detach(), hints=True)
        with reader:
            await start("python3", "-B", "/app/sender.py", "--control", stdin=reader)
        async with async_playwright() as pw:
            context = await pw.firefox.launch_persistent_context(
                "/data/home/profile", headless=False, locale="da-DK",
                viewport={"width": WIDTH, "height": HEIGHT}, accept_downloads=False,
                service_workers="block", firefox_user_prefs={
                    "signon.rememberSignons": False, "browser.formfill.enable": False,
                    "browser.cache.disk.enable": False, "browser.sessionstore.resume_from_crash": False,
                    "media.peerconnection.enabled": False, "media.autoplay.default": 0,
                    "browser.tabs.warnOnClose": False,
                })
            context.on("close", lambda *_: stop.set())
            remote = Remote(context)
            await remote.open()
            runner = web.AppRunner(remote.app(), access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "172.30.32.1", 8973).start()
            print("Biblo GO! ready via Supervisor ingress.")
            remote.shelf.rescue = Rescue(remote.shelf, channel.send)
            feed = None

            def receive(verb, key, value):
                nonlocal feed
                if verb in PACING or verb == "lead_pcm" or (verb == "cancel" and key == feed):
                    if verb in ("begin_pcm", "lead_pcm"):
                        feed = key
                    elif key == feed and verb in ("cancel", "end_pcm"):
                        feed = None
                    pacing.send(verb, key, value)
                else:
                    remote.shelf.rescue.message(verb, key, value)

            monitor = asyncio.create_task(channel.read(receive))
            warm = asyncio.create_task(remote.shelf.warm())
            listener = asyncio.create_task(bridge.listen(remote))
            try:
                while not stop.is_set():
                    if monitor is not None and monitor.done():
                        if feed:
                            pacing.send("end_pcm", feed)
                        pacing.socket.close()
                        print("GO! recovery disabled.")
                        remote.shelf.intervene()
                        remote.shelf.rescue = None
                        await asyncio.gather(monitor, return_exceptions=True)
                        monitor = None
                    if listener is not None and listener.done():
                        print("GO! speaker listener unavailable.")
                        await asyncio.gather(listener, return_exceptions=True)
                        remote.shelf.sync_error = True
                        listener = None
                    if any(p.returncode is not None for p in children):
                        raise RuntimeError("A helper stopped")
                    if not remote.tabs:
                        remote.shelf.forget()
                        await remote.open()
                    await remote.shelf.check_timer()
                    monitor_book = remote.shelf.rescue
                    starting = (monitor_book and monitor_book.tracking()
                                and time.monotonic() - monitor_book.playout.started < 3)
                    await asyncio.sleep(.3 if starting else 1)
            finally:
                remote.shelf.intervene()
                if monitor:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
                warm.cancel()
                if listener:
                    listener.cancel()
                    await asyncio.gather(listener, return_exceptions=True)
                await asyncio.gather(warm, return_exceptions=True)
                await runner.cleanup()
                await remote.shelf.checkpoint()
                await context.close()
    finally:
        if pacing:
            pacing.socket.close()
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
        print(f"Biblo failed ({type(error).__name__}). Check display, audio and browser startup.")
        raise SystemExit(1) from None
