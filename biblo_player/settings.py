"""One validated configuration for the browser and the isolated Cast observer."""
import json
import os
import re
from urllib.parse import urlsplit
from uuid import UUID


def validate(opts):
    """Reject ambiguous targets before launching either service."""
    users = opts["users"]
    if not isinstance(users, list) or not users or any(
        not isinstance(user, str) or not user.strip() or user != user.strip() for user in users
    ):
        raise ValueError("users")
    if not re.fullmatch(r"(?:www\.)?go\.(?:[a-z0-9][a-z0-9-]{0,62}\.)+dk", opts["go_host"]):
        raise ValueError("go_host")
    if not re.fullmatch(r"vban_receiver--[a-zA-Z0-9]+://audio_source/main", opts["source"]):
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
DISPLAY = {"origin": ORIGIN, "outputs": [
    {k: s[k] for k in ("player", "cast", "label", "timer", "fast") if k in s}
    for s in _speakers
]}
