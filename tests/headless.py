"""Offline container test: the real launcher, web server, Firefox, PulseAudio and VBAN sender.

Only GO! and the library (go.py), the speaker monitors and the app's address in HA are stand-ins.
All receivers are loopback sockets inside the container, which has no network.
"""
import asyncio
from contextlib import suppress
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import sys
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path[:0] = ["/app", "/tests"]
from go import NAME, SITE, Go

TONES = {1: 440, 2: 880, 3: 1320}
UNUSED = 4  # Seconds, instead of ten minutes.
STUCK = 2  # Seconds, instead of half a minute.
HANG = Path("/tmp/hang")


def book(number):
    return f"work-of:870970-basis:100{number}"


def output(number):
    return "abc"[number - 1]


def notes(kind, number):
    """What the player has seen of one profile's Firefox."""
    file = Path(f"/tmp/{kind}-{number}")
    return set(file.read_text().split()) if file.exists() else set()


# In the app's own process.

def note(kind, number, text):
    with Path(f"/tmp/{kind}-{number}").open("a") as file:
        file.write(text + "\n")


async def knock(context, visits, port):
    """Let pages try this machine in every way they could. Return how many of the attempts got there."""
    before = len(visits)
    for address in (f"http://127.0.0.1:{port}/", f"https://127.0.0.1:{port}/", f"http://localhost:{port}/"):
        # Firefox can try an address again after its error, which would interrupt the next one on the same page.
        page = await context.new_page()
        with suppress(Exception):
            await page.goto(address, timeout=5000)
        await page.close()
    page = await context.new_page()
    await page.evaluate("""port => new Promise(done => {
        const socket = new WebSocket(`ws://127.0.0.1:${port}/`);
        socket.onerror = socket.onclose = () => done();
    })""", port)
    await page.close()
    return len(visits) - before


