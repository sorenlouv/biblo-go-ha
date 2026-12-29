"""Observe the configured Cast speakers. Pin startup and title messages to one media session.

MA maps every idle reason to the same player state. PyChromecast's normal
MediaStatus listener also merges deltas, even notifying with the *last*
status for an empty list. Observe the actual MEDIA_STATUS packets instead.
Keep the authenticated stream URL in memory only, never in diagnostics.
"""
import asyncio
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import re
import secrets
import time
import threading
from functools import wraps
from uuid import UUID, uuid4

from pychromecast import Chromecast
from pychromecast.const import CAST_TYPE_AUDIO
from pychromecast.controllers import BaseController
from pychromecast.models import CastInfo, HostServiceInfo
from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from playback_health import HISTORY_SECONDS
from settings import FAST, LABELS, ORIGIN, SOURCE_NAME, TARGETS

SERVICE = "_googlecast._tcp.local."
MA_APP = "C35B0678"
SUFFIX = " - Biblo GO!"
UNRESOLVED = object()  # A lookup timeout is not a change of identity.


def biblo_title(title, album):
    # MA supplies the bare source on LOAD. The shelf keeps that exact
    # identity in albumName when publishing a book on the same live stream.
    return title == SOURCE_NAME or (
        album == SOURCE_NAME and isinstance(title, str) and title.endswith(SUFFIX)
        and bool(title[:-len(SUFFIX)].strip()) and title.isprintable())


@dataclass
class TitleProbe:
    request: dict = field(default_factory=dict)
    reply: threading.Event = field(default_factory=threading.Event)
    confirmed: float = 0
    metadata: dict = field(default_factory=dict, repr=False)
    position: float | None = None


class ReceiverClock:
    """Estimate queued seconds on a continuous MA source, never permission to play."""

    def __init__(self):
        self.session = self.origin = self.delay = self.previous = None
        self.buffering = None

    def section(self, session, current, sample):
        # A book can start well before the current LOAD. Compare the
        # receiver with the sampled *wire time*, never the book position.
        if (not sample or self.session != session or self.delay is None or self.origin is None
                or type(current) not in (int, float) or self.previous != current):
            return {}
        position, duration, wire, _ = sample
        at = wire - self.origin
        if at < 0 or not -2 <= at - current <= HISTORY_SECONDS:
            return {}
        return dict(sectionStartTimeInMedia=round(at - position, 2), sectionDuration=duration)

    def measure(self, session, row, tick):
        # Cast currentTime is a position in the live stream, not in the
        # audiobook. Only use a zero observed near the load. A connection
        # first seen halfway through a stream has an unknown time origin.
        pos = row.get("currentTime")
        rate = row.get("playbackRate", 1)
        valid = type(pos) in (float, int) and 0 <= pos < float("inf")
        if self.session != session:
            self.session = session
            self.origin = tick - pos if valid and pos <= 2 else None
            self.buffering = tick if row["playerState"] == "BUFFERING" and "currentTime" not in row else None
            self.delay = self.previous = None
        elif valid and self.buffering is not None:
            if pos <= 2:
                self.origin = self.buffering
            self.buffering = None
        if row["playerState"] != "PLAYING" or type(rate) not in (int, float) or rate != 1:
            self.delay = None
        elif valid and self.origin is not None:
            elapsed = tick - self.origin
            if pos > elapsed + 1 or self.previous is not None and pos < self.previous - 1:
                self.origin = self.delay = None
            else:
                # This is raw wall time minus media time. Playout separately
                # accounts for the sender's reserve and withheld silence.
                self.delay = max(0, elapsed - pos)
        elif "currentTime" in row:
            self.delay = None
        if valid:
            self.previous = pos
        return self.delay


def valid_url(player, url):
    """Match MA 2.11.2's /source/{session}/{owner}/{consumer}.{format}."""
    if player not in TARGETS or not isinstance(url, str):
        return False
    owner, consumer = TARGETS[player]
    return re.fullmatch(
        rf"{re.escape(ORIGIN)}/source/[a-f0-9]{{32}}/{owner}/{consumer}"
        r"\.(?:wav|mp3|aac|flac(?:/index\.m3u8)?)", url
    ) is not None


def serialized(method):
    """Serialize Cast worker updates and the final pinned transport check."""
    @wraps(method)
    def call(self, *args):
        with self._state_lock:
            return method(self, *args)
    return call


