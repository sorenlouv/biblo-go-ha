"""Start the HA guard and the website under distinct, unprivileged UIDs."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import socket
import sys

ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}


async def run(opts):
    token = os.environ.pop("SUPERVISOR_TOKEN", "")
    guard, book = socket.socketpair(type=socket.SOCK_SEQPACKET)
    shared = {k: opts[k] for k in ("ma_origin", "source", "speakers")}
    observer = dict(ENV, BIBLO_CONFIG=json.dumps(shared), SUPERVISOR_TOKEN=token)
    browser = dict(ENV, BIBLO_CONFIG=json.dumps(dict(shared, go_host=opts["go_host"], users=opts["users"])),
                   HOME="/data/home", PLAYWRIGHT_BROWSERS_PATH="/opt/browsers",
                   DISPLAY=":99", XDG_RUNTIME_DIR="/tmp/biblo", PULSE_SERVER="unix:/tmp/biblo/audio",
                   PULSE_SINK="biblo")
    stop = asyncio.Event()
    children = []
    stopping = asyncio.create_task(stop.wait())
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def spawn(user, env, pipe, file):
        process = await asyncio.create_subprocess_exec(
            "setpriv", "--reuid="+user, "--regid="+user, "--init-groups", "--no-new-privs",
            sys.executable, "-u", "-B", "/app/"+file, stdin=asyncio.subprocess.DEVNULL,
            env=dict(env, GUARD_FD=str(pipe.fileno())), pass_fds=(pipe.fileno(),))
        pipe.close()
        exited = asyncio.create_task(process.wait())
        children.append((process, exited))
        return exited

    try:
        try:
            observer_exit = await spawn("observer", observer, guard, "guard.py")
        except OSError:
            raise SystemExit("Biblo GO! could not start the speaker monitor. Restart the app.") from None
        player_exit = await spawn("biblo", browser, book, "main.py")
        await asyncio.wait((stopping, player_exit, observer_exit), return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            if observer_exit.done():
                raise SystemExit("Biblo GO! speaker monitor stopped. Check the app log and restart the app.")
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


def setup_mode(options):
    return options.get("setup") is not False or not all(
        options.get(field) for field in ("users", "speakers", "go_host", "source", "ma_origin")
    )


def main():
    from settings import validate

    options = json.loads(Path("/data/options.json").read_text())
    if setup_mode(options):
        # Only the signed-in HA frontend configures the app. No observer,
        # Firefox, audio helpers or Supervisor token in first-run mode.
        os.execvpe("setpriv", [
            "setpriv", "--reuid=biblo", "--regid=biblo", "--init-groups", "--no-new-privs",
            sys.executable, "-u", "-B", "/app/onboarding.py",
        ], dict(ENV, BIBLO_CONFIG=json.dumps({"users": options.get("users") or []})))
    try:
        validate(options)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("Check Biblo GO! settings or enable 'setup' and restart the app.") from None
    asyncio.run(run(options))


if __name__ == "__main__":
    main()
