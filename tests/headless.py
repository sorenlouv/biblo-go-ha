"""Offline Docker smoke test. Use the real launcher, browser, PulseAudio and VBAN sender.

Substitute the speaker monitors, HA bind address, GO! pages and library accounts.
All receivers are loopback sockets inside the unnetworked test container.
"""
import asyncio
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
from urllib.request import urlopen

sys.path.insert(0, "/app")
import local_login
import runner
import sender

TONES = {1: 440, 2: 880, 3: 1320}


def kept(number):
    """The library cookies that one profile's Firefox had when it started."""
    return Path(f"/tmp/cookies-{number}")


async def player():
    import main

    assert os.getuid() == 10001 and "DISPLAY" not in os.environ and not shutil.which("Xvfb")
    assert "SUPERVISOR_TOKEN" not in os.environ
    site = main.web.TCPSite

    async def cookies(remote):
        return [cookie["value"] for cookie in await remote.context.cookies(main.HOME)]

    async def open_fixture(self):
        if not self.tabs:
            await self.context.new_page()
        page = self.page
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<title>GO!</title>"))
        await page.goto(main.HOME)
        kept(self.profile.id).write_text(json.dumps(await cookies(self)))
        # The library sets its cookie without an end, like this.
        await self.context.add_cookies([dict(name="SSESSfixture", value=self.profile.source, url=main.HOME)])
        self.shelf.account.save(dict(name="Liv Test", expires=None))
        assert await page.title() == "GO!"
        assert not json.loads((await self.status(None)).text)["loaded"]

    async def exercise(shelf):
        page = shelf.remote.page
        # All pages are on the same origin. A library session must stay
        # private to its Firefox profile even after another page opens.
        assert await cookies(shelf.remote) == [shelf.profile.source]
        await page.evaluate("""async frequency => {
          window.ctx = new AudioContext();
          const source = ctx.createOscillator(), gain = ctx.createGain();
          gain.gain.value = 0.1;
          source.frequency.value = frequency;
          source.connect(gain).connect(ctx.destination);
          source.start();
          await ctx.resume();
        }""", TONES[shelf.profile.id])
        if shelf.profile.id != 1:
            return
        await asyncio.sleep(1)
        other = await shelf.background_page()
        assert shelf.remote.tabs == [page]
        await asyncio.sleep(1)
        await shelf.close_background(other)
        while not Path("/tmp/both-playing").exists():
            await asyncio.sleep(.05)
        await page.evaluate("ctx.suspend()")
        while not Path("/tmp/second-alone").exists():
            await asyncio.sleep(.05)
        await page.evaluate("ctx.resume()")

    with (patch.object(main.Remote, "open", open_fixture),
          patch.object(main.shelf.Shelf, "warm", exercise),
          patch.object(main, "authorized", lambda *_: True),
          patch.object(main.web, "TCPSite", lambda r, *args: site(r, "127.0.0.1", 8973))):
        await main.run()


