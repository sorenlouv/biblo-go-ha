"""One to ten profiles in the same app, started on demand, each with its own folder and speaker monitor."""
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from go import NAME, PIN, USER
from player import BOOK, NEST, PlayerFixture, until
import main
import settings

APP = Path(__file__).resolve().parents[1] / "biblo_player"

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

    def test_each_profile_gets_a_private_folder(self):
        main.arrange(self.homes, {1, 7})
        self.assertEqual({path.name: path.stat().st_mode & 0o777 for path in self.homes.iterdir()},
                         {"1": 0o700, "7": 0o700})

    def test_only_a_removed_profile_loses_its_login_and_bookmarks(self):
        self.fill(**{"1__marks":"1", "2__marks":"2", "7__profile__device":"7", "other__file":"kept"})
        main.arrange(self.homes, {1, 7})
        self.assertEqual(self.content(), {"1/marks":"1", "7/profile/device":"7", "other/file":"kept"})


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
        player.remote, player.resources = Mock(signin=Mock(active=False), tend=AsyncMock()), Mock(aclose=AsyncMock())
        player.remote.shelf.idle = AsyncMock(return_value=True)
        player.watching = asyncio.get_running_loop().create_future()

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
        shelf, signin = first.remote.shelf, first.remote.signin

        async def opened(**_):
            await first.open()
            return True

        for change in (dict(return_value=False), dict(side_effect=main.BrowserError("sensitive")),
                       dict(side_effect=TimeoutError), dict(side_effect=opened)):
            with self.subTest(change=change):
                first.used = 0
                shelf.idle = AsyncMock(**change)
                await main.tend(self.players)
                shelf.idle.assert_awaited_once_with(paused=True)
                self.assertEqual(self.running(), [1, 2, 3])
        first.used = 0
        shelf.idle = AsyncMock(return_value=True)
        signin.active = True  # Somebody is signing in.
        await main.tend(self.players)
        self.assertEqual(self.running(), [1, 2, 3])
        signin.active = False
        async with first.door:  # Somebody opens the profile right now.
            await main.tend(self.players)
        self.assertEqual(self.running(), [1, 2, 3])
        await main.tend(self.players)
        self.assertEqual(self.running(), [2, 3])

    async def test_every_running_profile_gets_its_firefox_tended(self):
        for player in self.players[:4]:
            await player.open()
        await main.tend(self.players)
        for player in self.players[:4]:
            player.remote.tend.assert_awaited_once_with()

    async def test_a_profile_without_its_monitor_closes_alone_and_starts_again_later(self):
        first, second = self.players[:2]
        await asyncio.gather(first.open(), second.open())
        remote, resources = first.remote, first.resources
        first.watching.set_result(None)
        await main.tend(self.players)
        resources.aclose.assert_awaited_once()
        remote.tend.assert_not_awaited()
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


