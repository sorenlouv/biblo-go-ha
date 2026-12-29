"""One to ten profiles on the same ingress, started on demand, each with an isolated observer."""
import asyncio
from functools import partial
import json
import os
import socket
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

APP = Path(__file__).resolve().parents[1] / "biblo_player"
sys.path.insert(0, str(APP))
import main
import settings

SINGLE = json.loads(Path(__file__).with_name("options.json").read_text())
A, B = SINGLE["speakers"]


def account(number, name):
    return dict(id=number, name=name, source=f"vban_receiver--Input{number}://audio_source/main")


def options(*accounts, **changes):
    return dict(SINGLE, profiles=list(accounts), **changes)


ALMA, MAX, BO = account(1, "Alma"), account(2, "Max"), account(7, "Bo")
FAMILY = options(ALMA, MAX, BO)


class Profiles(unittest.TestCase):
    def test_one_to_ten_distinct_profiles(self):
        ten = [account(n, f"Barn {n}") for n in range(1, 11)]
        for accounts in ([ALMA], [BO], [MAX, ALMA], ten):
            settings.validate(options(*accounts))
        for accounts in ([], [*ten, account(11, "En til")], [ALMA, dict(MAX, id=1)], [ALMA, dict(MAX, name="aLMA")],
                         [ALMA, dict(MAX, source=ALMA["source"])], ["Alma"], None):
            with self.subTest(accounts=accounts), self.assertRaises(ValueError):
                settings.validate(dict(SINGLE, profiles=accounts))
        for changes in (dict(id=0), dict(id=11), dict(id=True), dict(id="2"), dict(name=""), dict(name=" Max"),
                        dict(name="a" * 25), dict(name="M\nax"), dict(name=None), dict(source="other"),
                        dict(source=None)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                settings.validate(options(ALMA, {**MAX, **changes}))

    def test_existing_speakers_can_share_an_external_ha_timer(self):
        third = dict(B, player="media_player.music_c", cast="media_player.cast_c",
                     ma_id="pl000000000003", cast_uuid="00000000-0000-4000-8000-000000000003")
        settings.validate(options(ALMA, MAX, speakers=[A, B, third]))

    def test_the_number_decides_everything_that_must_not_move(self):
        family = settings.profiles(FAMILY)
        self.assertEqual([p.source_name for p in family], ["Biblo GO!", "Biblo GO! 2", "Biblo GO! 7"])
        self.assertEqual([p.home.name for p in family], ["1", "2", "7"])
        self.assertEqual(len({p.signal for p in family}), 3)
        for profile in family:
            self.assertEqual(profile.players, (A["player"], B["player"]))
        # Neither removing nor renaming a profile moves another one's data.
        self.assertEqual(settings.profiles(options(BO))[0], family[2])
        self.assertEqual(settings.profiles(options(dict(BO, name="Ny")))[0].home, family[2].home)

    def test_each_sender_uses_its_own_port_and_stream(self):
        code = "import sender; print(sender.PORT, sender.STREAM.decode(), sender.PROFILE.signal)"
        for number, expected in [(1, "6980 Biblo /dev/shm/signal-1.json"), (2, "6981 Biblo2 /dev/shm/signal-2.json"),
                                 (10, "6989 Biblo10 /dev/shm/signal-10.json")]:
            result = subprocess.run([sys.executable, "-B", "-c", code], cwd=APP, check=True, capture_output=True,
                                    text=True, env={**os.environ, "BIBLO_PROFILE":str(number)})
            self.assertEqual(result.stdout.strip(), expected)

    def test_observer_allows_only_distinct_ungrouped_sessions(self):
        for own in (ALMA, MAX, BO):
            others = [p for p in (ALMA, MAX, BO) if p is not own]
            config = dict(speakers=SINGLE["speakers"], profiles=[own, *others])
            subprocess.run([sys.executable, "-B", "-c", OBSERVER], cwd=APP, check=True,
                           env={**os.environ, "BIBLO_CONFIG":json.dumps(config)})


OBSERVER = """
from unittest.mock import Mock
import cast_watch, ha_link, recovery, settings, speaker_sync

player, peer = settings.PLAYERS
label = settings.SOURCE_NAME
assert len(settings.PEER_SOURCES) == 2 and settings.SOURCE not in settings.PEER_SOURCES
assert cast_watch.biblo_title("Story - Biblo GO!", label)
row = dict(state="playing", attributes=dict(source=label, media_content_id=settings.SOURCE))
assert speaker_sync.state(row) == "playing"
for other in settings.PROFILES[1:]:
    assert not cast_watch.biblo_title("Story - Biblo GO!", other.source_name)
    guard = recovery.Guard(Mock())
    attrs = dict(source=other.source_name, media_content_id=other.source)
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
    data = dict(entity_id=peer, media_content_id=other.source, media_content_type="music")
    event = dict(time_fired="2026-01-01T10:00:00+00:00",
                 data=dict(domain="media_player", service="play_media", service_data=data))
    link._service(event)
    guard.cancel.assert_not_called()
    data["entity_id"] = player
    link._service(event)
    guard.cancel.assert_called_once_with("external command")
    for source in (settings.SOURCE, "vban_receiver--Unknown://audio_source/main", ["unhashable"], None):
        guard.cancel.reset_mock()
        data.update(entity_id=peer, media_content_id=source)
        link._service(event)
        guard.cancel.assert_called_once_with("external command")
    guard.session = None
    guard.start_binding = "staged"
    data.update(entity_id=player, media_content_id=other.source)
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


class Homes(unittest.TestCase):
    def setUp(self):
        self.homes = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def fill(self, **files):
        for name, text in files.items():
            path = self.homes / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def content(self):
        return {str(p.relative_to(self.homes)): p.read_text() for p in self.homes.rglob("*") if p.is_file()}

    def test_the_two_original_profiles_keep_their_logins_and_bookmarks(self):
        (self.homes / "profile").mkdir()
        (self.homes / "profile/cookies").write_text("first login")
        (self.homes / "bookmarks.sqlite3").write_text("first marks")
        (self.homes / "second/profile").mkdir(parents=True)
        (self.homes / "second/profile/cookies").write_text("second login")
        (self.homes / "second/bookmarks.sqlite3").write_text("second marks")
        expected = {"1/profile/cookies":"first login", "1/bookmarks.sqlite3":"first marks",
                    "2/profile/cookies":"second login", "2/bookmarks.sqlite3":"second marks"}
        for _ in range(2):
            main.arrange(self.homes, {1, 2})
            self.assertEqual(self.content(), expected)

    def test_the_data_of_a_disabled_second_account_waits_for_profile_two(self):
        self.fill(profile__cookies="1", second__bookmarks="2")
        main.arrange(self.homes, {1})
        self.assertEqual(self.content(), {"1/profile/cookies":"1", "second/bookmarks":"2"})
        main.arrange(self.homes, {1, 2})
        self.assertEqual(self.content(), {"1/profile/cookies":"1", "2/bookmarks":"2"})

    def test_first_start_has_nothing_to_move(self):
        main.arrange(self.homes, {1})
        self.assertEqual(self.content(), {})

    def test_only_a_removed_profile_loses_its_login_and_bookmarks(self):
        self.fill(**{"1__marks":"1", "2__marks":"2", "7__profile__cookies":"7", "other__file":"kept"})
        main.arrange(self.homes, {1, 7})
        self.assertEqual(self.content(), {"1/marks":"1", "7/profile/cookies":"7", "other/file":"kept"})


class OnDemand(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000
        self.enterContext(patch.object(main, "time", Mock(monotonic=lambda: self.now)))
        self.enterContext(patch("builtins.print"))
        ten = options(*(account(n, f"Barn {n}") for n in range(1, 11)))
        self.players = [main.Player(profile) for profile in settings.profiles(ten)]
        for player in self.players:
            player.start = AsyncMock(side_effect=partial(self.start, player))

    async def start(self, player):
        await asyncio.sleep(0)
        player.remote, player.resources = Mock(signin=Mock(active=False)), Mock(aclose=AsyncMock())
        player.remote.signin.idle = AsyncMock(return_value=True)
        player.watching = asyncio.get_running_loop().create_future()
        player.processes, player.closed = [Mock(returncode=None)], False

    def running(self):
        return [p.profile.id for p in self.players if p.remote]

    async def test_a_profile_starts_once_for_simultaneous_visits(self):
        remotes = await asyncio.gather(*(self.players[2].open() for _ in range(5)))
        self.players[2].start.assert_awaited_once()
        self.assertEqual(len(set(map(id, remotes))), 1)
        self.assertEqual(self.running(), [3])

    async def test_only_the_two_used_last_and_those_in_use_keep_running(self):
        for number in (1, 2, 3, 4, 5):
            await self.players[number - 1].open()
            self.now += 1
        await main.tend(self.players)
        self.assertEqual(self.running(), [1, 2, 3, 4, 5])
        self.now += main.UNUSED
        await self.players[1].open()  # Somebody listens here, or has the page open.
        await main.tend(self.players)
        self.assertEqual(self.running(), [2, 5])
        self.now += 100 * main.UNUSED
        await main.tend(self.players)
        self.assertEqual(self.running(), [2, 5])
        await self.players[0].open()
        await main.tend(self.players)
        self.assertEqual(self.running(), [1, 2])
        self.assertEqual(self.players[0].start.await_count, 2)

    async def test_an_unused_profile_stays_open_while_closing_it_would_lose_something(self):
        self.now = 2 * main.UNUSED
        for player in self.players[:3]:
            await player.open()
        first = self.players[0]
        signin = first.remote.signin

        async def opened(**_):
            await first.open()
            return True

        for change in (dict(return_value=False), dict(side_effect=main.BrowserError("sensitive")),
                       dict(side_effect=TimeoutError), dict(side_effect=opened)):
            with self.subTest(change=change):
                first.used = 0
                signin.idle = AsyncMock(**change)
                await main.tend(self.players)
                signin.idle.assert_awaited_once_with(paused=True)
                self.assertEqual(self.running(), [1, 2, 3])
        first.used = 0
        signin.idle = AsyncMock(return_value=True)
        signin.active = True  # Somebody is signing in.
        await main.tend(self.players)
        self.assertEqual(self.running(), [1, 2, 3])
        signin.active = False
        await main.tend(self.players)
        self.assertEqual(self.running(), [2, 3])

    async def test_a_failed_profile_closes_alone_and_starts_again_later(self):
        first, second = self.players[:2]
        for reason in ("closed", "process", "watching"):
            with self.subTest(reason=reason):
                await asyncio.gather(first.open(), second.open())
                resources = first.resources
                if reason == "closed":
                    first.lost()
                elif reason == "process":
                    first.processes[0].returncode = 1
                else:
                    first.watching.set_result(None)
                await main.tend(self.players)
                resources.aclose.assert_awaited_once()
                self.assertEqual(self.running(), [2])
                with self.assertRaises(main.BrowserError):
                    await first.open()
                self.now += main.RETRY
        await first.open()
        self.assertEqual(self.running(), [1, 2])

    async def test_a_profile_that_cannot_start_is_not_tried_on_every_request(self):
        player = self.players[0]
        player.start.side_effect = RuntimeError("sensitive")
        for _ in range(3):
            with self.assertRaises(main.BrowserError):
                await player.open()
        player.start.assert_awaited_once()
        self.now += main.RETRY
        player.start.side_effect = partial(self.start, player)
        self.assertIs(await player.open(), player.remote)
        self.assertNotIn("sensitive", str(print.mock_calls))


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    """The real start and stop with stand-ins for Firefox and the audio programs."""

    async def asyncSetUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("home", "run"):
            (folder / name).mkdir()
        self.enterContext(patch("settings.HOMES", folder / "home"))
        self.enterContext(patch.object(main, "RUNTIME", folder / "run"))
        self.enterContext(patch.object(Path, "is_socket", return_value=True))
        self.enterContext(patch.object(main.shelf.Shelf, "warm", AsyncMock()))
        self.enterContext(patch("builtins.print"))
        self.commands, self.processes, self.order = [], [], []

        async def spawn(*args, env, **kwargs):
            process, ended = Mock(returncode=None), asyncio.Event()

            def terminate():
                self.order.append(args[0])
                process.returncode = -15
                ended.set()
            process.terminate, process.wait = terminate, ended.wait
            self.commands.append((args, env))
            self.processes.append(process)
            return process

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=spawn))
        self.pipes = []

        async def monitor(number):
            kind = socket.SOCK_SEQPACKET if sys.platform == "linux" else socket.SOCK_DGRAM
            ours, theirs = socket.socketpair(type=kind)
            self.pipes.append((number, theirs))
            self.addCleanup(theirs.close)
            return ours.detach()

        self.cookies = [dict(name="SSESSexample", value="secret", domain=".example.dk", path="/", expires=-1),
                        dict(name="other", value="x", domain=".example.dk", path="/", expires=-1)]
        page = Mock(url=main.HOME, goto=AsyncMock(), close=AsyncMock())
        page.evaluate = AsyncMock(return_value=None)
        self.context = Mock(pages=[page], route=AsyncMock(), add_cookies=AsyncMock(),
                            cookies=AsyncMock(return_value=self.cookies),
                            close=AsyncMock(side_effect=lambda: self.order.append("firefox")))
        self.pw = Mock()
        self.pw.firefox.launch_persistent_context = AsyncMock(return_value=self.context)
        self.player = main.Player(settings.profiles(FAMILY)[2], self.pw, monitor)
        self.addAsyncCleanup(self.player.close)

    def closed(self, pipe):
        pipe.settimeout(.2)
        try:
            pipe.send(b"x")
        except OSError:
            return True
        return False

    async def test_a_profile_only_uses_its_own_folders_audio_and_monitor(self):
        remote = await self.player.open()
        self.assertEqual([number for number, _ in self.pipes], [7])
        (pulse, env), (sender, same) = self.commands
        self.assertEqual(env, same)
        self.assertIn(env["PULSE_SERVER"].removeprefix("unix:"), " ".join(pulse))
        self.assertTrue(env["PULSE_SERVER"].endswith("/run/7/audio"))
        self.assertTrue(env["HOME"].endswith("/home/7"))
        self.assertEqual((sender[-1], env["BIBLO_PROFILE"]), ("/app/sender.py", "7"))
        launch = self.pw.firefox.launch_persistent_context.await_args
        self.assertEqual(launch.args[0], str(self.player.profile.home / "profile"))
        self.assertEqual(launch.kwargs["env"], env)
        self.assertIs(remote.profile, self.player.profile)
        self.assertFalse(self.player.broken())
        self.assertTrue((self.player.profile.home).stat().st_mode & 0o777 == 0o700)

    async def test_closing_keeps_the_login_before_firefox_and_audio_stop(self):
        remote = await self.player.open()
        remote.shelf.account.save(dict(name="Liv Test", expires=None))
        remote.shelf.checkpoint = AsyncMock()
        self.context.add_cookies.side_effect = lambda cookies: self.order.append("login")
        await self.player.close()
        remote.shelf.checkpoint.assert_awaited_once()
        cookie, = self.context.add_cookies.await_args.args[0]
        self.assertEqual(cookie["value"], "secret")
        self.assertGreater(cookie["expires"], main.time.time() + 7 * 86400)
        self.assertEqual(self.order, ["login", "firefox", "python3", "pulseaudio"])
        self.assertTrue(self.closed(self.pipes[0][1]))
        self.assertIsNone(self.player.remote)
        self.assertEqual(self.player.login(), dict(signedIn=True, account="Liv Test"))

    async def test_closing_a_guest_keeps_no_cookie_and_survives_a_dead_browser(self):
        await self.player.open()
        self.context.close.side_effect = main.BrowserError("closed")
        await self.player.close()
        self.context.add_cookies.assert_not_awaited()
        self.assertEqual(self.player.login(), dict(signedIn=False, account=None))
        self.assertTrue(all(process.returncode for process in self.processes))

    async def test_a_firefox_that_hangs_cannot_hold_up_the_app(self):
        await self.player.open()
        self.context.close.side_effect = asyncio.Event().wait
        real = asyncio.timeout
        with patch.object(main.asyncio, "timeout", lambda seconds: real(seconds / 100)):
            async with real(5):
                await self.player.close()
        self.assertTrue(all(process.returncode for process in self.processes))

    async def test_a_failed_start_leaves_nothing_behind(self):
        self.pw.firefox.launch_persistent_context.side_effect = main.BrowserError("sensitive")
        with self.assertRaises(main.BrowserError):
            await self.player.open()
        self.assertIsNone(self.player.remote)
        self.assertEqual(self.order, ["python3", "pulseaudio"])
        self.assertTrue(self.closed(self.pipes[0][1]))
        self.assertNotIn("sensitive", str(print.mock_calls))

    async def test_a_lost_monitor_ends_only_this_player(self):
        await self.player.open()
        self.pipes[0][1].close()
        self.player.remote.shelf.link.player = None
        async with asyncio.timeout(5):
            while not self.player.broken():
                await asyncio.sleep(.05)
        await main.tend([self.player])
        self.assertIsNone(self.player.remote)


class Ingress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("settings.HOMES", Path(self.enterContext(tempfile.TemporaryDirectory()))))
        family = settings.profiles(FAMILY)
        self.enterContext(patch.object(main.shelf, "PROFILES", family))
        self.players = [main.Player(profile) for profile in family]
        # The third profile has not been opened since the app started.
        for player in self.players[:2]:
            player.remote = main.Remote(Mock(pages=[]), Mock(), player.profile)
            player.remote.signin.idle = AsyncMock(return_value=True)
        self.first, self.second = (player.remote for player in self.players[:2])
        self.players[2].start = AsyncMock(side_effect=RuntimeError)
        for player in self.players:
            player.profile.home.mkdir()
        self.client = await self.serve(self.players)
        self.enterContext(patch.object(main, "authorized", side_effect=lambda ip, user, users: user in users))
        self.headers = {"X-Remote-User-Name":"demo", "X-Biblo":"1"}

    async def serve(self, players):
        client = TestClient(TestServer(main.application(players)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def get(self, path):
        response = await self.client.get(path, headers=self.headers, allow_redirects=False)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response

    async def test_routes_and_ownership(self):
        for path in ("/", "/rooms", "/1/", "/2/status", "/profiles", "/idle", "/accounts"):
            self.assertEqual((await self.client.get(path)).status, 403)
        front = await self.get("/")
        self.assertEqual((front.status, front.headers["Location"]), (302, "1/"))
        rooms = await (await self.get("/rooms")).json()
        self.assertEqual([room["profile"] for room in rooms["rooms"]], [1, 2])
        for room in rooms["rooms"]:
            self.assertEqual(room["profiles"], [dict(id=1, name="Alma"), dict(id=2, name="Max"), dict(id=7, name="Bo")])
            self.assertEqual([s["player"] for s in room["speakers"]["outputs"]], [A["player"], B["player"]])
        self.assertNotIn("cast_uuid", str(rooms))
        for player in self.players[:2]:
            remote, prefix = player.remote, f"/{player.profile.id}"
            for path in ("/", "/rooms.js", "/status"):
                response = await self.get(prefix + path)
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

    async def test_the_list_shows_who_is_signed_in_where_without_starting_a_profile(self):
        self.first.shelf.account.save(dict(name="Liv Test", expires=None))
        main.Account(self.players[2].profile.home).save(dict(name=None, expires=main.time.time() + 60))
        expected = [dict(id=1, name="Alma", signedIn=True, account="Liv Test"),
                    dict(id=2, name="Max", signedIn=False, account=None),
                    dict(id=7, name="Bo", signedIn=True, account=None)]
        self.assertEqual(await (await self.get("/accounts")).json(), {"accounts":expected})
        # A profile that isn't running still shows the end of its login.
        main.Account(self.players[2].profile.home).save(dict(name="Bo Test", expires=main.time.time() - 1))
        self.assertFalse((await (await self.get("/accounts")).json())["accounts"][2]["signedIn"])
        self.players[2].start.assert_not_awaited()
        for path in ("/rooms", "/1/status", "/2/status"):
            self.assertNotIn("Test", await (await self.get(path)).text())
        self.first.shelf.clear_library()
        self.assertFalse((await (await self.get("/accounts")).json())["accounts"][0]["signedIn"])

    async def test_a_stopped_profile_starts_for_its_own_requests_only(self):
        for path in ("/7/", "/7/shelf.js", "/rooms", "/idle", "/1/status"):
            self.assertEqual((await self.get(path)).status, 200)
        self.players[2].start.assert_not_awaited()
        self.assertEqual((await self.get("/7/status")).status, 503)
        self.players[2].start.assert_awaited_once()

    async def test_separate_bookmarks_timers_login_and_queue(self):
        a, b = self.first.shelf, self.second.shelf
        self.assertNotEqual(a.marks.path, b.marks.path)
        self.assertNotEqual(self.first.signin.incomplete, self.second.signin.incomplete)
        self.assertNotEqual(a.account.path, b.account.path)
        self.assertIsNot(a.queue, b.queue)
        a.sleep_until = 123
        self.assertFalse(b.sleep_until)
        self.assertTrue((await (await self.get("/idle")).json())["idle"])
        self.second.signin.idle.return_value = False
        self.assertFalse((await (await self.get("/idle")).json())["idle"])
        self.first.signin.logout = AsyncMock()
        self.second.signin.logout = AsyncMock(return_value={"state":"signed-out"})
        headers = {**self.headers, "X-Forwarded-Host":"test", "X-Forwarded-Proto":"https", "Origin":"https://test"}
        response = await self.client.post("/2/login", headers=headers, json={"action":"logout"})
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
            return (await (await self.get("/rooms")).json())["rooms"][1]["canResume"]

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

    async def test_a_removed_profile_only_redirects_navigation(self):
        self.assertEqual((await self.client.get("/3/")).status, 403)
        for path in ("/3/", "/second/"):
            result = await self.get(path)
            self.assertEqual((result.status, result.headers["Location"]), (302, "../"))
        for path in ("/3/status", "/second/status"):
            self.assertEqual((await self.get(path)).status, 410)
        for action in ("play", "login", "queue"):
            result = await self.client.post("/3/" + action, headers=self.headers, json={"action":"stop"})
            self.assertEqual(result.status, 410)

    async def test_validate_large_speaker_list(self):
        speakers = [dict(A, fast=False, label="A"*80, ma_id=f"p{i}", cast_uuid=f"00000000-0000-4000-8000-{i:012d}",
                         player=f"media_player.p{i}", cast=f"media_player.c{i}") for i in range(10, 20)]
        proposed = dict(FAMILY, speakers=[A, B, *speakers])
        self.assertGreater(len(json.dumps(proposed)), 2048)
        result = await self.client.post("/validate", headers=self.headers, json=proposed)
        self.assertEqual(result.status, 200)

    async def test_validate_only_existing_users(self):
        for users, status in [(["demo"], 200), (["different"], 400)]:
            result = await self.client.post("/validate", headers=self.headers, json=dict(FAMILY, users=users))
            self.assertEqual(result.status, status)

    # The development helper's private socket.
    async def ask(self, *lines, uid=0):
        reader, writer = Mock(readline=AsyncMock(side_effect=lines)), Mock(drain=AsyncMock())
        writer.get_extra_info.return_value.getsockopt.return_value = struct.pack("3i", 1, uid, 0)
        with patch.object(socket, "SO_PEERCRED", 17, create=True):
            await main.local_login.serve(self.players, reader, writer)
        writer.close.assert_called_once()
        return [json.loads(call.args[0]) for call in writer.write.call_args_list]

    async def test_helper_sees_every_profile_without_starting_any(self):
        self.first.shelf.account.save(dict(name="Liv Test", expires=None))
        self.second.signin.idle.return_value = False
        status, = await self.ask(b"status\n")
        self.assertEqual(status, dict(build=main.local_login.build(), host=settings.GO_HOST, profiles=[
            dict(id=1, name="Alma", signedIn=True, account="Liv Test", state="idle"),
            dict(id=2, name="Max", signedIn=False, account=None, state="busy"),
            dict(id=7, name="Bo", signedIn=False, account=None, state="idle")]))
        self.players[2].start.assert_not_awaited()
        self.assertEqual(await self.ask(b"status\n", uid=501), [])

    async def test_helper_signs_in_only_the_named_profile(self):
        for login in (self.first.signin, self.second.signin):
            login.prepare = AsyncMock(return_value=dict(state="ready", ticket="t"))
            login.submit = AsyncMock(return_value="signed-in")
            login.cancel = AsyncMock()
        # A story in another profile doesn't matter.
        self.first.signin.idle.return_value = False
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
        self.second.signin.account = AsyncMock(return_value="signed-in")
        self.second.shelf.account.save(dict(name="Bo Test", expires=None))
        result, = await self.ask(b"check 2\n")
        self.assertEqual((result["state"], result["name"], result["account"]), ("signed-in", "Max", "Bo Test"))
        self.second.signin.idle.return_value = False
        result, = await self.ask(b"check 2\n")
        self.assertEqual(result["state"], "busy")
        self.second.signin.account.assert_awaited_once_with(fresh=True)
