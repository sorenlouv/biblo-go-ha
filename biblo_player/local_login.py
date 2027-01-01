"""Optional local sign-in for a trusted development host. No network listener."""
import asyncio
import hashlib
import json
from pathlib import Path
import socket
import stat
import struct

from account import Credentials
from settings import GO_HOST


def listener(folder=Path("/config/login")):
    # An administrator opts in by creating a private directory in this
    # app's own config mount. Only PID 1 can bind here, before setpriv.
    try:
        info = folder.lstat()
        if info.st_uid or info.st_mode != stat.S_IFDIR | 0o700:
            return None
        path = folder / "biblo.sock"
        if path.is_socket() and not path.is_symlink():
            path.unlink()
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            path.chmod(0o600)
            return server
        except OSError:
            server.close()
            raise
    except FileNotFoundError:
        return None
    except OSError:
        print("Local library sign-in unavailable.")
        return None


def build():
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.iterdir()):
        if path.suffix in (".py", ".html", ".js", ".css", ".sh"):
            digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


async def serve(players, reader, writer):
    login = ticket = None

    async def send(**result):
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()

    try:
        async with asyncio.timeout(145):
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] != 0:
                return
            action, _, number = (await reader.readline()).decode().removesuffix("\n").partition(" ")
            app = dict(build=build(), host=GO_HOST)
            if action == "status":
                await send(**app, profiles=[dict(id=p.profile.id, name=p.profile.name, **p.login(),
                                                 renews=bool(Credentials(p.profile.home).load()),
                                                 state="idle" if await p.idle() else "busy") for p in players])
                return
            player, = (p for p in players if str(p.profile.id) == number)
            # Another profile can have taken this number since the helper asked.
            # It checks the name before it sends a login.
            app = {**app, "name": player.profile.name}
            if action == "check":
                login = (await player.open()).signin
                state = await login.account(fresh=True) if await player.idle() else "busy"
                await send(**app, state=state, **player.login())
            elif action == "restore":
                login = (await player.open()).signin
                result = await login.prepare("local")
                ticket = result.get("ticket")
                await send(**app, **result, **player.login())
                if ticket:
                    line = await asyncio.wait_for(reader.readline(), 15)
                    if line.endswith(b"\n") and isinstance(fields := json.loads(line), dict):
                        del line
                        state = await login.submit("local", ticket, fields)
                        await send(state=state, **player.login())
    except Exception:
        # Never log a malformed message, account value or browser exception.
        return
    finally:
        writer.close()
        if ticket:
            await login.cancel("local", ticket)
