"""Exercise both accounts on the same ingress and each isolated observer."""
import json
import os
import socket
import struct
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

APP = Path(__file__).resolve().parents[1] / "biblo_player"
sys.path.insert(0, str(APP))
import main
import settings

SINGLE = json.loads(Path(__file__).with_name("options.json").read_text())
A, B = SINGLE["speakers"]
DUAL = dict(SINGLE, first_name="Alma", second_name="Max",
            second_source="vban_receiver--Second://audio_source/main")


class Profiles(unittest.TestCase):
    def test_require_distinct_names_and_sources(self):
        for key in settings.PROFILE_FIELDS:
            with self.subTest(key=key), self.assertRaises(ValueError):
                settings.validate({**DUAL, key:""})
        for changes in (dict(first_name="mAX"), dict(second_name=" " * 4),
                        dict(second_name="a"*25), dict(second_source=SINGLE["source"]),
                        dict(second_source="other")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                settings.validate({**DUAL, **changes})

    def test_existing_speakers_can_share_an_external_ha_timer(self):
        third = dict(B, player="media_player.music_c", cast="media_player.cast_c",
                     ma_id="pl000000000003", cast_uuid="00000000-0000-4000-8000-000000000003")
        options = dict(DUAL, second_player=A["player"], speakers=[A, B, third])
        settings.validate(options)
        settings.validate({k:v for k, v in options.items() if k != "second_player"})

    def test_both_accounts_share_all_outputs_including_existing_installations(self):
        original, = settings.profiles(SINGLE)
        a, b = settings.profiles(DUAL)
        self.assertEqual(original.home, a.home)
        self.assertEqual(original.source, a.source)
        self.assertEqual(a.players, original.players)
        self.assertEqual(b.players, original.players)
        for previous in (A, B):
            legacy = dict(DUAL, second_player=previous["player"])
            settings.validate(legacy)
            self.assertEqual(settings.profiles(legacy), (a, b))
            single = dict(DUAL, speakers=[previous])
            settings.validate(single)
            for profile in settings.profiles(single):
                self.assertEqual(profile.players, (previous["player"],))

    def test_observer_allows_only_distinct_ungrouped_sessions(self):
        a, b = settings.profiles(DUAL)
        for own, peer in [(a, b), (b, a)]:
            config = dict(speakers=own.speakers, source=own.source, second=own.second,
                          peer_source=peer.source)
            subprocess.run([sys.executable, "-B", "-c", OBSERVER], cwd=APP, check=True,
                           env={**os.environ, "BIBLO_CONFIG":json.dumps(config)})


OBSERVER = """
from unittest.mock import Mock
import cast_watch, ha_link, recovery, settings, speaker_sync

player, peer = settings.PLAYERS
label = settings.SOURCE_NAME
other = "Biblo GO!" if label == "Biblo GO! 2" else "Biblo GO! 2"
assert cast_watch.biblo_title("Story - Biblo GO!", label)
assert not cast_watch.biblo_title("Story - Biblo GO!", other)
row = dict(state="playing", attributes=dict(source=label, media_content_id=settings.SOURCE))
assert speaker_sync.state(row) == "playing"
guard = recovery.Guard(Mock())
attrs = dict(source=other, media_content_id=settings.PEER_SOURCE)
guard.states[peer] = dict(state="playing", attributes=attrs)
assert speaker_sync.state(guard.states[peer]) == "away"
assert guard.solo(player)
attrs["group_members"] = [peer, player]
assert not guard.solo(player)
del attrs["group_members"]
attrs["media_content_id"] = settings.SOURCE
assert not guard.solo(player)
link = ha_link.Link(None, guard, None)
guard.session = recovery.Session("abc", player)
guard.session.phase = "connecting"
guard.cancel = Mock()
data = dict(entity_id=peer, media_content_id=settings.PEER_SOURCE, media_content_type="music")
event = dict(time_fired="2026-01-01T10:00:00+00:00",
             data=dict(domain="media_player", service="play_media", service_data=data))
link._service(event)
guard.cancel.assert_not_called()
data["entity_id"] = player
link._service(event)
guard.cancel.assert_called_once_with("external command")
guard.cancel.reset_mock()
data.update(entity_id=peer, media_content_id=settings.SOURCE)
link._service(event)
guard.cancel.assert_called_once_with("external command")
guard.session = None
guard.start_binding = "staged"
data.update(entity_id=player, media_content_id=settings.PEER_SOURCE)
link._service(event)
assert guard.start_binding is None
guard.stage = Mock()
data["entity_id"] = peer
link._service(event)
guard.stage.command.assert_not_called()
data["entity_id"] = player
link._service(event)
guard.stage.command.assert_called_once()
"""


class Ingress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.remotes = [main.Remote(Mock(pages=[]), Mock(), p) for p in settings.profiles(DUAL)]
        self.first, self.second = self.remotes
        for remote in self.remotes:
            remote.signin.idle = AsyncMock(return_value=True)
        self.client = TestClient(TestServer(main.application(self.remotes)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.enterContext(patch.object(main, "authorized", side_effect=lambda ip, user, users: user in users))
        self.headers = {"X-Remote-User-Name":"demo", "X-Biblo":"1"}

    async def test_dual_routes_and_ownership(self):
        for path in ("/rooms", "/second/", "/second/status", "/profiles", "/idle"):
            self.assertEqual((await self.client.get(path)).status, 403)
        rooms = await (await self.client.get("/rooms", headers=self.headers)).json()
        for i, room in enumerate(rooms["rooms"]):
            self.assertEqual(room["speakers"]["listeners"], ["Alma", "Max"])
            self.assertEqual(room["speakers"]["second"], bool(i))
            self.assertEqual([s["player"] for s in room["speakers"]["outputs"]], [A["player"], B["player"]])
        self.assertNotIn("cast_uuid", str(rooms))
        for remote in self.remotes:
            prefix = remote.profile.prefix
            for path in ("/", "/rooms.js", "/status"):
                response = await self.client.get(prefix + path, headers=self.headers)
                self.assertEqual(response.status, 200)
                await response.read()
            for item in (A, B):
                data = {k:item[k] for k in ("player", "cast", "ma_id", "cast_uuid")}
                result = await self.client.post(prefix+"/speaker", headers=self.headers, json=data)
                self.assertEqual(await result.json(), {"matched":True})
            serial = remote.shelf.serial
            for action in ("prepare", "resume", "pause", "stop"):
                result = await self.client.post(prefix+"/play", headers=self.headers,
                    json=dict(action=action, intent="resume", output="media_player.unknown"))
                self.assertEqual((await result.json())["error"], "speaker")
                self.assertEqual(remote.shelf.serial, serial)

    async def test_names_are_separate_from_listener_labels_and_only_sent_to_the_dialog(self):
        self.first.shelf.account_name = "Liv Test"
        self.second.shelf.account_name = "Bo Test"
        for path, name in (("/account", "Liv Test"), ("/second/account", "Bo Test")):
            self.assertEqual((await self.client.get(path)).status, 403)
            response = await self.client.get(path, headers=self.headers)
            self.assertEqual(await response.json(), {"name": name})
            self.assertIn("no-store", response.headers["Cache-Control"])
        for path in ("/rooms", "/status", "/second/status"):
            self.assertNotIn("Test", await (await self.client.get(path, headers=self.headers)).text())
        self.second.shelf.invalidate_library()
        response = await self.client.get("/second/account", headers=self.headers)
        self.assertEqual(await response.json(), {"name":None})

    async def test_separate_bookmarks_timers_login_and_queue(self):
        a, b = self.first.shelf, self.second.shelf
        self.assertNotEqual(a.marks.path, b.marks.path)
        self.assertNotEqual(self.first.signin.manual, self.second.signin.manual)
        self.assertIsNot(a.queue, b.queue)
        a.sleep_until = 123
        self.assertFalse(b.sleep_until)
        self.second.signin.idle.return_value = False
        self.assertFalse((await (await self.client.get("/idle", headers=self.headers)).json())["idle"])
        self.first.signin.logout = AsyncMock()
        self.second.signin.logout = AsyncMock(return_value={"state":"signed-out"})
        headers = {**self.headers, "X-Forwarded-Host":"test", "X-Forwarded-Proto":"https", "Origin":"https://test"}
        response = await self.client.post("/second/login", headers=headers, json={"action":"logout"})
        self.assertEqual(response.status, 200)
        self.first.signin.logout.assert_not_called()
        self.second.signin.logout.assert_awaited_once()

    async def test_picker_resume_needs_unchanged_book_and_active_observer(self):
        s = self.second.shelf
        s.bound_url = "https://go.example.dk/playing"
        s.bound_page = Mock(url=s.bound_url)
        self.second.context.pages = [s.bound_page]
        s.link.bind(B["player"])
        s.link.held = True
        s.current = dict(id="1", sample=True)
        s.paused_point = (s.timeline_id, 10, 200)
        s.rescue.confirm = AsyncMock(return_value=True)
        state = dict(loaded=True, playing=False, position=10, duration=200)
        self.enterContext(patch.object(main.shelf, "player_state", AsyncMock(return_value=state)))

        async def can_resume():
            result = await self.client.get("/rooms", headers=self.headers)
            return (await result.json())["rooms"][1]["canResume"]

        for flag in ("restore_error", "save_error", "need_pause", "completed"):
            setattr(s, flag, True)
            self.assertFalse(await can_resume())
            setattr(s, flag, False)
        s.rescue.confirm.assert_not_awaited()
        self.assertTrue(await can_resume())
        s.rescue.confirm.assert_awaited_once_with("paused")
        s.rescue.confirm.return_value = False
        self.assertFalse(await can_resume())
        self.assertTrue(s.link.held)

    async def test_retired_shelf_only_redirects_navigation(self):
        single = main.Remote(Mock(pages=[]), Mock(), settings.profiles(SINGLE)[0])
        client = TestClient(TestServer(main.application([single])))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.assertEqual((await client.get("/second/")).status, 403)
        result = await client.get("/second/", headers=self.headers, allow_redirects=False)
        self.assertEqual((result.status, result.headers["Location"]), (302, "../"))
        result = await client.get("/second/status", headers=self.headers)
        self.assertEqual(result.status, 410)
        for action in ("play", "login", "queue"):
            result = await client.post("/second/" + action, headers=self.headers, json={"action":"stop"})
            self.assertEqual(result.status, 404)

    async def test_local_restore_waits_for_the_second_account(self):
        local = self.first.signin
        local.prepare = AsyncMock()
        peer = self.second.signin
        reader, writer = Mock(), Mock()
        reader.readline = AsyncMock(return_value=b"restore\n")
        writer.drain = AsyncMock()
        writer.get_extra_info.return_value.getsockopt.return_value = struct.pack("3i", 1, 0, 0)
        self.enterContext(patch.object(socket, "SO_PEERCRED", 17, create=True))
        for signing_in in (False, True):
            peer.pending = Mock() if signing_in else None
            peer.idle.return_value = signing_in
            writer.write.reset_mock()
            await main.local_login.serve(local, reader, writer, others=[peer])
            self.assertEqual(json.loads(writer.write.call_args.args[0])["state"], "busy")
        local.prepare.assert_not_awaited()

    async def test_validate_large_speaker_list(self):
        speakers = [dict(A, fast=False, label="A"*80, ma_id=f"p{i}", cast_uuid=f"00000000-0000-4000-8000-{i:012d}",
                         player=f"media_player.p{i}", cast=f"media_player.c{i}") for i in range(10, 20)]
        options = dict(DUAL, speakers=[A, B, *speakers])
        self.assertGreater(len(json.dumps(options)), 2048)
        result = await self.client.post("/validate", headers=self.headers, json=options)
        self.assertEqual(result.status, 200)

    async def test_validate_only_existing_users(self):
        for users, status in [(["demo"], 200), (["different"], 400)]:
            result = await self.client.post("/validate", headers=self.headers, json=dict(DUAL, users=users))
            self.assertEqual(result.status, status)