class Lifecycle(PlayerFixture):
    """The real start and stop of a profile. Only the speaker monitor is a stand-in, at the other end of its pipe."""

    async def fresh(self):
        self.pipes = []

        async def monitor(number):
            kind = socket.SOCK_SEQPACKET if sys.platform == "linux" else socket.SOCK_DGRAM
            ours, theirs = socket.socketpair(type=kind)
            self.pipes.append((number, theirs))
            self.addCleanup(theirs.close)
            return ours.detach()

        self.profile = settings.profiles(FAMILY)[2]
        main.arrange(self.homes, {7})
        self.player = main.Player(self.profile, self.catalogue, None, monitor)
        self.addAsyncCleanup(self.player.close)

    async def sign_in(self):
        """As somebody did in an earlier run."""
        library = main.Library(self.profile.home, self.catalogue)
        self.go.sign_in(library.browser.jar)
        await library.renew(0)
        await library.close()

    async def open(self):
        self.remote = await self.player.open()
        self.s = self.remote.shelf
        self.marks = self.s.marks
        self.remote.input_data = AsyncMock(side_effect=lambda body: body)
        await until(lambda: self.s.cache or self.s.guest_at)

    def closed(self, pipe):
        pipe.settimeout(.2)
        try:
            pipe.send(b"x")
        except OSError:
            return True
        return False

    async def test_a_profile_only_uses_its_own_folder_and_monitor_and_no_firefox_yet(self):
        await self.sign_in()
        await self.open()
        self.assertEqual([number for number, _ in self.pipes], [7])
        self.assertIs(self.remote.profile, self.profile)
        self.assertEqual({path.parent for path in self.homes.rglob("*") if path.is_file()}, {self.homes / "7"})
        self.assertIsNone(self.remote.browser)
        self.assertFalse(self.go.count("/work/"))

    async def test_closing_keeps_the_login_and_the_place_before_firefox_ends(self):
        await self.sign_in()
        await self.open()
        self.assertEqual((await self.start()).status, 200)
        page = self.page
        await self.move(900)
        await self.player.close()
        self.assertTrue(page.is_closed())
        self.assertTrue(self.closed(self.pipes[0][1]))
        self.assertIsNone(self.player.remote)
        self.assertEqual(self.player.login(), dict(signedIn=True, account=NAME))
        self.assertEqual(self.saved(), 900)
        await self.open()
        self.assertEqual(self.s.points()[BOOK["id"]]["position"], 900)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.played(), [895])

    async def test_nothing_that_outlives_its_player_undoes_a_sign_out(self):
        """The app closes a profile that nobody uses. Somebody opens it again at once, and signs out."""
        for part, number in (("identityProviderCallback", 0), ("/ap-service/fbi", 91)):
            with self.subTest(part=part):
                await self.sign_in()
                await self.open()
                self.s.go.credentials.save(dict(user=USER, pin=PIN, agency="700000", worked=1, refused=0))
                before, gate = self.go.count(part), asyncio.Event()
                self.go.gates[part] = gate
                work = [self.s.stay(), self.s.library(force=True)]
                if number:  # A loan that the catalogue has to look up first. The renewal waits behind that.
                    self.go.lend(dict(BOOK, id=f"work-of:870970-basis:{number}"))
                    work.reverse()
                work = [self.s.later(task) for task in work]
                await self.asked(before + 1, part)
                del self.go.gates[part]
                await self.player.close()
                await self.open()
                self.assertEqual((await self.remote.signin.logout("ingress:demo"))["state"], "signed-out")
                gate.set()
                await asyncio.gather(*work, return_exceptions=True)
                await self.player.close()
                self.assertEqual(self.player.login(), dict(signedIn=False, account=None))
                self.assertFalse({"library.json", "credentials.json", "account.json"}
                                 & {path.name for path in self.profile.home.iterdir()})
                self.assertEqual(self.go.patrons, set())

    async def test_a_guest_opens_and_closes_without_a_login(self):
        await self.open()
        self.assertTrue(self.s.guest_at)
        await self.player.close()
        self.assertEqual(self.player.login(), dict(signedIn=False, account=None))
        self.assertFalse((self.profile.home / "library.json").exists())

    async def test_a_page_that_hangs_cannot_hold_up_the_app(self):
        await self.sign_in()
        await self.open()
        await self.start()
        real = asyncio.timeout
        with (patch("shelf.player_state", lambda page: asyncio.Event().wait()),
              patch("main.asyncio.timeout", lambda seconds: real(seconds / 100))):
            async with real(5):
                await self.player.close()
        self.assertIsNone(self.player.remote)

    async def test_a_failed_start_leaves_nothing_behind(self):
        with patch.object(main, "Remote", side_effect=RuntimeError("sensitive")):
            with self.assertRaises(main.BrowserError):
                await self.player.open()
        self.assertIsNone(self.player.remote)
        self.assertTrue(self.closed(self.pipes[0][1]))
        self.assertNotIn("sensitive", str(self.log))
        self.assertIn("GO! profile could not start (RuntimeError).", self.log)

    async def test_a_lost_monitor_ends_only_this_player(self):
        await self.player.open()
        # Before the first read. The datagram pipe on macOS never wakes a reader that already waits.
        self.pipes[0][1].close()
        await until(self.player.watching.done, 5)
        await main.tend([self.player])
        self.assertIsNone(self.player.remote)

    async def test_the_watch_saves_the_place_and_keeps_a_listener_from_being_closed(self):
        await self.sign_in()
        await self.open()
        await self.start()
        await self.move(900)
        self.s.last_write = float("-inf")
        self.player.used = self.remote.wanted = 0
        await until(lambda: self.saved() == 900, 5)
        self.assertEqual(self.s.link.player, NEST)
        self.assertTrue(self.player.used and self.remote.wanted)
        self.assertFalse(await self.player.idle(paused=True))


if __name__ == "__main__":
    unittest.main()
