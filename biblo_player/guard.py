"""Receive Cast and HA events independently of the phone and library browser."""
import asyncio
import logging
import os

import cast_watch
from channel import Channel
import ha_link
from recovery import Guard
from speaker_sync import Reports


async def run():
    channel = Channel(int(os.environ.pop("GUARD_FD")))
    source = os.environ.pop("BIBLO_SOURCE")
    guard = Guard(source, channel.send, pace=channel.send)
    reports = Reports(int(os.environ.pop("SPEAKER_FD")), source)

    async def renew():
        while True:
            await asyncio.sleep(.5)
            guard.renew_pause()

    async def observe():
        while True:
            try:
                await cast_watch.watch(guard.report, guard.devices)
            except Exception:
                if guard.stage:
                    guard.stage.abort("Cast observer lost")
                guard.cancel("Cast observer lost")
                guard.end_feed()
                guard.starts.clear()
                guard.cast.clear()
                print("GO! Cast observation unavailable.")
                await asyncio.sleep(10)

    tasks = [asyncio.create_task(coro) for coro in (
        channel.read(guard.message), observe(), renew(),
        ha_link.watch(os.environ.pop("SUPERVISOR_TOKEN"), source, guard, reports),
    )]
    try:
        # ha_link retries transient failures internally. A permanent denial or
        # a broken private pipe leaves no safe work for the Cast observer.
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        os.close(reports.fd)
        guard.offline()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run())
    except Exception:
        print("GO! recovery monitor failed.")
        raise SystemExit(1) from None
