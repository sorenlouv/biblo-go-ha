"""Start the HA guards and the website under distinct, unprivileged UIDs."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import socket
import sys

import local_login

ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}


async def spawn(user, file, env, *fds):
    return await asyncio.create_subprocess_exec(
        "setpriv", "--reuid="+user, "--regid="+user, "--init-groups", "--no-new-privs",
        sys.executable, "-u", "-B", "/app/"+file, stdin=asyncio.subprocess.DEVNULL, env=env, pass_fds=fds)


async def end(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
    await process.wait()


async def run(opts):
    token = os.environ.pop("SUPERVISOR_TOKEN", "")
    accounts = {profile["id"]: profile for profile in opts["profiles"]}
    control, player_control = socket.socketpair()
    control.setblocking(False)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    observers, children, jobs = {}, [], []
    login = local_login.listener()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def observe(number):
        """Start one profile's speaker monitor again. Return the player's end of its private pipe."""
        profile = accounts[number]
        if number in observers:
            await end(observers.pop(number))
        guard, book = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with guard:
            config = dict(ma_origin=opts["ma_origin"], speakers=opts["speakers"],
                          profiles=[profile, *(p for p in accounts.values() if p is not profile)])
            env = dict(ENV, BIBLO_CONFIG=json.dumps(config), SUPERVISOR_TOKEN=token, GUARD_FD=str(guard.fileno()))
            try:
                observers[number] = await spawn("observer", "guard.py", env, guard.fileno())
            except BaseException:
                book.close()
                raise
        return book

    async def serve():
        # The player can only ask for the monitor of a configured profile,
        # one byte at a time. It never gets HA access itself.
        while request := await loop.sock_recv(control, 1):
            try:
                with await observe(request[0]) as book:
                    socket.send_fds(control, [request], [book.fileno()])
            except (KeyError, OSError):
                print("Biblo GO! could not start the speaker monitor. Restart the app.")
                await loop.sock_sendall(control, request)

    try:
        shared = {k: opts[k] for k in ("ma_origin", "speakers", "profiles", "go_host", "users")}
        fds = [player_control.fileno()]
        env = dict(ENV, BIBLO_CONFIG=json.dumps(shared), CONTROL_FD=str(fds[0]),
                   HOME="/data/home", PLAYWRIGHT_BROWSERS_PATH="/opt/browsers", PULSE_SINK="biblo")
        if login is not None:
            fds.append(login.fileno())
            env["LOGIN_FD"] = str(fds[1])
        player = await spawn("biblo", "main.py", env, *fds)
        children.append(player)
        player_control.close()
        if login is not None:
            login.close()
        jobs = [asyncio.create_task(job) for job in (stop.wait(), player.wait(), serve())]
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            raise SystemExit(1)
    finally:
        if login is not None:
            login.close()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        # The player can be waiting here for a speaker monitor.
        control.close()
        player_control.close()
        await asyncio.gather(*(end(p) for p in (*children, *observers.values())), return_exceptions=True)


def setup_mode(options):
    return options.get("setup") is not False or not all(
        options.get(field) for field in ("users", "speakers", "go_host", "profiles", "ma_origin")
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
