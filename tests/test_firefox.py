"""Firefox runs only while somebody uses the shelf or listens, and a story survives without it."""
import asyncio
import json
from pathlib import Path
import shutil
import signal
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import unquote, urlsplit

from playwright.async_api import Error as BrowserError

from go import PIN, SITE, USER
from player import BOOK, LOAN, NEST, OTHER, OTHER_LOAN, PlayerFixture, Shared, Window, until
import browser
from library import Login
import main
from policy import WALL, allowed
import settings
from test_profiles import FAMILY
from timeline import Rest


class FirefoxFixture(PlayerFixture):
    async def asyncSetUp(self):
        self.ahead = 0
        self.enterContext(patch.object(main, "time", Mock(
            monotonic=lambda: time.monotonic() + self.ahead, time=time.time)))
        await super().asyncSetUp()

    async def awake(self, remote=None):
        remote = remote or self.remote
        remote.expect()
        await remote.browser.ready()
        return remote.browser.tab.page

    async def unused(self, remote=None, seconds=main.UNUSED + 1):
        """Nobody has used the shelf for a while, and the app looks after its players."""
        self.ahead += seconds
        await (remote or self.remote).tend()

    async def at_rest(self, position):
        state = await self.status()
        self.assertIsNone(self.remote.browser)
        self.assertIsInstance(self.s.page, Rest)
        self.assertEqual((state["book"]["id"], state["loaded"], state["playing"], state["position"], state["output"]
                          if "output" in state else None), (BOOK["id"], True, False, position, None))
        self.assertFalse(state["restoreError"] or state["saveError"])
        return state


