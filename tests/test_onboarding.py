"""The setup process is isolated and can only validate configuration."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

APP = Path(__file__).resolve().parents[1] / "biblo_player"
sys.path.insert(0, str(APP))
import onboarding
import runner

EXAMPLE = json.loads(Path(__file__).with_name("options.json").read_text())


class FirstRun(unittest.IsolatedAsyncioTestCase):
    def test_setup_exec_has_no_credentials(self):
        with patch.dict(os.environ, {"SUPERVISOR_TOKEN":"test-only"}), \
             patch.object(Path, "read_text", return_value='{"speakers":[],"users":[]}'), \
             patch.object(os, "execvpe", side_effect=SystemExit) as execute:
            with self.assertRaises(SystemExit):
                runner.main()
        _, command, env = execute.call_args.args
        self.assertIn("--reuid=biblo", command)
        self.assertEqual(command[-1], "/app/onboarding.py")
        self.assertEqual(set(env), {"PATH", "LANG", "BIBLO_CONFIG"})
        self.assertEqual(json.loads(env["BIBLO_CONFIG"]), {"users": []})

    async def request(self, route, *, peer="172.30.32.2", user="demo", users=(), proposed=None):
        app = onboarding.application(users)
        headers = {"X-Remote-User-Name":user, "X-Remote-User-Id":"user", "Content-Type":"application/json"}
        request = make_mocked_request("POST" if proposed else "GET", route, headers=headers,
                                      app=app).clone(remote=peer)
        if proposed:
            request._read_bytes = json.dumps(proposed).encode()
        app.freeze()
        return await app._handle(request)

    async def test_only_named_ingress_users_and_only_an_existing_user_on_reconfiguration(self):
        for args in ({"peer":"192.0.2.10"}, {"user":""}, {"users":["other"]}):
            with self.assertRaises(web.HTTPForbidden):
                await self.request("/identity", **args)
        result = await self.request("/identity")
        self.assertEqual(json.loads(result.text), {"username":"demo","id":"user"})
        self.assertIn("no-store", result.headers["Cache-Control"])

    async def test_validation_cannot_add_users(self):
        result = await self.request("/validate", proposed=EXAMPLE)
        self.assertEqual(result.status, 200)
        for changes in ({"users":["demo","other"]}, {"go_host":"example.org"}, {"speakers":[]}):
            with self.assertRaises(web.HTTPBadRequest):
                await self.request("/validate", proposed={**EXAMPLE, **changes})
