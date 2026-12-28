"""One-way speaker reports from the HA observer to the unprivileged player."""

import json
import os
import time

from settings import PLAYERS


def state(row, source):
    """Only solo playback of this app's live source can control a book."""
    if not row:
        return "away"
    attrs = row.get("attributes") or {}
    members = attrs.get("group_members") or []
    if (attrs.get("source") == "Biblo GO!"
            and attrs.get("media_content_id") in (None, source)
            and (not members or members == [row["entity_id"]])
            and row["state"] in ("paused", "playing", "buffering")):
        return row["state"]
    return "away"


class Reports:
    def __init__(self, fd, source):
        self.fd = fd
        self.source = source
        self.active = set()
        os.set_inheritable(fd, False)
        os.set_blocking(fd, False)

    def send(self, player, before, current, at):
        # Only these four fields may leave the observer. A full/broken pipe
        # ends observation rather than replaying a late Play or dropping Stop.
        data = {"player": player, "before": before, "state": current, "at": at}
        packet = json.dumps(data).encode() + b"\n"
        if os.write(self.fd, packet) != len(packet):
            raise BrokenPipeError
        if current == "away":
            self.active.discard(player)
        else:
            self.active.add(player)

    def changed(self, player, previous, event_old, new, at):
        if player not in PLAYERS:
            return
        before = state(previous, self.source)
        current = state(new, self.source)
        if current == before:
            return
        # A missing transition is not evidence that the user pressed Play.
        if state(event_old, self.source) != before:
            before = "snapshot"
        self.send(player, before, current, at)

    def snapshot(self, states, *, initial=True):
        # Only from a fresh HA reply. Never confirm playback from a cache
        # when HA is offline, and never turn a reconnect into a resume.
        now = time.time()
        for player in PLAYERS:
            current = state(states.get(player), self.source)
            # A new connection cannot complete an earlier Play. Keep a normal
            # heartbeat from interrupting paused -> buffering -> playing.
            if current == "buffering" and not initial:
                self.active.add(player)
            elif current != "away" or player in self.active:
                self.send(player, "snapshot", current, now)
