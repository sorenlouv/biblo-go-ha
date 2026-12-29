"""Optional local sign-in for a trusted development host. No network listener."""
import asyncio
import hashlib
import json
from pathlib import Path
import socket
import stat
import struct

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


async def serve(login, reader, writer, *, others=()):
    ticket = None

    async def send(result):
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()

    try:
        async with asyncio.timeout(145):
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] != 0:
                return
            action = await reader.readline()
            for other in others:
                if other.active or not await other.idle():
                    await send(dict(state="busy", build=build(), host=GO_HOST))
                    return
            if action in (b"status\n", b"check\n"):
                state = "idle" if await login.idle() and not login.active else "busy"
                if action == b"check\n" and state == "idle":
                    state = await login.account(fresh=True)
                await send(dict(state=state, build=build(), host=GO_HOST))
                return
            if action not in (b"restore\n", b"confirm\n"):
                return
            owner = "confirmed" if action == b"confirm\n" else "local"
            result = await login.prepare(owner)
            ticket = result.get("ticket")
            await send(dict(result, build=build(), host=GO_HOST))
            if ticket:
                line = await asyncio.wait_for(reader.readline(), 15)
                if line.endswith(b"\n") and isinstance(fields := json.loads(line), dict):
                    del line
                    await send(dict(state=await login.submit(owner, ticket, fields)))
    except Exception:
        # Never log a malformed message, account value or browser exception.
        return
    finally:
        writer.close()
        if ticket:
            await login.cancel(owner, ticket)
