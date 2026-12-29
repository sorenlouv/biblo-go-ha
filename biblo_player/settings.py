"""One validated configuration for the browser and the isolated Cast observer."""
from dataclasses import dataclass
from pathlib import Path
import json
import os
import re
from urllib.parse import urlsplit
from uuid import UUID


PROFILE_FIELDS = ("first_name", "second_name", "second_source")
SOURCE_PATTERN = r"vban_receiver--[a-zA-Z0-9]+://audio_source/main"


def validate(opts):
    """Reject ambiguous targets before launching either service."""
    users = opts["users"]
    if not isinstance(users, list) or not users or any(
        not isinstance(user, str) or not user.strip() or user != user.strip() for user in users
    ):
        raise ValueError("users")
    if not re.fullmatch(r"(?:www\.)?go\.(?:[a-z0-9][a-z0-9-]{0,62}\.)+dk", opts["go_host"]):
        raise ValueError("go_host")
    if not re.fullmatch(SOURCE_PATTERN, opts["source"]):
        raise ValueError("source")
    origin = opts["ma_origin"]
    if not re.fullmatch(r"https?://[a-z0-9][a-z0-9.-]*:[0-9]{1,5}", origin) or not urlsplit(origin).port:
        raise ValueError("ma_origin")
    speakers = opts["speakers"]
    if not isinstance(speakers, list) or not speakers:
        raise ValueError("speakers")
    seen, fast = set(), False
    for speaker in speakers:
        if not isinstance(speaker, dict):
            raise ValueError("speakers")
        label = speaker["label"]
        if not label.isprintable() or not label.strip() or len(label) > 80:
            raise ValueError("label")
        for key in ("player", "cast"):
            entity = speaker[key]
            if not re.fullmatch(r"media_player\.[a-z0-9_]+", entity) or entity in seen:
                raise ValueError(key)
            seen.add(entity)
        owner, uid = speaker["ma_id"], speaker["cast_uuid"]
        if not re.fullmatch("[a-zA-Z0-9_-]{1,128}", owner) or owner in seen:
            raise ValueError("ma_id")
        if str(UUID(uid)) != uid or uid in seen:
            raise ValueError("cast_uuid")
        seen.update((owner, uid))
        if "timer" in speaker and not re.fullmatch(r"timer\.[a-z0-9_]+", speaker["timer"]):
            raise ValueError("timer")
        if type(speaker.get("fast", False)) is not bool:
            raise ValueError("fast")
        if speaker.get("fast"):
            # A staged start binds one receiver only. An external timer
            # requires the regular start and recovery path.
            if fast or "timer" in speaker:
                raise ValueError("fast")
            fast = True
    if any(opts.get(key) for key in PROFILE_FIELDS):
        first, second, source = (opts.get(k) for k in PROFILE_FIELDS)
        if any(not isinstance(n, str) or not n.isprintable() or n != n.strip()
               or not 1 <= len(n) <= 24 for n in (first, second)) or first.casefold() == second.casefold():
            raise ValueError("names")
        if not isinstance(source, str) or not re.fullmatch(SOURCE_PATTERN, source) or source == opts["source"]:
            raise ValueError("second_source")
        timers = [s["timer"] for s in speakers if "timer" in s]
        if len(timers) != len(set(timers)):
            raise ValueError("timer")


@dataclass(frozen=True)
class Profile:
    second: bool
    names: tuple
    source: str
    speakers: list

    @property
    def name(self):
        return self.names[self.second] if self.names else ""

    @property
    def players(self):
        return tuple(s["player"] for s in self.speakers)

    @property
    def home(self):
        return Path("/data/home/second" if self.second else "/data/home")

    @property
    def prefix(self):
        return "/second" if self.second else ""

    def display(self, origin):
        display = {"origin": origin, "outputs": [
            {k: s[k] for k in ("player", "cast", "label", "timer", "fast") if k in s}
            for s in self.speakers
        ]}
        if self.names:
            display.update(listeners=self.names, second=self.second)
        return display


def profiles(opts):
    """Each account has a private player and source. Both can use every output."""
    speakers = opts.get("speakers", [])
    if not opts.get("second_source"):
        return (Profile(False, (), opts.get("source", ""), speakers),)
    names = opts["first_name"], opts["second_name"]
    return (Profile(False, names, opts["source"], speakers),
            Profile(True, names, opts["second_source"], speakers))


# Each process gets only its own settings from the launcher. Build-time
# imports have no configured outputs and cannot initiate playback.
_config = json.loads(os.environ.pop("BIBLO_CONFIG", "{}"))
USERS = _config.get("users", [])
SOURCE = _config.get("source", "")
GO_HOST = _config.get("go_host", "go.invalid")
LIBRARY_HOST = GO_HOST.replace("go.", "", 1)
ORIGIN = _config.get("ma_origin", "")
_speakers = _config.get("speakers", [])
PLAYERS = tuple(s["player"] for s in _speakers)
FAST = next((s["player"] for s in _speakers if s.get("fast")), None)
TARGETS = {s["player"]: (s["ma_id"], s["cast_uuid"]) for s in _speakers}
NATIVE = {s["player"]: s["cast"] for s in _speakers}
TIMERS = {s["player"]: s["timer"] for s in _speakers if "timer" in s}
LABELS = {player: f"output {i}" for i, player in enumerate(PLAYERS, 1)}
SOURCE_NAME = "Biblo GO! 2" if _config.get("second") else "Biblo GO!"
PEER_SOURCE = _config.get("peer_source")
PROFILES = profiles(_config)
DISPLAY = PROFILES[0].display(ORIGIN)
