"""Public packaging, configuration and isolation checks."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "biblo_player"
sys.path.insert(0, str(APP))
import runner
import settings

FIXTURE = json.loads(Path(__file__).with_name("options.json").read_text())


class Settings(unittest.TestCase):
    def test_no_installation_identity_in_defaults(self):
        repo = yaml.safe_load((ROOT / "repository.yaml").read_text())
        self.assertEqual(repo["url"], "https://github.com/sorenlouv/biblo-go-ha")
        config = yaml.safe_load((APP / "config.yaml").read_text())
        self.assertEqual(config["slug"], APP.name)
        self.assertEqual(config["options"], {"users": [], "speakers": [], "setup": False})
        self.assertEqual(set(config["schema"]), set(FIXTURE) | {"setup"})
        self.assertNotIn("stdin", config)
        self.assertTrue(runner.setup_mode(config["options"]))
        self.assertTrue(runner.setup_mode({**FIXTURE, "setup": True}))
        self.assertFalse(runner.setup_mode(FIXTURE))
        self.assertTrue(runner.setup_mode({"users": ["demo"]}))
        for field in FIXTURE:
            with self.subTest(missing=field):
                self.assertTrue(runner.setup_mode({**FIXTURE, field: None}))
        self.assertNotIn("map", config)
        self.assertIn("home/*", config["backup_exclude"])
        self.assertTrue(config.get("panel_admin", True))
        with self.assertRaises(ValueError):
            settings.validate(config["options"])

    def test_bad_options_fail_closed(self):
        for field, value in [
            ("go_host", "example.dk"), ("go_host", "go.example.dk/other"),
            ("go_host", "go.example.dk@other.net"), ("source", "https://example.net"),
            ("ma_origin", "http://ha.local:8097/source/"), ("ma_origin", "http://ha.local:65536"),
            ("ma_origin", "http://user@ha.local:8097"), ("users", [""]), ("users", "demo"),
            ("speakers", []),
        ]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                settings.validate({**FIXTURE, field: value})
        for field, value in [
            ("player", "media_player.cast_a"), ("cast", "media_player.cast_b"),
            ("ma_id", "pl000000000002"), ("ma_id", ".*"), ("label", ""),
            ("cast_uuid", "bad"), ("timer", "timer.example"), ("fast", 1)
        ]:
            opts = copy.deepcopy(FIXTURE)
            opts["speakers"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                settings.validate(opts)

    def test_no_identity_in_display_config_or_user_in_shared_env(self):
        settings.validate(FIXTURE)
        with patch.object(Path, "read_text", return_value=json.dumps(FIXTURE)):
            source, shared = runner.source()
        self.assertEqual(source, FIXTURE["source"])
        self.assertEqual(set(json.loads(shared)), {"ma_origin", "speakers", "go_host"})
        self.assertEqual(settings.DISPLAY["origin"], FIXTURE["ma_origin"])
        for output in settings.DISPLAY["outputs"]:
            self.assertNotIn("ma_id", output)
            self.assertNotIn("cast_uuid", output)

    def test_one_speaker_no_timer_no_fast_start(self):
        first = {**FIXTURE["speakers"][0], "fast": False}
        opts = {**FIXTURE, "speakers":[first], "go_host":"go.example.dk"}
        settings.validate(opts)
        code = """
import bridge, cast_start, policy, recovery, settings
assert len(bridge.PLAYERS) == 1
assert not settings.TIMERS and settings.FAST is None
assert policy.allowed('https://go.example.dk/',True)
assert not policy.allowed('https://go.other.dk/',True)
assert policy.allowed('https://example.dk/',True)
assert not cast_start.Startup.eligible(recovery.Guard("source", print))
assert not 'BIBLO_CONFIG' in __import__('os').environ
"""
        subprocess.run([sys.executable, "-B", "-c", code], cwd=APP, check=True,
                       env={**os.environ,"BIBLO_CONFIG":json.dumps(opts)})