class Observer(BaseController):
    """Only the Cast worker mutates packet state. Transfer immutable snapshots."""

    def __init__(self, player, report):
        super().__init__("urn:x-cast:com.google.cast.media")
        self._state_lock = threading.Lock()
        self.player = player
        self.loop = asyncio.get_running_loop()
        self.report = report
        self.closed = False
        self.connection = self.receiver = None
        self.rejoin = None
        self.unended = False
        self.session = self.failed = ()
        self.started_session = None
        self.loading_since = None
        self.pending = None
        self.replaced = None
        self.retired = deque(maxlen=32)
        self.url = ""
        self.latest = None
        self.request = None
        self.title_probe = None
        self.armed = False
        self.clock = ReceiverClock()

    def emit(self, state, pending=None, delay=None, start=False, reason=None):
        stamp = time.monotonic()
        session, url = pending or (self.session, self.url)
        request = self.request
        self.latest = state, url, session

        def deliver():
            if self.closed:
                return
            if time.monotonic() - stamp > 1 and state != "disconnected":
                # Too old to vouch for a stream. What a person did to it still counts.
                self.report(self.player, "away", "", (), reason="PAUSED" if state == "paused" else reason)
            else:
                self.report(self.player, state, url, session, delay, stamp if start else None,
                            request if state == "paused" else None, reason)

        if not self.closed:
            self.loop.call_soon_threadsafe(deliver)

    def lost(self):
        return self.latest and self.latest[0] == "disconnected"

    def clear(self, *, disconnected=False, reason=None):
        if not disconnected:
            self.rejoin = None
        elif self.session and not self.pending:
            # Only a full report for this exact app, transport, media and URL
            # may establish the title again. Never inherit a delta or a command.
            self.rejoin = self.session[1:], self.url
        # Only the receiver's own word on a live link can tell how a stream ended.
        # Until it comes, a stream that was here is disconnected, never away.
        lost = disconnected and (self.session or self.pending or self.rejoin or self.lost())
        if self.session:
            self.retired.append(self.session)
        self.pending = self.loading_since = self.request = self.replaced = None
        self.session, self.url, self.armed = (), "", False
        self.unended = False
        self.emit("disconnected" if lost else "away", reason=reason)

    @serialized
    def handover(self):
        # A disconnect that timed out never closed the channel.
        self.clear(disconnected=True)
        return self.rejoin, self.latest[0]

    @serialized
    def new_connection_status(self, status):
        self.receiver = None
        self.connection = None
        self.clear(disconnected=True)
        if status.status == "CONNECTED":
            self.connection = uuid4().hex
            print(f"GO! Cast observer connected: {LABELS[self.player]}.")

    @serialized
    def channel_disconnected(self):
        self.receiver = None
        unended = self.unended or self.latest and self.latest[0] in ("playing", "buffering", "paused")
        self.clear(disconnected=True)
        self.unended = unended
        # A Cast channel can reopen without a new TCP connection. Retire
        # commands from the previous channel even if the media IDs survive.
        if self.connection:
            self.connection = uuid4().hex

    @serialized
    def new_cast_status(self, status):
        receiver = None
        if (self.connection and status and status.app_id == MA_APP
                and status.session_id and status.transport_id):
            receiver = (self.connection, status.session_id, status.transport_id)
        if self.receiver != receiver or self.connection and self.lost() and not receiver:
            if not (receiver and self.rejoin and receiver[1:] == self.rejoin[0][:2]):
                # PyChromecast closes the channel before it tells us that the app
                # has gone. On a live link the app then ended a stream that had
                # not ended by itself, which is a Stop.
                self.clear(reason="CANCELLED" if self.unended else None)
            self.receiver = receiver

    @serialized
    def receive_message(self, message, data):
        # Do not let a malformed packet reach the library's exception logger,
        # which includes the original message and its contentId.
        try:
            if data.get("type") != "MEDIA_STATUS":
                return False
            if self.receiver and message.source_id == self.receiver[2]:
                rows = data.get("status")
                if isinstance(rows, list) and len(rows) == 1:
                    # The fast output replies to "*" even for the requesting sender.
                    # Never accept a reply specifically for someone else.
                    dest = getattr(message, "destination_id", None)
                    self.request = (data.get("requestId") if dest and
                                    dest in ("*", getattr(self._socket_client, "source_id", None)) else None)
                    self.media(rows[0])
                    probe = self.title_probe
                    if probe and self.request == probe.request["requestId"]:
                        row = rows[0]
                        media = row.get("media") or {}
                        if (row.get("playerState") == "PLAYING" and self.session
                                and row.get("mediaSessionId") == self.session[3]
                                and media.get("contentId") == self.url
                                and (media.get("metadata") or {}).get("title")):
                            probe.metadata = media["metadata"]
                            probe.position = row.get("currentTime")
                            probe.confirmed = time.monotonic()
                        probe.reply.set()
                else:
                    self.clear()
        except (KeyError, AttributeError, IndexError, TypeError, ValueError):
            self.clear()
        return True

    @contextmanager
    def pinned(self, sid, url, expected):
        # Pin the physical transport, app and media IDs even if the socket
        # changes while writing. Never launch, retarget or reload a receiver.
        # In pinned PyChromecast 14.1.1 send_message takes this RLock and
        # can otherwise wait past a cancellation or reopen a stale channel.
        client = self._socket_client
        if not client or not client._socket_lock.acquire(timeout=.1):
            raise InterruptedError
        try:
            with self._state_lock:
                if (self.closed or not self.is_active or client is not self._socket_client
                        or sid[2] not in client._open_channels or client.connecting
                        or client._force_recon or client.stop.is_set()
                        or self.receiver != sid[:3] or self.session != sid or self.pending
                        or self.latest != (expected, url, sid)):
                    raise InterruptedError
                yield client
                if client._force_recon:  # PyChromecast absorbs socket errors.
                    raise InterruptedError
        finally:
            client._socket_lock.release()

    def _send(self, client, sid, verb, payload):
        # Multiple senders can have the same sequential request counter.
        # Correlate the broadcast with our own positive, one-use Cast ID.
        payload.update(type=verb, sessionId=sid[1], mediaSessionId=sid[3],
                       requestId=1_000_000_000 + secrets.randbelow(1_000_000_000))
        client.send_message(sid[2], self.namespace, payload, no_add_request_id=True)

    def transport(self, stage, verb, payload):
        sid = stage.sid
        phase, expected = {"PAUSE": ("pausing", "playing"), "PLAY": ("resuming", "paused")}[verb]
        with self.pinned(sid, stage.url, expected) as client:
            if (self.player != FAST
                    or stage.phase != phase or not stage.current()
                    or verb == "PLAY" and self.request != stage.pause.get("requestId")
                    or verb == "PAUSE" and time.monotonic() - stage.first >= stage.window):
                raise InterruptedError
            self._send(client, sid, verb, payload)

    def publish_title(self, url, sid, title, current, section=None):
        # MA's receiver intercepts PLAY for metadata but still processes
        # the Play. Require a fresh, addressed PLAYING reply, not a cached
        # state. A later packet, timeout or lost permission vetoes the write.
        probe = TitleProbe()
        try:
            with self.pinned(sid, url, "playing") as client:
                if not current() or self.title_probe:
                    return
                self.title_probe = probe
                self._send(client, sid, "GET_STATUS", probe.request)
            if not probe.reply.wait(.4):
                return
            with self.pinned(sid, url, "playing") as client:
                if (self.request != probe.request["requestId"] or not current()
                        or not probe.confirmed or time.monotonic() - probe.confirmed > .05):
                    return
                metadata = dict(metadataType=3, albumName=SOURCE_NAME, title=title, songName=title)
                # The receiver also processes this as Play. Avoid a redundant
                # command for the same book with no new timing information.
                timing = self.clock.section(sid, probe.position, section)
                if probe.metadata.get("title") == title and all(
                        probe.metadata.get(k) == v for k, v in timing.items()):
                    return
                metadata.update(timing)
                self._send(client, sid, "PLAY", {"customData": {"metadata": metadata}})
        finally:
            with self._state_lock:
                if self.title_probe is probe:
                    self.title_probe = None

    def media(self, row):
        rejoin, self.rejoin = self.rejoin, None
        if rejoin and not (row.get("media") or row.get("extendedStatus")):
            # A delta names no media to match. It is still away, but the full
            # status after it can rejoin.
            self.clear()
            self.rejoin = rejoin
            return
        mid = row.get("mediaSessionId")
        state = row["playerState"]
        media = row.get("media", {})
        extended = row.get("extendedStatus")
        if extended is not None:
            # The outer IDLE reason and mediaSessionId can belong to the
            # previous item. Never use either to authorize a load or an error.
            media = extended["media"]
            url = media.get("contentId")
            new_id = extended.get("mediaSessionId")
            if (state != "IDLE" or extended.get("playerState") != "LOADING"
                    or not valid_url(self.player, url) or url == self.url
                    or media.get("metadata", {}).get("title") != SOURCE_NAME
                    or (new_id is not None and (type(new_id) is not int or new_id < 0))
                    or (self.pending and self.pending[1] != url)):
                self.clear()
                return
            provisional = (*self.receiver, new_id)
            if provisional == self.session or provisional in self.retired:
                # Require the actual new session to supply its own media.
                provisional = (*self.receiver, None)
            if self.pending and self.pending[0][-1] is not None:
                if provisional[-1] is not None and provisional != self.pending[0]:
                    self.clear()
                    return
                provisional = self.pending[0]
            if not self.pending:
                self.loading_since = time.monotonic()
            self.pending = (provisional, url)
            self.armed = False
            # The outer row is the item this load replaces. A connection that
            # never saw that item fail knows its end from here alone. One that
            # Cast says was stopped is never remembered.
            old = (*self.receiver, mid)
            if (type(mid) is int and mid >= 0 and mid != provisional[-1]
                    and old != self.failed
                    and row.get("idleReason") not in ("CANCELLED", "INTERRUPTED")):
                self.replaced = old, row.get("idleReason")
            self.emit("buffering", self.pending)
            return
        if (type(mid) is not int or mid < 0 or
                (row.get("loadingItemId") is not None and state != "BUFFERING")):
            self.clear()
            return
        session = (*self.receiver, mid)
        if session in self.retired:
            return  # late delta from an earlier load
        if (state == "IDLE" and self.replaced and self.replaced[0] == session
                and row.get("idleReason") in (self.replaced[1], "ERROR")
                and (self.pending or self.session != session)):
            return  # The replaced item again. Any other end of it, such as a Stop, is still seen.
        same = self.session == session
        # A delta may omit media entirely. Never inherit content or metadata
        # across a new Cast media session, app session or socket connection.
        # A provisional load can supply a delta's metadata only if the
        # receiver explicitly identified that specific new media session.
        prior = self.url if same else ""
        if self.pending and self.pending[0] == session:
            prior = self.pending[1]
        url = media.get("contentId", prior)
        metadata = media.get("metadata", {})
        title = metadata.get("title", SOURCE_NAME if prior else None)
        if (not valid_url(self.player, url) or not biblo_title(title, metadata.get("albumName"))
                or not prior and title != SOURCE_NAME and not (
                    state in ("PLAYING", "PAUSED", "BUFFERING", "IDLE") and rejoin == (session[1:], url))
                or (prior and url != prior)):
            self.clear()
            return
        if session == self.failed and state == "IDLE" and row.get("idleReason") == "ERROR":
            return
        load = None
        if self.pending:
            expected, pending_url = self.pending
            if (url != pending_url or (expected[-1] is not None and expected != session)):
                self.clear()
                return
            if self.player == FAST and url.endswith(".wav"):
                load = self.loading_since
            self.pending = None
        if self.session and not same:
            self.retired.append(self.session)
        self.session, self.url = session, url
        if state == "IDLE":
            if same and self.armed and row.get("idleReason") == "ERROR" and session != self.failed:
                self.failed = session
                self.emit("error")
            else:
                # The reason can end or allow an outage wait. It never confirms an error.
                self.emit("idle", reason=row.get("idleReason"))
            self.armed = False
        elif state in ("PLAYING", "PAUSED", "BUFFERING"):
            self.armed = state == "PLAYING" or (
                same and self.armed and state == "BUFFERING" and not extended
                and row.get("loadingItemId") is None)
            pos = row.get("currentTime")
            # A real load may spend a while buffering at zero. Give the
            # first Play its own timestamp, never a resume or rebuffer.
            first_play = state == "PLAYING" and session != self.started_session
            if state in ("PLAYING", "PAUSED"):
                self.started_session = session
            start = (url.endswith(".wav") and (first_play or not same and state == "BUFFERING")
                     and (type(pos) in (float, int) and 0 <= pos <= .1
                          or state == "BUFFERING" and "currentTime" not in row))
            tick = time.monotonic()
            # The fast output already receives PCM during extendedStatus.LOADING. Only
            # use this earlier clock after the new stream confirms its identity
            # and zero position. It never advances the command window.
            if load is not None and not same and start and 0 <= tick - load < 3:
                self.clock.measure(session, {"playerState": "BUFFERING"}, load)
            self.emit(state.lower(), delay=self.clock.measure(session, row, tick), start=start)
        else:
            self.clear()


