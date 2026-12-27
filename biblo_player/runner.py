"""Start the HA guard and the website under distinct, unprivileged UIDs."""
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import signal
import socket
import sys


async def run():
    guard, book = socket.socketpair(type=socket.SOCK_SEQPACKET)
    token = os.environ.pop("SUPERVISOR_TOKEN", "")
    clean = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    uri, config = source()
    clean["BIBLO_CONFIG"] = config
    browser = dict(clean, HOME="/data/home", PLAYWRIGHT_BROWSERS_PATH="/opt/browsers",
                   DISPLAY=":99", XDG_RUNTIME_DIR="/tmp/biblo", PULSE_SERVER="unix:/tmp/biblo/audio",
                   PULSE_SINK="biblo", VBAN_STATUS="/dev/shm/signal.json")
    stop = asyncio.Event()
    children = []
    stopping = asyncio.create_task(stop.wait())
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def spawn(user, env, pipe, file, stdin):
        fds = (pipe.fileno(),)
        process = await asyncio.create_subprocess_exec(
            "setpriv", "--reuid="+user, "--regid="+user, "--init-groups", "--no-new-privs",
            sys.executable, "-u", "-B", "/app/"+file, stdin=stdin,
            env=dict(env, GUARD_FD=str(pipe.fileno())), pass_fds=fds)
        pipe.close()
        exited = asyncio.create_task(process.wait())
        children.append((process, exited))
        return exited

    try:
        # Keep the protected options file and account profile out of the guard.
        try:
            await spawn("observer", dict(clean, SUPERVISOR_TOKEN=token, BIBLO_SOURCE=uri),
                        guard, "guard.py", asyncio.subprocess.DEVNULL)
        except OSError:
            guard.close()
            print("GO! recovery monitor unavailable.")
        # main.py handles observer EOF by disabling only automatic recovery.
        player_exit = await spawn("biblo", browser, book, "main.py", None)
        await asyncio.wait((stopping, player_exit), return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            raise SystemExit(1)
    finally:
        guard.close()
        book.close()
        stopping.cancel()
        for p, exited in reversed(children):
            if not exited.done() and p.returncode is None:
                with suppress(ProcessLookupError):
                    p.terminate()
        await asyncio.gather(stopping, *(exited for _, exited in children), return_exceptions=True)


def source():
    import json
    from settings import validate

    try:
        opts = json.loads(Path("/data/options.json").read_text())
        validate(opts)
    except (ValueError, KeyError, TypeError, OSError):
        raise SystemExit("Check Biblo GO! app settings. See Documentation.") from None
    # Neither the user allowlist nor service credentials belong in the shared environment.
    return opts["source"], json.dumps({k: opts[k] for k in ("go_host", "ma_origin", "speakers")})


if __name__ == "__main__":
    asyncio.run(run())