class OnDemand(FirefoxFixture):
    async def test_a_visit_starts_firefox_and_ten_minutes_without_one_ends_it(self):
        self.assertIsNone(self.remote.browser)
        self.assertFalse(self.go.count("/work/"))
        page = await self.awake()
        self.assertTrue(self.remote.browser.tab.empty)
        first = self.remote.browser
        await self.unused(seconds=main.UNUSED - 5)
        self.assertIs(self.remote.browser, first)
        await self.unused(seconds=10)
        self.assertIsNone(self.remote.browser)
        self.assertTrue(page.is_closed())
        # The next visit starts another one.
        self.assertIsNot(await self.awake(), page)
        self.assertEqual((await self.start()).status, 200)

    async def test_a_guest_only_needs_firefox_to_hear_a_sample(self):
        self.s.clear_library()
        self.remote.expect()
        self.assertIsNone(self.remote.browser)
        self.lend_sample()
        self.assertEqual((await self.play("preview", id=BOOK["id"], output=NEST))[0], 200)
        self.assertTrue(await self.playing())

    async def test_a_search_and_a_read_shelf_have_the_player_on_its_way(self):
        await self.s.search(dict(query="bog"))
        self.assertTrue(self.remote.browser)
        await self.remote.sleep()
        await self.s.books(Mock(query={}))
        self.assertIsNone(self.remote.browser)
        await self.s.books(Mock(query={"refresh": "1"}))
        self.assertTrue(self.remote.browser)

    async def test_a_story_on_a_speaker_keeps_firefox(self):
        await self.start()
        await self.unused()
        self.assertTrue(await self.playing())
        await self.event("playing", "paused")
        await self.unused()
        self.assertTrue(self.remote.browser)
        self.assertEqual(self.s.link.player, NEST)

    async def test_a_paused_story_outlives_firefox_and_goes_on_from_its_place(self):
        await self.start()
        await self.move(610)
        await self.play("pause")
        await self.event("paused", "away")
        timeline_id = self.s.timeline_id
        await self.unused()
        state = await self.at_rest(610)
        self.assertEqual((state["timelineId"], state["syncError"]), (timeline_id, False))
        self.assertTrue(await self.s.idle())
        self.assertEqual((await self.play("resume", output=NEST))[0], 200)
        self.assertEqual((await self.played(), self.go.opened), ([605], [LOAN, LOAN]))

    async def test_a_story_at_rest_can_be_moved_without_firefox(self):
        await self.start()
        await self.move(610)
        await self.play("pause")
        await self.event("paused", "away")
        await self.unused()
        state = json.loads((await self.seek(1500)).body)
        self.assertEqual((state["position"], state["playing"]), (1500, False))
        self.assertEqual(self.saved(), 1500)
        await self.at_rest(1500)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.played(), [1495])

    async def test_a_sample_at_rest_plays_again(self):
        self.lend_sample()
        await self.play("preview", id=BOOK["id"], output=NEST)
        await self.move(90)
        await self.play("pause")
        await self.event("paused", "away")
        self.s.suggestions.clear()
        await self.unused()
        await self.at_rest(90)
        self.assertEqual((await self.play("resume", output=NEST))[0], 200)
        self.assertTrue(await self.playing())
        self.assertFalse(self.go.opened)

    async def test_a_queue_or_timer_or_command_under_way_keeps_firefox(self):
        await self.start()
        await self.play("pause")
        await self.event("paused", "away")
        self.s.queue.items.append({"id": "next"})
        await self.unused()
        self.assertTrue(self.remote.browser)
        self.s.queue.items.clear()
        self.s.sleep_until = time.time() + 900
        await self.unused()
        self.assertTrue(self.remote.browser)
        self.s.sleep_until = None
        async with self.remote.lock:
            await self.unused()
            self.assertTrue(self.remote.browser)
        await self.remote.tend()
        self.assertIsNone(self.remote.browser)

    async def test_somebody_who_comes_back_at_the_last_moment_keeps_firefox(self):
        await self.awake()
        idle = self.s.idle

        async def back(**kwargs):
            self.remote.expect()
            return await idle(**kwargs)
        with patch.object(self.s, "idle", back):
            await self.unused()
        self.assertTrue(self.remote.browser)

    async def test_a_tap_while_firefox_ends_waits_for_the_next_one(self):
        first = await self.awake()
        close, gate = first.context.close, asyncio.Event()

        async def slowly():
            await gate.wait()
            await close()
        with patch.object(first.context, "close", slowly):
            ending = asyncio.create_task(self.unused())
            await until(lambda: not self.remote.browser)
            starting = asyncio.create_task(self.start())
            await until(lambda: self.remote.browser)
            await asyncio.sleep(.1)
            # Both use the same folder, sound and port.
            self.assertFalse(first.is_closed() or self.remote.browser.tab)
            gate.set()
            await ending
        self.assertEqual((await starting).status, 200)
        self.assertTrue(first.is_closed())
        self.assertTrue(await self.playing())

    async def test_each_profile_has_a_firefox_of_its_own(self):
        other = await self.new_remote(settings.profiles(FAMILY)[1])
        first, second = await self.awake(), await self.awake(other)
        self.assertIsNot(first.context, second.context)
        await self.start()
        await self.unused(other)
        self.assertTrue(second.is_closed())
        self.assertTrue(await self.playing())
        self.assertFalse(other.browser or first.is_closed())


class RenewedLogin(FirefoxFixture):
    async def test_the_app_looks_after_the_login_once_an_hour_while_nobody_is_there(self):
        login = Login()
        await login.open((await self.catalogue.site())["login"])
        self.assertTrue(await login.submit(USER, PIN))
        await self.s.adopt(login)

        async def logins(seconds):
            await self.unused(seconds=seconds)
            await asyncio.gather(*self.s.chores)
            return self.go.logins
        self.assertEqual(await logins(main.CHECK + 1), 1)
        with patch("library.RENEWAL", 0):
            self.assertEqual(await logins(main.CHECK - 5), 1)
            await self.awake()
            self.s.sleep_until = time.time() + 900  # Somebody listens.
            self.assertEqual(await logins(main.CHECK + 1), 1)
            self.s.sleep_until = None
            self.assertEqual(await logins(1), 1)
            self.assertIsNone(self.remote.browser)
            self.assertEqual(await logins(1), 2)
            self.assertEqual(await logins(main.CHECK - 5), 2)
            self.assertEqual(await logins(10), 3)
        # Firefox gets the login of now.
        self.assertEqual((await self.start()).status, 200)
        self.assertTrue(await self.playing())