async def test():
    # Use the same socket permissions as an opt-in install.
    folder = Path("/config/login")
    assert local_login.listener(folder) is None
    folder.mkdir(mode=0o700, parents=True)
    for path in (Path("/data/home"), Path("/tmp/biblo")):
        path.mkdir(mode=0o700, parents=True)
        os.chown(path, 10001, 10001)
    create = asyncio.create_subprocess_exec
    receivers, monitored = {}, []
    config = dict(users=["demo"], go_host="go.example.dk", ma_origin="",
                  profiles=[dict(id=n, name=str(n), source=f"source-{n}") for n in range(1, 11)],
                  speakers=[dict(label=k, player=k, cast=k, ma_id=k, cast_uuid=k) for k in "ab"])

    async def launch(*args, **kwargs):
        if args[-1] == "/app/guard.py":
            shared = json.loads(kwargs["env"]["BIBLO_CONFIG"])
            assert [s["player"] for s in shared["speakers"]] == ["a", "b"]
            assert sorted(p["id"] for p in shared["profiles"]) == list(range(1, 11))
            assert "users" not in shared and len(kwargs["pass_fds"]) == 1
            monitored.append(shared["profiles"][0]["id"])
            args = (*args[:-1], "-c", "import time; time.sleep(300)")
        else:
            assert args[-1] == "/app/main.py"
            args = (*args[:-1], __file__, "player")
        return await create(*args, **kwargs)

    async def hears(number, tone):
        header = sender.HEADERS[sender.PCM.size]
        stream = b"Biblo" if number == 1 else b"Biblo%d" % number
        packet = await asyncio.get_running_loop().sock_recv(receivers[number], 1200)
        assert packet[:24] == header[:8] + stream.ljust(16, bytes(1))
        pcm = sender.PCM.unpack(packet[28:])[::2]
        if max(map(abs, pcm)) <= 64:
            return not tone
        # 256 frames span ~5 zero crossings at 440 Hz, ~10 at 880 Hz, ~15 at 1320 Hz.
        crossings = sum((a < 0) != (b < 0) for a, b in zip(pcm, pcm[1:]))
        return abs(crossings - 512 * tone / 44100) < 1.4

    async def expect(**tones):
        """Each receiver gets its own profile's tone, or silence, and nothing from the others."""
        streak = 0
        while streak < 45:
            correct = await asyncio.gather(*(hears(int(name[1:]), tone) for name, tone in tones.items()))
            streak = streak + 1 if all(correct) else 0

    def listen():
        """Start with empty buffers. Older sound would pass for that of a restarted app."""
        for number in TONES:
            if number in receivers:
                receivers[number].close()
            receivers[number] = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receivers[number].bind(("127.0.0.1", 6979 + number))
            receivers[number].setblocking(False)

    async def stop(app):
        began = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        await app
        # The Supervisor kills the app after the 20 s in config.yaml.
        assert time.monotonic() - began < 15

    try:
        listen()
        with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            app = asyncio.create_task(runner.run(config))
            try:
                # Allow the persistent Firefox profiles to start on slower builders.
                async with asyncio.timeout(120):
                    await expect(p1=440, p2=880)
                    assert monitored == [1, 2] and not kept(3).exists()
                    reader, writer = await asyncio.open_unix_connection(str(folder / "biblo.sock"))
                    peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    assert struct.unpack("3i", peer)[1:] == (10001, 10001)
                    writer.write(b"status\n")
                    await writer.drain()
                    result = json.loads(await reader.readline())
                    assert result["build"] == local_login.build() and len(result["profiles"]) == 10
                    assert [(p["account"], p["state"]) for p in result["profiles"][:3]] == [
                        ("Liv Test", "idle"), ("Liv Test", "idle"), (None, "idle")]
                    writer.close()
                    await writer.wait_closed()
                    Path("/tmp/both-playing").touch()
                    await expect(p1=0, p2=880)
                    Path("/tmp/second-alone").touch()
                    await expect(p1=440, p2=880)
                    # Opening any other profile starts it next to them.
                    status = await asyncio.to_thread(lambda: urlopen("http://127.0.0.1:8973/3/status").read())
                    assert json.loads(status)["profile"] == 3 and monitored == [1, 2, 3]
                    await expect(p1=440, p2=880, p3=1320)
            finally:
                await stop(app)
            assert [json.loads(kept(n).read_text()) for n in TONES] == [[], [], []]
            listen()
            app = asyncio.create_task(runner.run(config))
            try:
                async with asyncio.timeout(120):
                    await expect(p1=440, p2=880)
            finally:
                await stop(app)
            assert [json.loads(kept(n).read_text()) for n in (1, 2)] == [["source-1"], ["source-2"]]
    finally:
        for receiver in receivers.values():
            receiver.close()
    print("Three isolated Firefox streams, local socket, VBAN play/pause/resume and logins kept across a restart passed.")


if __name__ == "__main__":
    asyncio.run(player() if sys.argv[1:] == ["player"] else test())
