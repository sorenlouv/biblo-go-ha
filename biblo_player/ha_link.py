"""Private Supervisor connection for the Biblo speaker monitor and recovery guard.

Only media players and configured sleep timers are observed. There is one possible
service call, on the configured Music Assistant aliases, with a fixed source.
"""

import asyncio
from datetime import datetime
import secrets
import time

import aiohttp

from settings import FAST, PEER_SOURCE, PLAYERS, SOURCE, TIMERS

ENDPOINT = "ws://supervisor/core/websocket"
SNAPSHOT_TIMEOUT = 3
PLAY_TIMEOUT = 8
REPORT_INTERVAL = 20
REPORT_TIMEOUT = 10


class AccessDenied(Exception):
    pass


def _epoch(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def _observed(entity):
    return entity in TIMERS.values() or entity.startswith("media_player.")


def _targets(data):
    """Empty means a potentially broad target. Never guess which areas contain a Nest."""
    if any(key in data for key in ("device_id", "area_id", "floor_id", "label_id")):
        return set()
    ids = data.get("entity_id")
    if isinstance(ids, str):
        ids = ids.split(",")
    if not isinstance(ids, list) or not ids:
        return set()
    members = data.get("group_members", [])
    if isinstance(members, str):
        members = members.split(",")
    if not isinstance(members, list):
        return set()
    result = set()
    for entity in ids + members:
        if not isinstance(entity, str) or not entity.strip().startswith("media_player."):
            return set()
        result.add(entity.strip())
    return result


class Link:
    def __init__(self, socket, sink, reports):
        self.reports = reports
        self.socket, self.sink = socket, sink
        self.user = self.expected = None
        self.number = 0
        self.pending = {}
        self.subscriptions = {}
        self.states = {}
        self.changed = {}
        self.online = False

    async def _request(self, kind, timeout, **fields):
        self.number += 1
        number = self.number
        future = asyncio.get_running_loop().create_future()
        self.pending[number] = kind, future
        try:
            async with asyncio.timeout(timeout):
                await self.socket.send_json({"id": number, "type": kind, **fields})
                return await future
        finally:
            self.pending.pop(number, None)

    async def start(self):
        user = await self._request("auth/current_user", 10)
        self.user = user["result"]["id"] if user["success"] else None
        if not self.user:
            raise AccessDenied
        for event in ("state_changed", "call_service", "timer.finished"):
            self.subscriptions[self.number + 1] = event
            if not (await self._request("subscribe_events", 10, event_type=event))["success"]:
                raise AccessDenied
        if not (await self._request("get_states", 15))["success"]:
            raise ConnectionError

    async def identity(self, player, native, expected):
        """Refuse to address an entity id reassigned to another physical player."""
        for entity, platform, unique in ((player, "music_assistant", expected[0]),
                                         (native, "cast", expected[1])):
            row = await self._request("config/entity_registry/get", SNAPSHOT_TIMEOUT, entity_id=entity)
            data = row.get("result") or {}
            if (not row["success"] or data.get("platform") != platform or
                    data.get("unique_id") != unique or data.get("entity_id") != entity):
                return False
        return True

    async def refresh(self, timeout=SNAPSHOT_TIMEOUT):
        """A round trip also drains earlier service events in this connection's order."""
        if not self.online:
            return False
        try:
            response = await self._request("get_states", timeout)
            return self.online and response["success"]
        except (aiohttp.ClientError, OSError):
            return False

    async def play(self, player):
        """Return None on uncertain delivery. Never automatically repeat a service call."""
        if not self.online or player not in PLAYERS or self.expected is not None:
            return False
        # Core publishes service_data before invocation. A one-use tag in the
        # supported extra dict distinguishes a concurrent play of the same URI,
        # even by a client with the same HA user. MA ignores unrecognised extras.
        tag = secrets.token_hex(12)
        self.expected = player, tag
        try:
            reply = await self._request(
                "call_service", PLAY_TIMEOUT, domain="media_player", service="play_media",
                service_data={"entity_id": player, "media_content_type": "music",
                              "media_content_id": SOURCE, "extra": {"biblo_recovery": tag}},
            )
            return reply["success"] if self.online else None
        except (aiohttp.ClientError, OSError):
            return None
        finally:
            self.expected = None

    def _service(self, event):
        call = event["data"]
        if call["domain"] not in ("media_player", "music_assistant"):
            return
        data = call.get("service_data") or {}
        targets = _targets(data)
        # A start on the other input is independent only on a different output.
        # A takeover must cancel recovery before the speaker changes state.
        if (PEER_SOURCE and call["domain"] == "media_player" and call["service"] == "play_media"
                and len(targets) == 1 and targets.issubset(PLAYERS)
                and data.get("media_content_id") == PEER_SOURCE and not data.get("announce")
                and not data.get("enqueue") and data.get("media_content_type") == "music"
                and not self.sink.monitoring(next(iter(targets)))):
            return
        own = False
        if self.expected:
            player, tag = self.expected
            own = (tag is not None and call["domain"] == "media_player" and call["service"] == "play_media"
                   and targets == {player} and data.get("media_content_id") == SOURCE
                   and data.get("media_content_type") == "music"
                   and data.get("extra") == {"biblo_recovery": tag}
                   and event["context"].get("user_id") == self.user)
            if own:
                self.expected = player, None  # remain busy until the result
        extra = data.get("extra")
        if (call["domain"] == "media_player" and call["service"] == "play_media"
                and targets == {FAST} and data.get("media_content_id") == SOURCE
                and data.get("media_content_type") == "music"
                and not data.get("announce") and not data.get("enqueue")
                and isinstance(extra, dict) and list(extra) == ["biblo_start"]):
            self.sink.command(call["service"], targets, own, _epoch(event["time_fired"]),
                              tag=extra["biblo_start"])
        else:
            self.sink.command(call["service"], targets, own, _epoch(event["time_fired"]))

    def _change(self, entity, state, stamp, event=None):
        old = self.states.get(entity)
        # Do not let a delayed event or an old snapshot resurrect a removed
        # player. last_reported alone can change without a state change.
        revision = stamp if state is None else _epoch(state["last_updated"])
        if revision < self.changed.get(entity, 0):
            return
        self.changed[entity] = revision
        if state is None and old is None:
            return
        if old and state and old["last_updated"] == state["last_updated"]:
            return
        if state is None:
            self.states.pop(entity, None)
        else:
            self.states[entity] = state
        if event is not None:
            self.reports.changed(entity, old, event.get("old_state"), state, stamp)
        self.sink.update(entity, state, stamp)

    def _snapshot(self, rows):
        states = {row["entity_id"]: row for row in rows
                  if _observed(row["entity_id"])}
        if not self.online:
            self.states = states
            self.changed = {k: _epoch(s["last_updated"]) for k, s in states.items()}
            self.online = True
            self.sink.online(self, states.copy())
            return
        for entity in self.states.keys() - states.keys():
            self._change(entity, None, time.time())
        for entity, state in states.items():
            self._change(entity, state, _epoch(state["last_updated"]))

    async def read(self):
        # Apply snapshots *in the reader*, before completing the waiting
        # request. Newer events in the same socket buffer cannot be overwritten
        # by a late wakeup. HA serializes get_states on the same event loop.
        try:
            while True:
                message = await self.socket.receive_json()
                number = message["id"]
                if message["type"] == "event":
                    if not self.online:
                        continue
                    event = message["event"]
                    if event["event_type"] != self.subscriptions[number]:
                        raise ConnectionError
                    if event["event_type"] == "call_service":
                        self._service(event)
                    elif event["event_type"] == "timer.finished":
                        if (timer := event["data"].get("entity_id")) in TIMERS.values():
                            self.sink.timer_finished(timer)
                    else:
                        data = event["data"]
                        if _observed(data["entity_id"]):
                            self._change(data["entity_id"], data["new_state"],
                                         _epoch(event["time_fired"]), data)
                elif message["type"] == "result" and number in self.pending:
                    kind, future = self.pending[number]
                    if future.done():
                        continue
                    if (message.get("error") or {}).get("code") == "unauthorized":
                        raise AccessDenied
                    if kind == "get_states" and message["success"]:
                        initial = not self.online
                        self._snapshot(message["result"])
                        self.reports.snapshot(self.states, initial=initial)
                    future.set_result(message)
        finally:
            if self.online:
                self.online = False
                self.sink.offline()
            for _, future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError())