async def resolve(zc, name):
    """Resolve mDNS only. PyChromecast's generic browser also polls unrelated hosts."""
    info = AsyncServiceInfo(SERVICE, name)
    try:
        if not await info.async_request(zc, 2000):
            return UNRESOLVED
    except TimeoutError:
        return UNRESOLVED
    if info.port != 8009:
        return None
    try:
        uid = str(UUID(info.properties[b"id"].decode("ascii")))
    except (AttributeError, KeyError, ValueError):
        return None
    for player, (_, expected) in TARGETS.items():
        if uid == expected:
            for host in info.parsed_addresses(IPVersion.V4Only):
                ip = IPv4Address(host)
                if ip.is_private and not (ip.is_loopback or ip.is_link_local or ip.is_unspecified):
                    return player, host
    return None


def observe(player, host, report, rejoin=None):
    # Specifying the known audio type avoids PyChromecast's DIAL probe.
    info = CastInfo({HostServiceInfo(host, 8009)}, UUID(TARGETS[player][1]),
                    None, None, host, 8009, CAST_TYPE_AUDIO, None)
    cc = Chromecast(info, timeout=3, retry_wait=2)
    observer = Observer(player, report)
    observer.rejoin = rejoin
    cc.register_handler(observer)
    cc.register_status_listener(observer)
    cc.register_connection_listener(observer)
    # The built-in media controller requests status on channel connect.
    # Never call update_status manually: it can launch a receiver.
    cc.start()
    return observer, cc


