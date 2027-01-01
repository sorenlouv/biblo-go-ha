"""One-way speaker reports from the HA observer to the unprivileged player."""

import time

from settings import SOURCE_NAME, PLAYERS, SOURCE

STATES = ("playing", "paused", "buffering", "away")


def state(row):
    """Only solo playback of this app's live source can control a book."""
    if not row:
        return "away"
    attrs = row.get("attributes") or {}
    members = attrs.get("group_members") or []
    content = attrs.get("media_content_id")
    # MA may omit the URI while loading. Pause and Play always require it.
    if (attrs.get("source") == SOURCE_NAME
            and (content == SOURCE or row["state"] == "buffering" and content is None)
            and (not members or members == [row["entity_id"]])
            and row["state"] in ("paused", "playing", "buffering")):
        return row["state"]
    return "away"


class Reports:
    def __init__(self, send):
        self.emit = send
        self.active = set()

    def send(self, player, before, current, at):
        # Never pass the complete HA state to the browser process.
        self.emit("speaker", player, [before, current, at])
        if current == "away":
            self.active.discard(player)
        else:
            self.active.add(player)

    def changed(self, player, previous, event_old, new, at):
        if player not in PLAYERS:
            return
        before = state(previous)
        current = state(new)
        if current == before:
            return
        # A missing transition is not evidence that the user pressed Play.
        if state(event_old) != before:
            before = "snapshot"
        self.send(player, before, current, at)

    def snapshot(self, states, *, initial=True):
        # Only from a fresh HA reply. Never confirm playback from a cache
        # when HA is offline, and never turn a reconnect into a resume.
        now = time.time()
        for player in PLAYERS:
            current = state(states.get(player))
            # A new connection cannot complete an earlier Play. Keep a normal
            # heartbeat from interrupting paused -> buffering -> playing.
            if current == "buffering" and not initial:
                self.active.add(player)
            elif current != "away" or player in self.active:
                self.send(player, "snapshot", current, now)


class SpeakerLink:
    def __init__(self):
        self.pauses = 0
        self.bind(None)

    def bind(self, player):
        self.player = player
        self.latest = None
        self.last = time.time()
        self.confirmed = time.monotonic()
        self.held = False
        self.resuming = False

    def expired(self):
        # The observer requests a fresh state every 20 s during playback.
        return self.player and not self.held and time.monotonic() - self.confirmed > 50

    def hear(self, data):
        """Note a report on arrival. Return whether it is about this speaker, and worth waiting for the browser."""
        if data["player"] != self.player or data["at"] <= self.last:
            return False
        if self.latest and self.latest["state"] == "paused" and (data["before"], data["state"]) == ("snapshot", "playing"):
            # The speaker has played on, though nobody has told when. Its Pause can still be waiting in line.
            self.latest["over"] = True
        self.latest = data
        self.pauses += self.silent()
        data["pauses"] = self.pauses
        return True

    def over(self, play):
        """Whether the speaker has paused or gone since this Play, even if somebody has pressed Play once more."""
        return play["pauses"] != self.pauses

    def silent(self):
        """Whether the speaker has paused or gone, by the last thing heard of it. That can still be waiting in line."""
        return bool(self.latest) and self.latest["state"] in ("paused", "away")

    def accept(self, data):
        if not self.player or data["player"] != self.player:
            return None
        stamp, state, before = data["at"], data["state"], data["before"]
        age = time.time() - stamp
        if stamp <= self.last or age < -2 or data.get("over"):
            return None
        # A late report must never start audio. But GO! must not play on while the
        # last thing known of the speaker is that it has paused or gone.
        if age > 10 and not (data is self.latest and self.silent()):
            return None
        # A queued snapshot uses its render time and may be slightly newer
        # than a real transition waiting behind it. Never mask that transition.
        if before != "snapshot":
            self.last = stamp
        else:
            self.resuming = False
        if state == "away":
            self.bind(None)
            return "detach"
        if state == "buffering":
            self.resuming = self.held and before == "paused"
            return None
        self.confirmed = time.monotonic()
        if state == "paused":
            self.resuming = False
            return "pause"
        # A heartbeat, a new stream or the end of an outage must never start audio.
        if self.held and (before == "paused" or (before == "buffering" and self.resuming)):
            self.held = False
            self.resuming = False
            return "resume"
        if self.held and before == "away":
            self.bind(None)
        return None