class Trouble(FirefoxFixture):
    async def crashed(self, page):
        """Firefox has gone, and the app has noticed."""
        await page.context.close()
        await until(self.remote.browser.broken)
        await self.remote.tend()

    async def test_a_crash_leaves_the_story_paused_at_its_place(self):
        await self.start()
        await self.move(610)
        await self.s.check_timer()
        await self.crashed(self.page)
        state = await self.at_rest(610)
        self.assertTrue(state["syncError"])
        self.assertIsNone(self.s.link.player)
        self.assertIn("GO! player stopped unexpectedly. It starts again when somebody needs it.", self.log)
        # The speaker's own Play must not start it again. A person can.
        await self.event("paused", "playing")
        self.assertIsNone(self.remote.browser)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.played(), [605])
        self.assertFalse((await self.status())["syncError"])

    async def test_a_crash_while_a_book_opens_ends_only_that_attempt(self):
        await self.awake()
        self.hold()
        starting = asyncio.create_task(self.start())
        await self.asked()
        await self.remote.browser.tab.page.context.close()
        answer = await starting
        self.assertEqual((answer.status, json.loads(answer.body)), (503, {"error": "player"}))
        self.release()
        await self.remote.tend()
        self.assertIsNone(self.remote.browser)
        self.assertEqual((await self.start()).status, 200)

    async def test_a_new_firefox_outlives_the_end_of_the_one_that_crashed(self):
        await self.awake()
        first = self.remote.browser
        await first.tab.page.context.close()
        await until(first.broken)
        async with self.remote.lock:
            tending = asyncio.create_task(self.remote.tend())
            await asyncio.sleep(.05)
            # Before the app can look after the crash, somebody signs out and the next one comes.
            await self.remote.sleep(forget=True)
            second = self.remote.wake()
            await second.ready()
        await tending
        self.assertIs(self.remote.browser, second)
        self.assertFalse(second.broken())

    async def test_a_closed_tab_counts_as_a_crash(self):
        page = await self.awake()
        await page.close()
        self.assertTrue(self.remote.browser.broken())

    async def test_a_page_that_no_longer_answers_is_as_good_as_closed(self):
        await self.awake()
        running = self.remote.browser
        await running.prove()
        self.assertFalse(running.broken())
        # One question stands until it has an answer, so a late one counts. A page that is loading needs another.
        asked, answer = [], asyncio.Event()

        async def evaluate(question):
            asked.append(question)
            if len(asked) == 1:
                raise BrowserError("loading")
            await answer.wait()
        with patch.object(running.tab, "page", Mock(evaluate=evaluate)):
            proving = asyncio.create_task(running.prove())
            await until(lambda: len(asked) == 2)
            self.assertFalse(running.broken() or proving.done())
            answer.set()
            await proving
            self.assertFalse(running.broken())
            answer.clear()
            with patch("browser.SILENT", .8):
                await running.prove()
        self.assertEqual(len(asked), 3)
        self.assertTrue(running.broken())

    async def hang(self):
        """Firefox never answers again, and the clock that looks after the story waits for it with the lock."""
        await self.start()
        await self.move(610)
        await self.s.check_timer()
        self.enterContext(patch.multiple("browser", SILENT=.2, GIVEN_UP=.2))
        await self.remote.tend()
        await self.busy(9)
        ticking = asyncio.create_task(self.s.check_timer())
        await until(self.remote.lock.locked)
        return ticking

    async def test_a_firefox_that_never_answers_again_frees_the_shelf(self):
        ticking = await self.hang()
        hung, page = self.remote.browser, self.page
        await self.unused(seconds=main.STUCK - 1)
        self.assertFalse(self.s.chores)
        await self.unused(seconds=2)
        await asyncio.wait_for(ticking, 4)
        self.assertTrue(hung.broken())
        await self.remote.tend()
        self.assertIsNone(self.s.link.player)
        await self.at_rest(610)
        self.assertEqual((await self.start()).status, 200)
        self.assertIsNot(self.page, page)

    async def test_a_hung_firefox_without_its_sound_cannot_hold_up_the_app(self):
        ticking = await self.hang()
        self.remote.browser.processes.append(Mock(returncode=1))
        # The app has other profiles to look after. It comes back to this one.
        await asyncio.wait_for(self.remote.tend(), 5)
        self.assertTrue(self.remote.browser and not ticking.done())
        await self.unused(seconds=main.STUCK + 1)
        await ticking
        await self.at_rest(610)
        self.assertEqual(self.log.count("GO! player stopped unexpectedly. It starts again when somebody needs it."), 1)

    async def test_a_shelf_that_is_only_busy_keeps_its_firefox(self):
        self.remote.expect()
        async with self.remote.lock:
            for started in (False, True):
                if started:
                    await self.remote.browser.ready()
                self.assertEqual(bool(self.remote.browser.tab), started)
                for _ in range(2):
                    await self.unused(seconds=main.STUCK + 1)
                    await asyncio.gather(*self.s.chores)
                    self.assertFalse(self.remote.browser.broken())

    async def test_the_first_look_at_a_busy_shelf_finds_nothing_wrong(self):
        await self.awake()
        prove = self.remote.browser.prove = Mock()
        async with self.remote.lock:
            await self.remote.tend()
        prove.assert_not_called()

    async def test_a_failed_reading_has_firefox_checked(self):
        await self.start()
        prove = self.remote.browser.prove = AsyncMock()
        with patch("shelf.player_state", AsyncMock(side_effect=BrowserError("sensitive"))):
            await self.s.check_timer()
        await asyncio.gather(*self.s.chores)
        prove.assert_awaited_once_with()

    async def test_a_firefox_that_cannot_start_is_not_tried_on_every_tap(self):
        async def fails(*_):
            raise BrowserError("sensitive")
        with patch.object(Window, "launch", fails):
            answer = await self.start()
            self.assertEqual((answer.status, json.loads(answer.body)), (503, {"error": "player"}))
            await self.remote.tend()
            self.assertIsNone(self.remote.browser)
        for action in (dict(action="loan", id=BOOK["id"], output=NEST),
                       dict(action="prepare", intent="loan", id=BOOK["id"], output=NEST)):
            await self.refuse(action, 503, "player")
        self.assertIsNone(self.remote.browser)
        self.assertNotIn("sensitive", str(self.log))
        self.assertIn("GO! player could not start (Error).", self.log)
        self.ahead += main.RETRY
        self.assertEqual((await self.start()).status, 200)

    async def test_go_can_be_away_while_firefox_starts(self):
        self.go.down = ("/work/",)
        await self.awake()
        self.assertFalse(self.remote.browser.tab.empty or self.remote.browser.broken())
        self.assertIn("GO! did not answer. The next book tries again.", self.log)
        answer = await self.start()
        self.assertEqual((answer.status, json.loads(answer.body)), (503, {"error": "player"}))
        self.go.down = ()
        self.assertEqual((await self.start()).status, 200)

    async def test_the_queue_does_not_go_on_after_a_crash(self):
        await self.start()
        self.s.queue.edit("add", OTHER["id"], self.s.cache[OTHER["id"]])
        await self.move(7195)
        await self.s.check_timer()
        await self.crashed(self.page)
        for _ in range(3):
            await self.s.check_timer()
        self.assertNotIn(OTHER_LOAN, self.go.opened)
        self.assertFalse((await self.status())["playing"])