async def wall(context, playwright):
    """GO!'s page cannot reach this machine or the home network. A Firefox without our settings can."""
    visits = []

    def visit(_, writer):
        visits.append(1)
        writer.close()

    async with await asyncio.start_server(visit, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        walled = await knock(context, visits, port)
        other = await playwright.firefox.launch(headless=True)
        free = await knock(await other.new_context(), visits, port)
        await other.close()
    note("wall", 3, f"walled:{walled} free:{min(free, 4)}")


async def hang(context):
    """Keep GO!'s page busy for ever, once the test asks for it."""
    while not HANG.exists():
        await asyncio.sleep(.1)
    note("hung", 2, "yes")
    with suppress(Exception):
        await context.pages[0].evaluate("for (;;);")


async def player():
    import browser
    import library
    import main
    import policy

    assert os.getuid() == 10001 and "DISPLAY" not in os.environ and not shutil.which("Xvfb")
    assert "SUPERVISOR_TOKEN" not in os.environ
    launch, bind = browser.Browser.launch, main.web.TCPSite
    tasks = []

    async def offline(self, stack):
        context, number = await launch(self, stack), self.profile.id

        async def answer(route):
            url = route.request.url
            if urlsplit(url).hostname in ("127.0.0.1", "localhost"):
                return await route.continue_()
            if url.startswith(policy.HOME):
                cookies = SimpleCookie((await route.request.all_headers()).get("cookie", ""))
                note("login", number, cookies["SSESSexample"].value if "SSESSexample" in cookies else "guest")
            if "?device=" in url:
                note("device", number, url.rpartition("=")[2])
            await go.route(route)

        await context.route("**/*", answer)
        if number == 3:
            tasks.append(asyncio.create_task(wall(context, self.driver.running)))
        if number == 2 and not notes("hung", 2):
            tasks.append(asyncio.create_task(hang(context)))
        return context

    async with Go() as go:
        for number, tone in TONES.items():
            go.lend({"id": book(number), "title": str(number)}, tone=tone)
            go.patrons.add(f"listener-{number}")
            home = main.HOMES / str(number)
            if not home.exists():  # Somebody signed in once. After that the app has to keep the login.
                home.mkdir(mode=0o700)
                jar = library.CookieJar(quote_cookie=False)
                go.sign_in(jar, f"listener-{number}")
                jar.save(home / "library.json")
        with (patch.object(browser.Browser, "launch", offline), patch.multiple(main, UNUSED=UNUSED, STUCK=STUCK),
              patch.object(main, "ClientSession", go.session), patch.object(library, "ClientSession", go.session),
              patch.object(main, "authorized", lambda *_: True),
              patch.object(main.web, "TCPSite", lambda runner, *_: bind(runner, "127.0.0.1", 8973))):
            await main.run()


# The test itself, in place of the Supervisor.

def call(path, body):
    request = Request("http://127.0.0.1:8973/" + path, data=json.dumps(body).encode() if body else None,
                      headers={"X-Biblo": "1", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except HTTPError as error:
        raise AssertionError(path, body, error.code, error.read()) from None


async def ask(path, **body):
    return await asyncio.to_thread(call, path, body)


async def start(number):
    """The two steps of a tap: the speaker connects while GO!'s player opens the loan."""
    began, chosen = time.monotonic(), dict(id=book(number), output=output(number))
    reply = await ask(f"{number}/play", action="prepare", intent="loan", **chosen)
    state = await ask(f"{number}/play", action="loan", ticket=reply["ticket"], **chosen)
    assert state["playing"] and state["book"]["id"] == book(number), state
    print(f"Profile {number} played {time.monotonic() - began:.1f} s after a tap.")


def programs(*words):
    """What the app has running, besides itself. Any user may read another one's command lines."""
    found = []
    for folder in Path("/proc").iterdir():
        with suppress(OSError):
            if folder.name.isdecimal() and folder.stat().st_uid == 10001:
                line = (folder / "cmdline").read_bytes().replace(b"\0", b" ").decode()
                if any(word in line for word in words or ("firefox", "pulseaudio", "parec", "sender.py", "/driver/")):
                    found.append(line[:200])
    return found


async def replaced(number):
    """Wait until the app has given up a Firefox that hangs, and start the book again at once."""
    began = time.monotonic()
    while True:
        with suppress(AssertionError):  # No answer comes from its page until then.
            if not (await ask(f"{number}/status"))["playing"]:
                break
        await asyncio.sleep(.1)
    print(f"Firefox was given up after {time.monotonic() - began:.1f} s.")
    await start(number)


async def ended(*words):
    async with asyncio.timeout(30):
        while programs(*words):
            await asyncio.sleep(.2)


def receiver(number):
    """A fresh buffer. Older sound would pass for that of now."""
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    udp.bind(("127.0.0.1", 6979 + number))
    udp.setblocking(False)
    return udp


async def hears(udp, number, tone):
    import sender

    header = sender.HEADERS[sender.PCM.size]
    stream = b"Biblo" if number == 1 else b"Biblo%d" % number
    packet = await asyncio.get_running_loop().sock_recv(udp, 1200)
    assert packet[:24] == header[:8] + stream.ljust(16, bytes(1))
    pcm = sender.PCM.unpack(packet[28:])[::2]
    if max(map(abs, pcm)) <= 64:
        return not tone
    # 256 frames span ~5 zero crossings at 440 Hz, ~10 at 880 Hz, ~15 at 1320 Hz.
    crossings = sum((a < 0) != (b < 0) for a, b in zip(pcm, pcm[1:]))
    return abs(crossings - 512 * tone / 44100) < 1.4


async def expect(*tones):
    """Each profile's receiver gets its own tone, or silence, and nothing from the others. None: no packets at all."""
    receivers = [receiver(number) for number in range(1, len(tones) + 1)]
    try:
        async with asyncio.timeout(30):
            streak = 0
            while streak < 45:
                heard = await asyncio.gather(*(hears(udp, n, tone) for n, (udp, tone)
                                               in enumerate(zip(receivers, tones), 1) if tone is not None))
                streak = streak + 1 if all(heard) else 0
            for udp, tone in zip(receivers, tones):
                if tone is None:
                    with suppress(BlockingIOError):
                        raise AssertionError("sound from a profile without a player", udp.recv(1200)[:28])
    finally:
        for udp in receivers:
            udp.close()


async def test():
    import local_login
    import runner

    # Use the same socket permissions as an opt-in install.
    folder = Path("/config/login")
    assert local_login.listener(folder) is None
    folder.mkdir(mode=0o700, parents=True)
    for path in (Path("/data/home"), Path("/tmp/biblo")):
        path.mkdir(mode=0o700, parents=True)
        os.chown(path, 10001, 10001)
    create, monitored = asyncio.create_subprocess_exec, []
    config = dict(users=["demo"], go_host=SITE, ma_origin="",
                  profiles=[dict(id=n, name=str(n), source=f"source-{n}") for n in range(1, 11)],
                  speakers=[dict(label=k, player=k, cast=k, ma_id=k, cast_uuid=k) for k in "abc"])

    async def launch(*args, **kwargs):
        if args[-1] == "/app/guard.py":
            shared = json.loads(kwargs["env"]["BIBLO_CONFIG"])
            assert [s["player"] for s in shared["speakers"]] == ["a", "b", "c"]
            assert sorted(p["id"] for p in shared["profiles"]) == list(range(1, 11))
            assert "users" not in shared and len(kwargs["pass_fds"]) == 1
            monitored.append(shared["profiles"][0]["id"])
            args = (*args[:-1], "-c", "import time; time.sleep(600)")
        else:
            assert args[-1] == "/app/main.py"
            args = (*args[:-1], __file__, "player")
        return await create(*args, **kwargs)

    async def opened():
        app = asyncio.create_task(runner.run(config))
        async with asyncio.timeout(30):
            while True:
                with suppress(OSError):
                    if (await ask("1/books"))["books"] and (await ask("2/books"))["books"]:
                        return app
                assert not app.done()
                await asyncio.sleep(.1)

    async def stop(app):
        began = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        await app
        # The Supervisor kills the app after the 20 s in config.yaml.
        assert time.monotonic() - began < 15
        assert not programs()

    async def helper():
        reader, writer = await asyncio.open_unix_connection(str(folder / "biblo.sock"))
        peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        assert struct.unpack("3i", peer)[1:] == (10001, 10001)
        writer.write(b"status\n")
        await writer.drain()
        result = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        assert result["build"] == local_login.build() and len(result["profiles"]) == 10
        return [(p["account"], p["state"]) for p in result["profiles"][:3]]

    with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
        app = await opened()
        try:
            # Allow Firefox to start on slower builders.
            async with asyncio.timeout(200):
                # A visit has Firefox on its way. Without another one it ends again.
                assert monitored == [1, 2]
                assert await helper() == [(NAME, "idle"), (NAME, "idle"), (None, "idle")]
                await ended()
                await start(1)
                await expect(440)
                await start(2)
                await expect(440, 880)
                assert await helper() == [(NAME, "busy"), (NAME, "busy"), (None, "idle")]
                assert not (await ask("1/play", action="pause", output="a"))["playing"]
                await expect(0, 880)
                assert (await ask("1/play", action="resume", output="a"))["playing"]
                await expect(440, 880)
                # Stop ends one Firefox with its sound, and leaves the other alone.
                await ask("1/play", action="stop")
                await ended("/data/home/1/", "/tmp/biblo/1/")
                assert len(programs("sender.py")) == 1
                await expect(None, 880)
                state = await ask("1/status")
                assert (state["book"]["id"], state["loaded"], state["playing"]) == (book(1), True, False), state
                await start(1)
                await expect(440, 880)
                # Opening any other profile starts it next to them.
                assert book(3) in [b["id"] for b in (await ask("3/books"))["books"]]
                assert monitored == [1, 2, 3]
                await start(3)
                await expect(440, 880, 1320)
                while not notes("wall", 3):
                    await asyncio.sleep(.2)
                assert notes("wall", 3) == {"walled:0", "free:4"}, notes("wall", 3)
        finally:
            await stop(app)
        devices = {number: notes("device", number) for number in TONES}
        assert len(set.union(*devices.values())) == 3 and all(devices.values()), devices
        app = await opened()
        try:
            async with asyncio.timeout(160):
                await start(1)
                await start(2)
                await expect(440, 880)
                # The next Firefox needs the folder of the one that hangs. Nobody else notices.
                HANG.touch()
                await replaced(2)
                await expect(440, 880)
        finally:
            await stop(app)
    # Each Firefox only ever had its own profile's login, and GO! still knows it as the same device.
    assert [notes("login", number) for number in TONES] == [{f"listener-{number}"} for number in TONES]
    assert devices == {number: notes("device", number) for number in TONES}
    print("Three isolated Firefoxes on demand, sound, pause, stop, network wall, a Firefox that hangs "
          "and logins kept across a restart passed.")


if __name__ == "__main__":
    asyncio.run(player() if sys.argv[1:] == ["player"] else test())
