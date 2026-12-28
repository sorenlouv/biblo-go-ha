"""Offline Docker smoke test. Use the real launcher, browser, PulseAudio and VBAN sender.

Substitute the external observer, HA bind address, GO! pages and library account.
The only receiver is the loopback socket inside the unnetworked test container.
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
        assert (await self.frame(None)).content_type == "image/jpeg"

    async def exercise(shelf):
        page = shelf.remote.page
        await page.evaluate("""async () => {
          window.ctx = new AudioContext();
          const source = ctx.createOscillator(), gain = ctx.createGain();
          gain.gain.value = 0.1;
          source.connect(gain).connect(ctx.destination);
          source.start();
          await ctx.resume();
        }""")
        await asyncio.sleep(1)
        other = await shelf.background_page()
        assert shelf.remote.tabs == [page]
        await asyncio.sleep(1)
        await shelf.close_background(other)
        await page.evaluate("ctx.suspend()")
        await asyncio.sleep(1)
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
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 6980))
        receiver.setblocking(False)
        create = asyncio.create_subprocess_exec

        async def launch(*args, **kwargs):
            if args[-1] == "/app/guard.py":
                args = (*args[:-1], "-c", "import time; time.sleep(60)")
            else:
                assert args[-1] == "/app/main.py"
                args = (*args[:-1], __file__, "player")
            return await create(*args, **kwargs)

        config = dict(users=["demo"], source="", go_host="go.example.dk", ma_origin="", speakers=[])
        with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            app = asyncio.create_task(runner.run(config))
            samples = []
            async with asyncio.timeout(35):
                while not app.done():
                    try:
                        packet = await asyncio.wait_for(asyncio.get_running_loop().sock_recv(receiver, 1200), .5)
                    except TimeoutError:
                        continue
                    assert packet[:24] == sender.HEADERS[sender.PCM.size]
                    audible = max(map(abs, sender.PCM.unpack(packet[28:]))) > 64
                    if not samples and audible:
                        reader, writer = await asyncio.open_unix_connection(str(folder / "biblo.sock"))
                        peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                        assert struct.unpack("3i", peer)[1:] == (10001, 10001)
                        writer.write(b"status\n")
                        await writer.drain()
                        result = json.loads(await reader.readline())
                        assert result["state"] == "idle" and result["build"] == local_login.build()
                        writer.close()
                        await writer.wait_closed()
                    if samples or audible:
                        samples.append(audible)
                    if len(samples) > 160 and samples.count(False) > 40 and all(samples[-40:]):
                        os.kill(os.getpid(), signal.SIGTERM)
                        break
                await app
            assert sum(samples) > 80 and samples.count(False) > 40 and any(samples[samples.index(False)+40:])
            print("Headless Firefox, local socket and VBAN play/pause/resume passed.")


if __name__ == "__main__":
    asyncio.run(player() if sys.argv[1:] == ["player"] else test())