class Wall(Shared):
    async def test_firefox_gets_the_same_rules_for_addresses_as_the_app(self):
        await self.start_firefox()
        page = await self.firefox.new_page()
        self.addAsyncCleanup(page.close)
        rules = unquote(WALL.partition(",")[2])
        urls = ["https://www.go.example.dk/", "https://cdn.example.net:443/a?b=http://x", "https://audio.example.net",
                "https://192.0.2.10/", "https://192.0.2.10:8123/", "https://[::1]/", "https://localhost/",
                "https://a.localhost/", "https://supervisor/core/api/", "https://homeassistant.local/",
                "https://ha.lan/", "https://nas.home/", "https://1.168.192.in-addr.arpa/", "https://x.internal/",
                "https://www.example.dk:8094/", "https://a:b@www.example.dk/", "http://www.example.dk/",
                "http://127.0.0.1:8973/", "http://172.30.32.2/", "ftp://www.example.dk/"]
        for url in urls:
            with self.subTest(url=url):
                verdict = await page.evaluate(
                    "([rules, url, host]) => new Function(rules + '; return FindProxyForURL(...arguments)')(url, host)",
                    [rules, url, urlsplit(url).hostname])
                self.assertEqual(verdict, "DIRECT" if allowed(url, False) else "PROXY 127.0.0.1:9")
        # GO!'s player also keeps a WebSocket open.
        for url, verdict in (("wss://live.example.net/a", "DIRECT"), ("ws://live.example.net/a", "PROXY 127.0.0.1:9"),
                             ("wss://192.0.2.10/", "PROXY 127.0.0.1:9")):
            self.assertEqual(await page.evaluate(
                "([rules, url, host]) => new Function(rules + '; return FindProxyForURL(...arguments)')(url, host)",
                [rules, url, urlsplit(url).hostname]), verdict)


