"""Music Assistant provisioning must never reconfigure an existing listener."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import setup_music as setup

INSTANCE = "vban_receiver--Example"
URI = INSTANCE + "://audio_source/main"


class Assistant:
    def __init__(self):
        self.calls = []
        self.answers = {
            "auth/me": {"role": "admin"},
            "providers/manifests": [{"domain": setup.DOMAIN}],
            "config/providers": [],
            "config/providers/setup": {"type": "form", "step_id": "user", "flow_id": "test",
                                       "entries": [{"key": k} for k in setup.SETUP]},
            "config/flows/submit": {"type": "finish", "result": {"instance_id": INSTANCE}},
            "config/providers/save": None,
            "config/providers/get": {"status": "loaded", "name": setup.NAME,
                                     "values": {"allow_audio_analysis": {"value": False}}},
            "music/live_sources": [{"name": setup.NAME, "id": URI}],
            "config/flows/abort": None,
        }

    def call(self, cmd, **args):
        self.calls.append((cmd, args))
        return self.answers[cmd]


@patch("builtins.print")
class SetupTest(unittest.TestCase):
    def setUp(self):
        self.ma = Assistant()

    def test_create_once(self, output):
        setup.provision(self.ma, True)
        calls = dict(self.ma.calls)
        values = calls["config/flows/submit"]["values"]
        self.assertEqual(values["sender_host"], "127.0.0.1")
        self.assertEqual(values["bind_ip"], "127.0.0.1")
        self.assertEqual(values["bind_port"], 6980)
        self.assertEqual(calls["config/providers/save"]["values"],
                         {"name": setup.NAME, "allow_audio_analysis": False})
        output.assert_called_with(URI)
        self.ma.answers["config/providers"] = [{"name": setup.NAME, "instance_id": INSTANCE}]
        self.ma.calls.clear()
        setup.provision(self.ma, True)
        self.assertNotIn("config/providers/setup", dict(self.ma.calls))
        self.assertNotIn("config/providers/save", dict(self.ma.calls))

    def test_dry_run(self, *_):
        setup.provision(self.ma, False)
        self.assertEqual(self.ma.calls[-1][0], "config/providers")

    def test_do_not_change_foreign_receiver(self, *_):
        self.ma.answers["config/providers"] = [{"name": "Other"}]
        with self.assertRaises(setup.SetupError):
            setup.provision(self.ma, True)
        self.assertEqual(self.ma.calls[-1][0], "config/providers")

    def test_abort_if_address_cannot_be_set(self, *_):
        self.ma.answers["config/providers/setup"]["entries"] = []
        with self.assertRaises(setup.SetupError):
            setup.provision(self.ma, True)
        self.assertEqual(self.ma.calls[-1][0], "config/flows/abort")
        self.assertNotIn("config/flows/submit", dict(self.ma.calls))

    def test_analysis_enabled(self, *_):
        self.ma.answers["config/providers/get"]["values"]["allow_audio_analysis"]["value"] = True
        with self.assertRaises(setup.SetupError):
            setup.provision(self.ma, True)


class LocalClient(unittest.TestCase):
    def test_https_origin_only(self):
        self.assertEqual(setup.origin("https://ha.example.org:8123/"), "wss://ha.example.org:8123")
        for value in ("http://ha.example.org", "https://a@ha.example.org", "https://ha.example.org/path",
                      "https://ha.example.org/?query", "https://ha.example.org/#fragment"):
            with self.assertRaises(setup.SetupError):
                setup.origin(value)

    def test_pair_is_explicit_and_platform_checked(self):
        player, cast = "media_player.demo_music", "media_player.demo_cast"
        rows = {player: ("music_assistant", "player1"), cast: ("cast", "00000000-0000-4000-8000-000000000001")}
        class Registry:
            def call(self, kind, entity_id):
                assert kind == "config/entity_registry/get"
                platform, unique = rows[entity_id]
                return dict(entity_id=entity_id, platform=platform, unique_id=unique, extra="unrelated")
        self.assertEqual(setup.speaker(Registry(), player, cast), dict(
            player=player, cast=cast, ma_id=rows[player][1], cast_uuid=rows[cast][1]))
        with self.assertRaises(setup.SetupError):
            setup.speaker(Registry(), cast, player)
