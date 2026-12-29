"""Offline Docker smoke test. Use the real launcher, browser, PulseAudio and VBAN sender.

Substitute the external observer, HA bind address, GO! pages and library account.
Both receivers are loopback sockets inside the unnetworked test container.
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
from unittest.mock import patch

sys.path.insert(0, "/app")
import local_login
import runner
import sender


async def player():
    import main

    assert os.getuid() == 10001 and "DISPLAY" not in os.environ and not shutil.which("Xvfb")
    assert "SUPERVISOR_TOKEN" not in os.environ
    site = main.web.TCPSite

    async def open_fixture(self):
        if not self.tabs:
            await self.context.new_page()
        page = self.page
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<title>GO!</title>"))
        await page.goto(main.HOME)
        await page.evaluate("source => localStorage.setItem('reader', source)", self.profile.source)
        assert await page.title() == "GO!"
        assert not json.loads((await self.status(None)).text)["loaded"]

    async def exercise(shelf):
        page = shelf.remote.page
        # Both pages are on the same origin. A library session must stay
        # private to its Firefox profile even after the other page opens.
        assert await page.evaluate("localStorage.getItem('reader')") == shelf.profile.source
        await page.evaluate("""async frequency => {
          window.ctx = new AudioContext();
          const source = ctx.createOscillator(), gain = ctx.createGain();
          gain.gain.value = 0.1;
          source.frequency.value = frequency;
          source.connect(gain).connect(ctx.destination);
          source.start();
          await ctx.resume();
        }""", 880 if shelf.profile.second else 440)
        if shelf.profile.second:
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
          patch.object(main.web, "TCPSite", lambda r, *args: site(r, "127.0.0.1", 0))):
        await main.run()


async def test():
    # Use the same socket permissions as an opt-in install.
    folder = Path("/config/login")
    assert local_login.listener(folder) is None
    folder.mkdir(mode=0o700, parents=True)
    for path in (Path("/data/home"), Path("/tmp/biblo")):
        path.mkdir(mode=0o700, parents=True)
        os.chown(path, 10001, 10001)
    with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as second):
        for port, sock in enumerate((receiver, second), 6980):
            sock.bind(("127.0.0.1", port))
            sock.setblocking(False)
        create = asyncio.create_subprocess_exec

        async def launch(*args, **kwargs):
            if args[-1] == "/app/guard.py":
                config = json.loads(kwargs["env"]["BIBLO_CONFIG"])
                assert [s["player"] for s in config["speakers"]] == ["a", "b"]
                assert config["source"] == ("second" if config["second"] else "first")
                assert config["source"] != config["peer_source"]
                assert "users" not in config and len(kwargs["pass_fds"]) == 1
                args = (*args[:-1], "-c", "import time; time.sleep(120)")
            else:
                assert args[-1] == "/app/main.py"
                args = (*args[:-1], __file__, "player")
            return await create(*args, **kwargs)

        config = dict(users=["demo"], source="first", go_host="go.example.dk", ma_origin="",
                      first_name="A", second_name="B", second_source="second",
                      speakers=[dict(label=k, player=k, cast=k, ma_id=k, cast_uuid=k) for k in "ab"])
        header = sender.HEADERS[sender.PCM.size]

        async def sample(sock, expected):
            packet = await asyncio.get_running_loop().sock_recv(sock, 1200)
            assert packet[:24] == expected
            pcm = sender.PCM.unpack(packet[28:])[::2]
            if max(map(abs, pcm)) <= 64:
                return 0
            # 256 frames span ~5 zero crossings at 440 Hz, ~10 at 880 Hz.
            return sum((a < 0) != (b < 0) for a, b in zip(pcm, pcm[1:]))

        async def expect_tones(first):
            streak = 0
            while streak < 45:
                a, b = await asyncio.gather(sample(receiver, header),
                                            sample(second, header[:8] + b"Biblo2".ljust(16, bytes(1))))
                correct = (4 <= a <= 6 if first else a == 0) and 9 <= b <= 11
                streak = streak + 1 if correct else 0

        with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            app = asyncio.create_task(runner.run(config))
            try:
                # Allow both persistent Firefox profiles to start on slower builders.
                async with asyncio.timeout(90):
                    await expect_tones(True)
                    reader, writer = await asyncio.open_unix_connection(str(folder / "biblo.sock"))
                    peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    assert struct.unpack("3i", peer)[1:] == (10001, 10001)
                    writer.write(b"status\n")
                    await writer.drain()
                    result = json.loads(await reader.readline())
                    assert result["state"] == "idle" and result["build"] == local_login.build()
                    writer.close()
                    await writer.wait_closed()
                    Path("/tmp/both-playing").touch()
                    await expect_tones(False)
                    Path("/tmp/second-alone").touch()
                    await expect_tones(True)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)
                await app
            print("Two isolated Firefox streams, local socket and independent VBAN play/pause/resume passed.")


if __name__ == "__main__":
    asyncio.run(player() if sys.argv[1:] == ["player"] else test())