async def watch(report, devices):
    """Observe only configured UUIDs. Retire a socket if its mDNS binding changes."""
    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    live = {}
    bindings = {}
    rejoins = {}
    changed = asyncio.Event()
    updates = {}

    def on_service(zeroconf, service_type, name, state_change):
        updates[name] = state_change
        changed.set()

    async def retire(player):
        _, observer, cc = live.pop(player)
        devices.pop(player, None)
        # Until its socket has closed the receiver can still report a Stop.
        # Nothing new starts meanwhile: the speaker is no longer listed.
        try:
            # PyChromecast 14.1.1's Chromecast.join explicitly checks
            # Thread.is_alive() and raises TimeoutError after a timed join.
            await asyncio.to_thread(cc.disconnect, timeout=7)
            # A thread that is already done returns before its reports have landed.
            await asyncio.sleep(0)
        except TimeoutError:
            print("GO! Cast observer disconnect timed out.")
        finally:
            observer.closed = True
        # A speaker found again can still be replaying the stream this socket
        # lost. Its next observer may bind it by the same full match only.
        # A worker that outlived the timeout can still change the observer.
        rejoins[player], state = observer.handover()
        report(player, state, "", ())

    async def reconcile():
        # An mDNS rename can advertise two names for the same endpoint.
        # A UUID resolving to two *different* endpoints is ambiguous.
        for player in TARGETS:
            hosts = {host for owner, host in bindings.values() if owner == player}
            target = next(iter(hosts)) if len(hosts) == 1 else None
            if player in live and live[player][0] != target:
                await retire(player)
            if target and player not in live:
                live[player] = (target, *observe(player, target, report, rejoins.pop(player, None)))
                devices[player] = live[player][1]

    browser = AsyncServiceBrowser(zc.zeroconf, SERVICE, handlers=[on_service])
    try:
        while True:
            await changed.wait()
            changed.clear()
            batch = updates.copy()
            updates.clear()
            names = []
            for name, state in batch.items():
                if state == ServiceStateChange.Removed:
                    bindings.pop(name, None)
                else:
                    names.append(name)
            found = await asyncio.gather(*(resolve(zc.zeroconf, name) for name in names))
            for name, target in zip(names, found):
                if name in updates or target is UNRESOLVED:
                    continue
                if target is None:
                    bindings.pop(name, None)
                else:
                    bindings[name] = target
            await reconcile()
    finally:
        await browser.async_cancel()
        await asyncio.gather(*(retire(player) for player in list(live)))
        await zc.async_close()
