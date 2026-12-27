#!/usr/bin/env python3
"""Check or configure the local Music Assistant app via Home Assistant HTTPS.

Only --apply creates a VBAN receiver. Never starts playback or changes an
existing receiver. Enter an administrator token at the hidden prompt only.
"""
import argparse
from contextlib import closing
import getpass
import json
import re
import sys
import time
from urllib.parse import urlsplit
import warnings

import websocket

APP = "d5369777_music_assistant"
DOMAIN = "vban_receiver"
NAME = "Biblo GO!"
SETUP = {
    "bind_ip": "127.0.0.1",
    "bind_port": 6980,
    "sender_host": "127.0.0.1",
    "vban_stream_name": "Biblo",
    "audio_format": "S16LE",
    "sample_rate": 44100,
    "audio_channels": 2,
}


class SetupError(Exception):
    """Safe, local diagnostics. Never include a server response or an ingress URL."""


class HomeAssistant:
    """Authenticated HA WebSocket for setup only."""

    def __init__(self, socket):
        self.socket = socket
        self.counter = 0
        if json.loads(socket.recv())["type"] != "auth_required":
            raise SetupError("Expected Home Assistant.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Home Assistant admin token (hidden): ")
        socket.send(json.dumps({"type": "auth", "access_token": token}))
        del token
        if json.loads(socket.recv())["type"] != "auth_ok":
            raise SetupError("Home Assistant sign-in failed.")

    def call(self, kind, **args):
        self.counter += 1
        self.socket.send(json.dumps({"id": self.counter, "type": kind, **args}))
        message = json.loads(self.socket.recv())
        if message.get("id") != self.counter or not message.get("success"):
            raise SetupError(f"Home Assistant could not complete {kind}.")
        return message["result"]


def origin(url):
    endpoint = urlsplit(url)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment
            or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", endpoint.netloc)):
        raise SetupError("Use your own Home Assistant HTTPS origin without a path.")
    return "wss://" + endpoint.netloc


def speaker(ha, player, cast):
    """Report only the two explicitly requested registry identities."""
    ids = []
    for entity, integration in ((player, "music_assistant"), (cast, "cast")):
        if not re.fullmatch(r"media_player\.[a-z0-9_]+", entity):
            raise SetupError("Provide two media_player entity IDs.")
        row = ha.call("config/entity_registry/get", entity_id=entity)
        if (row.get("entity_id") != entity or row.get("platform") != integration
                or not row.get("unique_id") or row.get("disabled_by")):
            raise SetupError(f"Expected an enabled {integration} entity.")
        ids.append(row["unique_id"])
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", ids[0]) or not re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", ids[1]):
        raise SetupError("Unsupported player identifiers.")
    return {"player": player, "cast": cast, "ma_id": ids[0], "cast_uuid": ids[1]}


def connect(ha, server):
    info = ha.call("supervisor/ingress/info", slug=APP)
    path = info["ingress_url"].rstrip("/")
    if not re.fullmatch(r"/api/hassio_ingress/[a-zA-Z0-9_=-]+", path):
        raise SetupError("Unexpected Home Assistant ingress path.")
    session = ha.call("supervisor/ingress/session", slug=APP)["session"]
    return websocket.create_connection(
        server + path + "/ws", cookie="ingress_session=" + session,
        http_no_proxy=["*"], redirect_limit=0, timeout=140,
    )


class MusicAssistant:
    def __init__(self, socket):
        self.socket = socket
        self.counter = 0
        if not json.loads(socket.recv()).get("homeassistant_addon"):
            raise SetupError("Expected the Music Assistant app on Home Assistant.")

    def call(self, command, **args):
        self.counter += 1
        msg_id = str(self.counter)
        self.socket.send(json.dumps({"message_id": msg_id, "command": command, "args": args}))
        # MA also sends unsolicited events. Setup can take 120 s to install dependencies.
        deadline = time.monotonic() + 140
        while time.monotonic() < deadline:
            msg = json.loads(self.socket.recv())
            if msg.get("message_id") != msg_id:
                continue
            if "result" not in msg or msg.get("partial"):
                raise SetupError(f"Music Assistant did not complete {command}.")
            return msg["result"]
        raise SetupError(f"Music Assistant timed out on {command}.")