class Processes(FirefoxFixture):
    """The real start of the sound and Firefox, with stand-ins for the programs."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.run = self.homes / "run"
        self.run.mkdir()
        self.enterContext(patch.object(browser, "RUNTIME", self.run))
        self.enterContext(patch.object(Path, "is_socket", return_value=True))
        self.commands, self.processes, self.order = [], [], []

        async def spawn(*args, env, **_):
            process, ended = Mock(returncode=None), asyncio.Event()

            def die(code=1):
                process.returncode = code
                ended.set()

            def terminate():
                self.order.append(args[0])
                die(-15)
            process.die, process.terminate, process.wait = die, terminate, ended.wait
            process.kill = lambda: die(-9)
            self.commands.append((args, env))
            self.processes.append(process)
            return process

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=spawn))
        self.playwright = Mock(stop=AsyncMock(side_effect=lambda: self.order.append("driver")))
        self.enterContext(patch("browser.async_playwright", lambda: Mock(
            start=AsyncMock(return_value=self.playwright))))
        self.playwright.firefox.launch_persistent_context = AsyncMock(side_effect=self.launched)
        self.driver = browser.Driver()
        self.profile = settings.profiles(FAMILY)[2]
        self.profile.home.mkdir()

    async def launched(self, *_, **__):
        self.found = self.logins()
        self.context = context = await self.firefox.new_context()
        await context.route("**/*", self.go.route)
        await context.new_page()
        await context.new_page()  # Firefox can restore more than one.
        close = context.close

        async def ending():
            self.order.append("firefox")
            await close()
        context.close = ending
        return context

    def open(self):
        player = browser.Browser(self.profile, self.driver, asyncio.Lock(), self.s.go)
        self.addAsyncCleanup(player.close)
        return player

    def sign_in(self):
        """Leave in the folder of Firefox what GO!'s page and its player keep there."""
        folder = self.profile.home / "profile"
        for part in ("ls", "idb"):
            (folder / f"storage/default/https+++{SITE}" / part).mkdir(parents=True, exist_ok=True)
        for name in ("cookies.sqlite", "cookies.sqlite-wal"):
            (folder / name).touch()

    def logins(self):
        folder = self.profile.home / "profile"
        return sorted(path.name for path in (*folder.glob("*.sqlite*"), *folder.glob("storage/default/*/*")))

    async def test_a_profile_only_uses_its_own_folder_and_sound(self):
        player = self.open()
        tab = await player.ready()
        (pulse, env), (sender, same) = self.commands
        self.assertEqual(env, same)
        self.assertEqual(env["PULSE_SERVER"], f"unix:{self.run}/7/audio")
        self.assertIn(f"{self.run}/7/audio", " ".join(pulse))
        self.assertEqual((env["HOME"], env["BIBLO_PROFILE"]), (str(self.profile.home), "7"))
        self.assertEqual(sender[-1], "/app/sender.py")
        launch = self.playwright.firefox.launch_persistent_context.await_args
        self.assertEqual((launch.args[0], launch.kwargs["env"]), (str(self.profile.home / "profile"), env))
        self.assertEqual((self.run / "7").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.context.pages, [tab.page])
        self.assertFalse(player.broken())

    async def test_everything_ends_in_turn(self):
        player = self.open()
        await player.ready()
        await player.close()
        self.assertEqual(self.order, ["firefox", "driver", "python3", "pulseaudio"])

    async def test_a_dead_program_ends_the_player(self):
        for number, others in ((0, "python3"), (1, "pulseaudio")):
            with self.subTest(number=number):
                self.processes.clear()
                self.order.clear()
                player = self.open()
                await player.ready()
                self.processes[number].die()
                self.assertTrue(player.broken())
                await player.close()
                self.assertEqual(self.order, ["firefox", "driver", others])

    async def hangs(self):
        """A player whose Firefox does not close. Playwright only waits for that in the first of several calls."""
        player, self.gone = self.open(), asyncio.Event()
        await player.ready()
        folder = self.profile.home / "profile"
        folder.mkdir()
        (folder / "lock").symlink_to("127.0.0.1:+4321")
        programs = self.enterContext(patch("browser.PROC", self.profile.home / "proc"))
        self.program = programs / "4321" / "cmdline"
        self.program.parent.mkdir(parents=True, exist_ok=True)
        self.program.write_text(f"firefox\0-headless\0-profile\0{folder}\0-juggler-pipe\0")
        self.enterContext(patch.object(self.context, "close", Mock(side_effect=[
            self.gone.wait(), *(asyncio.sleep(0) for _ in range(3))])))
        self.addCleanup(self.gone.set)
        self.kill = self.enterContext(patch("browser.os.killpg"))
        return player

    async def test_a_firefox_that_hangs_is_killed_and_cannot_hold_up_the_app(self):
        for dies, lost, limit in ((True, False, "CLOSING"), (False, True, "GIVEN_UP")):
            with self.subTest(dies=dies):
                player = await self.hangs()
                player.lost = lost
                self.kill.side_effect = lambda *_: dies and self.gone.set()
                with patch("browser." + limit, .1):
                    async with asyncio.timeout(5):
                        await player.close()
                self.kill.assert_called_once_with(4321, signal.SIGKILL)
                self.assertTrue(all(process.returncode for process in self.processes))
                shutil.rmtree(self.profile.home / "profile")

    async def test_only_its_own_firefox_is_killed(self):
        player, kill = await self.hangs(), browser._kill
        # Firefox has just ended after all, and another profile's has got its number.
        self.program.write_text(f"firefox\0-profile\0{self.profile.home}2/profile\0")

        def late(folder):
            kill(folder)
            self.gone.set()
        with patch("browser.CLOSING", .1), patch("browser._kill", late):
            await asyncio.wait_for(player.close(), 5)
        self.kill.assert_not_called()

    async def test_a_firefox_that_hangs_as_it_starts_is_given_up(self):
        with patch("browser.STARTING", .2), patch("playwright.async_api.Page.close", lambda *_: asyncio.Event().wait()):
            player = self.open()
            with self.assertRaises(BrowserError):
                await asyncio.wait_for(player.ready(), 5)
        self.assertTrue(player.broken())
        self.assertEqual(self.order, ["firefox", "driver", "python3", "pulseaudio"])

    async def test_the_next_firefox_waits_for_the_end_of_one_that_does_not_answer(self):
        player = await self.hangs()
        silent = Mock(evaluate=lambda _: asyncio.Event().wait())
        with patch.object(player.tab, "page", silent), patch("browser.SILENT", .1):
            proving = asyncio.create_task(player.prove())
            await until(player.broken)
            closing = asyncio.create_task(player.close())
            await asyncio.sleep(.1)
            self.assertFalse(self.order or closing.done())
            self.gone.set()
            await asyncio.gather(proving, closing)
        self.assertEqual(self.order, ["driver", "python3", "pulseaudio"])
        self.kill.assert_not_called()

    async def test_a_program_that_does_not_end_is_killed(self):
        player = self.open()
        await player.ready()
        self.processes[1].terminate = Mock()
        real = asyncio.timeout
        with patch("browser.asyncio.timeout", lambda seconds: real(seconds / 100)):
            await player.close()
        self.assertEqual([process.returncode for process in self.processes], [-15, -9])

    async def test_a_failed_start_leaves_nothing_behind(self):
        self.playwright.firefox.launch_persistent_context.side_effect = BrowserError("sensitive")
        player = self.open()
        with self.assertRaises(BrowserError):
            await player.ready()
        self.assertTrue(player.broken())
        self.assertEqual(self.order, ["driver", "python3", "pulseaudio"])
        self.assertNotIn("sensitive", str(self.log))
        await player.close()

    async def test_a_start_that_is_not_needed_any_more_ends_before_it_is_done(self):
        gate = asyncio.Event()
        self.addCleanup(gate.set)

        async def hangs(*_, **__):
            await gate.wait()
        self.playwright.firefox.launch_persistent_context.side_effect = hangs
        player = self.open()
        await until(lambda: self.playwright.firefox.launch_persistent_context.await_count)
        wait = asyncio.wait
        with patch("browser.asyncio.wait", lambda tasks, timeout: wait(tasks, timeout=timeout / 100)):
            await player.close()
        self.assertTrue(player.broken())
        self.assertEqual(self.order, ["driver", "python3", "pulseaudio"])

    async def test_the_profiles_share_playwrights_own_process(self):
        async with self.driver as first:
            async with self.driver as second:
                self.assertIs(first, second)
            self.playwright.stop.assert_not_awaited()
        self.playwright.stop.assert_awaited_once_with()
        async with self.driver:
            self.assertTrue(self.driver.running)
        self.assertEqual(self.playwright.stop.await_count, 2)

    async def test_a_guest_never_starts_with_the_logins_of_an_earlier_listener(self):
        self.sign_in()
        everything = self.logins()
        self.assertEqual(everything, ["cookies.sqlite", "cookies.sqlite-wal", "idb", "ls"])
        for signed_in in (True, False):
            if not signed_in:
                self.s.clear_library()
            player = self.open()
            await player.ready()
            await player.close()
            # GO! must still know the device, or each sign-out would use up one of the few a listener can have.
            self.assertEqual(self.found, everything if signed_in else ["ls"])
        self.assertEqual(self.logins(), ["ls"])

    async def test_the_sound_must_reach_music_assistant_first(self):
        player = self.open()
        reports = [{}, {"updated_at": time.time() - 5}, {"updated_at": time.time()}]
        with patch("browser.report", lambda signal: reports.pop(0)):
            await player.sound()
        self.assertFalse(reports)
        await player.ready()
        self.processes[1].die()
        with patch("browser.report", return_value={}), self.assertRaises(BrowserError):
            await player.sound()


if __name__ == "__main__":
    unittest.main()
