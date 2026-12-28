"""Start the HA guard and the website under distinct, unprivileged UIDs."""
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import signal
import socket
import sys


async def run():
    token = os.environ.pop("SUPERVISOR_TOKEN", "")
    clean = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    uri, config = source()
    guard, book = socket.socketpair(type=socket.SOCK_SEQPACKET)
    clean["BIBLO_CONFIG"] = config
    browser = dict(clean, HOME="/data/home", PLAYWRIGHT_BROWSERS_PATH="/opt/browsers",
                   DISPLAY=":99", XDG_RUNTIME_DIR="/tmp/biblo", PULSE_SERVER="unix:/tmp/biblo/audio",
                   PULSE_SINK="biblo", VBAN_STATUS="/dev/shm/signal.json")
    stop = asyncio.Event()
    children = []
    stopping = asyncio.create_task(stop.wait())
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def spawn(user, env, pipe, file, stdin, extra=()):
        fds = (pipe.fileno(), *extra)
        process = await asyncio.create_subprocess_exec(
            "setpriv", "--reuid="+user, "--regid="+user, "--init-groups", "--no-new-privs",
            sys.executable, "-u", "-B", "/app/"+file, stdin=stdin,
            env=dict(env, GUARD_FD=str(pipe.fileno())), pass_fds=fds)
        pipe.close()
        exited = asyncio.create_task(process.wait())
        children.append((process, exited))
        return exited

    try:
        # The player reads only the observer's private pipe. Supervisor stdin
        # and a second HA integration are not part of the playback path.
        read, write = os.pipe()
        with os.fdopen(read, "rb") as reports:
            with os.fdopen(write, "wb") as writer:
                try:
                    observer_exit = await spawn(
                        "observer", dict(clean, SUPERVISOR_TOKEN=token,
                                         BIBLO_SOURCE=uri, SPEAKER_FD=str(writer.fileno())),
                        guard, "guard.py", asyncio.subprocess.DEVNULL, (writer.fileno(),))
                except OSError:
                    raise SystemExit("Biblo GO! could not start the speaker monitor. Restart the app.") from None
            player_exit = await spawn("biblo", browser, book, "main.py", reports)
        await asyncio.wait((stopping, player_exit, observer_exit), return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            if observer_exit.done():
                raise SystemExit("Biblo GO! speaker monitor stopped. Check HA API access and restart the app.")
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
        raise SystemExit("Check Biblo GO! settings or enable 'setup' and restart the app.") from None
    # Neither the user allowlist nor service credentials belong in the shared environment.
    return opts["source"], json.dumps({k: opts[k] for k in ("go_host", "ma_origin", "speakers")})


def setup_mode(options):
    return options.get("setup") is True or not any(
        options.get(field) for field in ("users", "speakers", "go_host", "source", "ma_origin")
    )


def main():
    import json
    if setup_mode(json.loads(Path("/data/options.json").read_text())):
        # Only the signed-in HA frontend configures the app. No observer,
        # Firefox, audio helpers or Supervisor token in first-run mode.
        os.execvpe("setpriv", [
            "setpriv", "--reuid=biblo", "--regid=biblo", "--init-groups", "--no-new-privs",
            sys.executable, "-u", "-B", "/app/onboarding.py",
        ], {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"})
    asyncio.run(run())


if __name__ == "__main__":
    main()
