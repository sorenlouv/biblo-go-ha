"""The app's web server: who may use it, what the page brings along, and which profile answers."""
import asyncio
import json
import re
import socket
import struct
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from go import NAME, PIN, USER
from player import BOOK, MINI, NEST, PlayerFixture, until
import main
import settings
from test_profiles import A, B, FAMILY, SINGLE

SERVICES = {"GET": ("", "status", "books"), "POST": ("login", "speaker", "play", "search", "queue")}


class Ingress(PlayerFixture):
    async def fresh(self):
        self.family = settings.profiles(FAMILY)
        self.enterContext(patch("shelf.PROFILES", self.family))
        self.players = [main.Player(profile, self.catalogue) for profile in self.family]
        # The third profile has not been opened since the app started.
        for player in self.players[:2]:
            player.remote = await self.new_remote(player.profile)
            player.remote.input_data = main.Remote.input_data
        self.first, self.second = (player.remote for player in self.players[:2])
        self.players[2].profile.home.mkdir()
        self.players[2].start = AsyncMock(side_effect=RuntimeError)
        self.enterContext(patch.object(main, "authorized", side_effect=lambda ip, user, users: user in users))
        self.client = TestClient(TestServer(main.application(self.players)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"X-Remote-User-Name": "demo", "X-Biblo": "1"}

    async def get(self, path, kept=False):
        response = await self.client.get(path, headers=self.headers, allow_redirects=False)
        self.assertEqual("immutable" if kept else "no-store", response.headers["Cache-Control"].split(", ")[-1])
        self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
        return response

    async def post(self, path, **data):
        return await self.client.post(path, headers=self.headers, json=data)

    async def known(self, path="/1/"):
        """What the page tells its scripts."""
        text = await (await self.get(path)).text()
        return json.loads(re.search(r'<script id="known" type="application/json">(.*?)</script>', text)[1])

    async def test_routes_and_ownership(self):
        for path in ("/", "/rooms", "/1/", "/2/status", "/profiles", "/idle", "/accounts", "/shelf.js"):
            self.assertEqual((await self.client.get(path)).status, 403)
        front = await self.get("/")
        self.assertEqual((front.status, front.headers["Location"]), (302, "1/"))
        rooms = await (await self.get("/rooms")).json()
        self.assertEqual([room["profile"] for room in rooms["rooms"]], [1, 2])
        for room in rooms["rooms"]:
            self.assertEqual(room["profiles"], [dict(id=1, name="Alma"), dict(id=2, name="Max"), dict(id=7, name="Bo")])
            self.assertEqual([s["player"] for s in room["speakers"]["outputs"]], [NEST, MINI])
        self.assertNotIn("cast_uuid", str(rooms))
        for player in self.players[:2]:
            prefix, shelf = f"/{player.profile.id}", player.remote.shelf
            for path in ("/", "/status", "/books"):
                response = await self.get(prefix + path)
                self.assertEqual(response.status, 200)
                await response.read()
            for item in (A, B):
                pair = {k: item[k] for k in ("player", "cast", "ma_id", "cast_uuid")}
                self.assertEqual(await (await self.post(prefix + "/speaker", **pair)).json(), {"matched": True})
                for part in pair:
                    result = await self.post(prefix + "/speaker", **{**pair, part: "other"})
                    self.assertEqual(await result.json(), {"matched": False})
            serial = shelf.serial
            for action in ("prepare", "resume", "pause", "stop"):
                result = await self.post(prefix + "/play", action=action, intent="resume", output="media_player.unknown")
                self.assertEqual((await result.json())["error"], "speaker")
                self.assertEqual(shelf.serial, serial)

    async def test_only_shelf_assets_and_player_actions_are_exposed(self):
        shared = {("GET", path) for path in ("/", "/rooms", "/idle", "/accounts", "/profiles", "/setup.css",
                                             "/setup.js", "/identity", *("/" + name for name in main.ASSETS))}
        self.assertEqual({(r.method, r.resource.canonical) for r in self.client.app.router.routes() if r.method != "HEAD"},
                         shared | {("POST", "/validate")}
                         | {(method, "/{id}/" + name) for method, names in SERVICES.items() for name in names})

    async def test_no_cross_site_form_actions(self):
        for path in ("login", "speaker", "play", "search", "queue"):
            for headers in (dict(self.headers, **{"X-Biblo": "0"}), {"X-Remote-User-Name": "demo"}):
                headers.setdefault("X-Forwarded-Host", "test")
                headers.update({"X-Forwarded-Proto": "https", "Origin": "https://test"})
                self.assertEqual((await self.client.post("/1/" + path, headers=headers, json={})).status, 403)
            headers = {**self.headers, "X-Forwarded-Host": "test", "X-Forwarded-Proto": "https", "Origin": "https://test"}
            self.assertEqual((await self.client.post("/1/" + path, headers=headers, data="action=stop")).status, 403)
            for body in ("[]", "{", "5"):
                result = await self.client.post("/1/" + path, headers={**headers, "Content-Type": "application/json"},
                                                data=body)
                self.assertEqual(result.status, 400)

    async def test_the_page_brings_what_the_app_already_knows(self):
        self.go.asked.clear()
        known = await self.known()
        self.assertEqual([book["title"] for book in known["shelf"]["books"]], ["En bog", "En anden bog"])
        self.assertEqual(known["shelf"], await (await self.get("/1/books")).json())
        self.assertEqual(known["status"], await (await self.get("/1/status")).json())
        self.assertEqual([(a["name"], a["signedIn"]) for a in known["accounts"]],
                         [("Alma", True), ("Max", True), ("Bo", False)])
        # Nothing was fetched for it, but GO!'s player is on its way for the first tap.
        self.assertEqual(self.go.count("/loans"), 0)
        self.assertTrue((await self.first.browser.ready()).empty)
        self.assertIsNone(self.second.browser)

    async def test_a_title_cannot_leave_the_element_that_holds_it(self):
        title = '</script><script>alert(1)</script><!-- "&amp;'
        self.first.shelf.cache[BOOK["id"]]["title"] = title
        self.assertEqual((await self.known())["shelf"]["books"][0]["title"], title)
        self.assertNotIn("alert(1)<", await (await self.get("/1/")).text())

    async def test_a_guest_or_an_unknown_shelf_is_not_shown_as_empty(self):
        self.first.shelf.invalidate_library()
        self.go.down = ("/loans",)
        self.assertNotIn("shelf", await self.known())

    async def test_a_phone_keeps_each_asset_until_the_next_update(self):
        text = await (await self.get("/1/")).text()
        assets = re.findall(r'(?:href|src)="\.\./([a-z]+\.(?:js|css)\?v=[0-9a-f]{16})"', text)
        self.assertEqual({asset.split("?")[0] for asset in assets}, set(main.ASSETS))
        self.assertNotRegex(text, r'(?:href|src)="[a-z]+\.(?:js|css)"')
        for asset in assets:
            response = await self.get("/" + asset, kept=True)
            self.assertEqual((response.status, await response.read()),
                             (200, (main.HERE / asset.split("?")[0]).read_bytes()))
        # An open page of another version gets the current file, but may not keep it.
        for query in ("", "?v=", "?v=0123456789abcdef"):
            self.assertEqual((await self.get("/shelf.js" + query)).status, 200)
        self.assertEqual((await self.client.get("/main.py", headers=self.headers)).status, 404)

    async def test_the_list_shows_who_is_signed_in_where_without_starting_a_profile(self):
        self.second.shelf.clear_library()
        main.Account(self.family[2].home).save(dict(name=None, expires=time.time() + 60))
        expected = [dict(id=1, name="Alma", signedIn=True, account=NAME),
                    dict(id=2, name="Max", signedIn=False, account=None),
                    dict(id=7, name="Bo", signedIn=True, account=None)]
        self.assertEqual(await (await self.get("/accounts")).json(), {"accounts": expected})
        self.assertEqual((await self.known())["accounts"], expected)
        # A profile that isn't running still shows the end of its login.
        main.Account(self.family[2].home).save(dict(name="Bo Test", expires=time.time() - 1))
        self.assertFalse((await (await self.get("/accounts")).json())["accounts"][2]["signedIn"])
        self.players[2].start.assert_not_awaited()
        for path in ("/rooms", "/1/status", "/2/status", "/1/books"):
            self.assertNotIn("Liv", await (await self.get(path)).text())
        self.first.shelf.clear_library()
        self.assertFalse((await (await self.get("/accounts")).json())["accounts"][0]["signedIn"])

    async def test_a_stopped_profile_starts_for_its_own_requests_only(self):
        for path in ("/rooms", "/idle", "/1/status", "/accounts"):
            self.assertEqual((await self.get(path)).status, 200)
        self.players[2].start.assert_not_awaited()
        # The page itself never waits for the start.
        opened = asyncio.Event()
        self.players[2].start.side_effect = opened.wait
        known = await self.known("/7/")
        self.assertEqual(list(known), ["accounts"])
        await until(lambda: self.players[2].start.await_count)
        self.players[2].start.side_effect = RuntimeError
        opened.set()
        response = await self.get("/7/status")
        self.assertEqual((response.status, await response.json()), (503, {"ok": False}))

    async def test_separate_bookmarks_timers_login_and_queue(self):
        a, b = self.first.shelf, self.second.shelf
        self.assertNotEqual(a.marks.path, b.marks.path)
        self.assertNotEqual(self.first.signin.incomplete, self.second.signin.incomplete)
        self.assertNotEqual(a.account.path, b.account.path)
        self.assertIsNot(a.go.browser.jar, b.go.browser.jar)
        self.assertIsNot(a.queue, b.queue)
        a.sleep_until = 123
        self.assertFalse(b.sleep_until)
        self.assertFalse((await (await self.get("/idle")).json())["idle"])
        a.sleep_until = None
        self.assertTrue((await (await self.get("/idle")).json())["idle"])
        self.first.signin.logout = AsyncMock()
        headers = {**self.headers, "X-Forwarded-Host": "test", "X-Forwarded-Proto": "https", "Origin": "https://test"}
        response = await self.client.post("/2/login", headers=headers, json={"action": "logout"})
        self.assertEqual(await response.json(), {"state": "signed-out", "stopped": True})
        self.first.signin.logout.assert_not_called()
        self.assertTrue(a.cache)
        self.assertFalse(b.cache)

    async def test_picker_resume_needs_unchanged_book_and_active_observer(self):
        s = self.second.shelf
        self.second.input_data = AsyncMock(side_effect=lambda body: body)
        self.assertEqual((await self.play("loan", s, id=BOOK["id"], output=MINI))[0], 200)
        await self.event("playing", "paused", MINI, shelf=s)
        self.assertTrue(s.link.held)
        s.rescue.confirm = AsyncMock(return_value=True)

        async def can_resume():
            return (await (await self.get("/rooms")).json())["rooms"][1]["canResume"]

        for name in ("sync_error", "save_error", "restore_error", "replay_pending", "need_pause", "completed"):
            with patch.object(s, name, True):
                self.assertFalse(await can_resume())
        s.rescue.confirm.assert_not_awaited()
        self.assertTrue(await can_resume())
        s.rescue.confirm.assert_awaited_once_with("paused")
        s.rescue.confirm.return_value = False
        self.assertFalse(await can_resume())
        self.assertTrue(s.link.held)

    async def test_a_removed_profile_only_redirects_navigation(self):
        self.assertEqual((await self.client.get("/3/")).status, 403)
        for path in ("/3/", "/second/"):
            result = await self.get(path)
            self.assertEqual((result.status, result.headers["Location"]), (302, "../"))
        for path in ("/3/status", "/second/status"):
            self.assertEqual((await self.get(path)).status, 410)
        for action in ("play", "login", "queue"):
            self.assertEqual((await self.post("/3/" + action, action="stop")).status, 410)

    async def test_validate_large_speaker_list(self):
        speakers = [dict(A, fast=False, label="A"*80, ma_id=f"p{i}", cast_uuid=f"00000000-0000-4000-8000-{i:012d}",
                         player=f"media_player.p{i}", cast=f"media_player.c{i}") for i in range(10, 20)]
        proposed = dict(FAMILY, speakers=[A, B, *speakers])
        self.assertGreater(len(json.dumps(proposed)), 2048)
        self.assertEqual((await self.post("/validate", **proposed)).status, 200)

    async def test_validate_only_existing_users(self):
        for users, status in [(["demo"], 200), (["different"], 400)]:
            self.assertEqual((await self.post("/validate", **dict(FAMILY, users=users))).status, status)

    # The development helper's private socket.
    async def ask(self, *lines, uid=0):
        reader, writer = Mock(readline=AsyncMock(side_effect=lines)), Mock(drain=AsyncMock())
        writer.get_extra_info.return_value.getsockopt.return_value = struct.pack("3i", 1, uid, 0)
        with patch.object(socket, "SO_PEERCRED", 17, create=True):
            await main.local_login.serve(self.players, reader, writer)
        writer.close.assert_called_once()
        return [json.loads(call.args[0]) for call in writer.write.call_args_list]

    async def test_helper_sees_every_profile_without_starting_any(self):
        self.second.shelf.clear_library()
        self.second.shelf.sleep_until = 123
        self.first.shelf.go.credentials.save(dict(user=USER, pin=PIN, agency="700000", worked=1, refused=0))
        status, = await self.ask(b"status\n")
        self.assertEqual(status, dict(build=main.local_login.build(), host=settings.GO_HOST, profiles=[
            dict(id=1, name="Alma", signedIn=True, account=NAME, renews=True, state="idle"),
            dict(id=2, name="Max", signedIn=False, account=None, renews=False, state="busy"),
            dict(id=7, name="Bo", signedIn=False, account=None, renews=False, state="idle")]))
        self.players[2].start.assert_not_awaited()
        self.assertEqual(await self.ask(b"status\n", uid=501), [])

    async def test_helper_signs_in_only_the_named_profile(self):
        for login in (self.first.signin, self.second.signin):
            login.prepare = AsyncMock(return_value=dict(state="ready", ticket="t"))
            login.submit = AsyncMock(return_value="signed-in")
            login.cancel = AsyncMock()
        self.second.shelf.account.clear()
        # A story in another profile doesn't matter.
        self.first.shelf.sleep_until = 123
        fields = dict(user="example", pin="code")
        ready, done = await self.ask(b"restore 2\n", json.dumps(fields).encode() + b"\n")
        self.assertEqual((ready["state"], ready["name"], ready["build"]), ("ready", "Max", main.local_login.build()))
        self.assertEqual(done, dict(state="signed-in", signedIn=False, account=None))
        self.second.signin.prepare.assert_awaited_once_with("local")
        self.second.signin.submit.assert_awaited_once_with("local", "t", fields)
        self.first.signin.prepare.assert_not_awaited()
        for bad in (b"restore\n", b"restore 3\n", b"restore 1 2\n", b"confirm 1\n", b"\xff\n", b""):
            self.assertEqual(await self.ask(bad), [])
        self.assertEqual(self.second.signin.prepare.await_count, 1)
        # Signed in already, maybe by someone else since the helper asked for the status.
        self.second.signin.prepare.return_value = dict(state="signed-in")
        self.second.shelf.account.save(dict(name="Bo Test", expires=None))
        result, = await self.ask(b"restore 2\n")
        self.assertEqual((result["state"], result["name"], result["account"]), ("signed-in", "Max", "Bo Test"))

    async def test_helper_check_leaves_a_profile_in_use_alone(self):
        self.go.asked.clear()
        result, = await self.ask(b"check 2\n")
        self.assertEqual((result["state"], result["name"], result["account"]), ("signed-in", "Max", NAME))
        self.assertEqual(self.go.count("/loans"), 1)
        self.second.shelf.sleep_until = 123
        result, = await self.ask(b"check 2\n")
        self.assertEqual(result["state"], "busy")
        self.assertEqual(self.go.count("/loans"), 1)


class Access(unittest.IsolatedAsyncioTestCase):
    async def test_only_supervisor_may_vouch_for_a_configured_user(self):
        request = Mock(remote="172.30.32.2", headers={"X-Remote-User-Name": "demo"})

        async def handler(request):
            return main.web.Response()

        response = await main.ingress(request, handler)
        self.assertIn("no-store", response.headers["Cache-Control"])
        for remote, user in (("192.0.2.30", "demo"), ("172.30.32.2", "service-user"), ("172.30.32.2", None)):
            with self.subTest(remote=remote, user=user), self.assertRaises(main.web.HTTPForbidden):
                await main.ingress(Mock(remote=remote, headers={"X-Remote-User-Name": user}), handler)
        self.assertEqual(SINGLE["users"], ["demo"])


if __name__ == "__main__":
    unittest.main()