def create(ma):
    step = ma.call("config/providers/setup", provider_domain=DOMAIN)
    if step["type"] != "form" or step["step_id"] != "user":
        raise SetupError("Unexpected VBAN setup step. Check Music Assistant before retrying.")
    flow = step["flow_id"]
    if not SETUP.keys() <= {entry["key"] for entry in step["entries"]}:
        ma.call("config/flows/abort", flow_id=flow)
        raise SetupError("VBAN setup fields changed. Check the installed version.")
    # MA's dropdown omits loopback. Supply it explicitly, never accept the wildcard default.
    result = ma.call("config/flows/submit", flow_id=flow, values=SETUP)
    if result["type"] == "form":
        ma.call("config/flows/abort", flow_id=flow)
        raise SetupError("VBAN setup failed. Check the app log and UDP port 6980.")
    if result["type"] != "finish":
        raise SetupError("VBAN setup did not confirm completion. Check Music Assistant.")
    instance = result["result"]["instance_id"]
    if not re.fullmatch(r"vban_receiver--[a-zA-Z0-9]+", instance):
        raise SetupError("Unexpected new provider ID. Check Music Assistant.")
    # These are runtime options. The setup form only accepts transport settings.
    ma.call("config/providers/save", provider_domain=DOMAIN, instance_id=instance,
            values={"name": NAME, "allow_audio_analysis": False})
    return instance


def verify(ma, instance):
    # MA reloads the newly named receiver asynchronously after saving its options.
    deadline = time.monotonic() + 15
    while True:
        config = ma.call("config/providers/get", instance_id=instance)
        if config["status"] == "loaded" and config["name"] == NAME:
            if config["values"]["allow_audio_analysis"]["value"] is not False:
                raise SetupError("Check audio analysis on the Biblo GO! receiver.")
            for source in ma.call("music/live_sources"):
                if source["id"] == f"{instance}://audio_source/main" and source["name"] == NAME:
                    print(f"Music Assistant lists {NAME} as a live source. Audio analysis is off.")
                    print(source["id"])
                    return
        if time.monotonic() >= deadline:
            raise SetupError("The receiver exists but the Biblo GO! live source is unavailable.")
        time.sleep(0.5)


def provision(ma, apply):
    if ma.call("auth/me")["role"] != "admin":
        raise SetupError("The Music Assistant ingress user needs admin access.")
    if not any(item["domain"] == DOMAIN for item in ma.call("providers/manifests")):
        raise SetupError("Music Assistant has no VBAN Receiver provider.")
    configs = ma.call("config/providers", provider_domain=DOMAIN, include_unavailable=True)
    if configs:
        # The API withholds transport settings. Never overwrite or duplicate an unknown listener.
        matching = [c["instance_id"] for c in configs if c.get("name") == NAME]
        if len(matching) != 1:
            raise SetupError("Existing VBAN receiver found. Check its settings. Nothing changed.")
        return verify(ma, matching[0])
    if not apply:
        print("Would add Biblo GO! from Biblo on 127.0.0.1 UDP 6980, stereo S16LE 44100 Hz.")
        return
    verify(ma, create(ma))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Home Assistant HTTPS origin")
    parser.add_argument("--speaker", nargs=2, action="append", metavar=("MA_ENTITY", "CAST_ENTITY"),
                        help="read the IDs of a Music Assistant player and its Cast receiver")
    parser.add_argument("--apply", action="store_true", help="create the missing receiver")
    args = parser.parse_args()
    try:
        server = origin(args.url)
        with closing(websocket.create_connection(server + "/api/websocket", http_no_proxy=["*"],
                                                  redirect_limit=0, timeout=60)) as socket:
            ha = HomeAssistant(socket)
            rows = [speaker(ha, *pair) for pair in args.speaker or []]
            for row in rows:
                print(json.dumps(row))
            with closing(connect(ha, server)) as ma:
                provision(MusicAssistant(ma), args.apply)
    except SetupError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        # Never include server responses, exception text or URLs in diagnostics.
        sys.exit(f"{type(exc).__name__} talking to HA or Music Assistant.")


if __name__ == "__main__":
    main()