async def _connect(client, token, sink, reports):
    async with client.ws_connect(ENDPOINT, heartbeat=20, max_msg_size=32*1024*1024) as socket:
        async with asyncio.timeout(10):
            if (await socket.receive_json())["type"] != "auth_required":
                raise AccessDenied
            await socket.send_json({"type": "auth", "access_token": token})
            if (await socket.receive_json())["type"] != "auth_ok":
                raise AccessDenied

        link = Link(socket, sink, reports)
        reader = asyncio.create_task(link.read())
        try:
            await link.start()
            while not reader.done():
                done, _ = await asyncio.wait({reader}, timeout=REPORT_INTERVAL)
                if not done and reports.active:
                    # Two attempts still fit the player's 50 s deadline. A late
                    # heartbeat must not disarm recovery or lose speaker events.
                    if not await link.refresh(REPORT_TIMEOUT) and not await link.refresh(REPORT_TIMEOUT):
                        raise ConnectionError
            await reader
        except ConnectionError:
            if reader.done():
                await reader  # Preserve an explicit denial during startup.
            raise
        finally:
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


async def _reject_redirect(*_):
    raise AccessDenied


async def watch(token, sink, reports):
    """Only reconnect observation. Never replay a pending command after a disconnect."""
    if not token:
        print("Biblo recovery: no HA access.")
        return
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(_reject_redirect)
    delay = 1
    while True:
        started = time.monotonic()
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15), trace_configs=[trace]
            ) as client:
                await _connect(client, token, sink, reports)
        except AccessDenied:
            print("Biblo recovery: HA access denied.")
            return
        except aiohttp.WSServerHandshakeError as err:
            if err.status in (401, 403):
                print("Biblo recovery: HA access denied.")
                return
        except Exception:
            # Protocol exceptions may contain credentials, media URLs or event payloads.
            pass
        if time.monotonic() - started > 60:
            delay = 1
        if reports.active:
            delay = min(delay, 5)
        print(f"Biblo recovery: HA disconnected. Retrying in {delay}s.")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)
