"""Private, offline end-to-end handoff between the observer, app, Firefox player DOM, SQLite.

A fresh browser and Shelf instance stand in for app restart. No HA, library
account, speaker, network or audio. The fixture mimics GO!'s visible controls.
"""
import asyncio
import json
import socket
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import web
from playwright.async_api import async_playwright, Error as BrowserError

from bookmarks import Bookmarks
from channel import Channel, MAX_PACKET
import loans
from main import listen
from settings import PLAYERS, profiles
from speaker_sync import Reports
from shelf import Shelf, player_state
import timeline

NEST, MINI = PLAYERS
BOOK = {"id": "work-of:870970-basis:1001", "title": "En bog", "author": "", "cover": ""}
OTHER = {**BOOK, "id": "work-of:870970-basis:1002"}
EDITION = "870970-basis:1003"
OTHER_EDITION = "870970-basis:1004"


def library():
    return {BOOK["id"]: dict(BOOK, edition=EDITION), OTHER["id"]: dict(OTHER, edition=OTHER_EDITION)}



PLAYER = """
<div id="player"></div>
<script>
    const host = document.getElementById("player").attachShadow({mode: "open"});
    host.innerHTML = `
      <button aria-label="Afspil">Afspil</button>
      <input type="range" min="0" max="7200" step="7.2" value="0"
             aria-label="Tidsskyder" aria-valuenow="0">`;
    const slider = host.querySelector("input");
    const toggle = host.querySelector("button");
    const played = [];
    toggle.onclick = () => {
      const wasPaused = toggle.ariaLabel === "Afspil";
      if (wasPaused) played.push(+slider.getAttribute("aria-valuenow"));
      toggle.ariaLabel = wasPaused ? "Pause" : "Afspil";
    };
    slider.onchange = () => slider.setAttribute("aria-valuenow", slider.value);
</script>"""


class PlayerFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "points.db"
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        self.browser = await self.pw.firefox.launch(headless=True, firefox_user_prefs={"media.volume_scale":"0.0"})
        self.addAsyncCleanup(self.browser.close)
        await self.fresh()

    async def fresh(self):
        self.page = await self.browser.new_page()
        self.remote = Mock(page=self.page, lock=asyncio.Lock(), input_data=AsyncMock(side_effect=lambda body: body),
                           status=AsyncMock(return_value=web.json_response({})))
        self.s = Shelf(self.remote, Mock(), Bookmarks(self.path))
        self.s.cache = library()
        self.marks = self.s.marks

    async def start(self, book=BOOK, output=NEST, duration=7200, *, restart=False, **extra):
        async def open_book(page, *args, **kwargs):
            await page.goto("about:blank")
            await page.set_content(PLAYER.replace("7200", str(duration)))
        with patch("loans.open_loan", side_effect=open_book):
            return await self.s.play({"action":"restart" if restart else "loan",
                                      "sample":False, "id":book["id"], "output":output, **extra})

    async def move(self, position):
        await self.page.evaluate('p => slider.setAttribute("aria-valuenow", p)', str(position))

    def saved(self):
        return self.marks.load(BOOK["id"], EDITION)["position"]

    async def speaker_event(self, message):
        if self.s.capture_speaker(message):
            await self.s.speaker_event(message)

    async def event(self, before, state, speaker=NEST, age=0):
        await self.speaker_event(dict(player=speaker, before=before, state=state, at=time.time()-age))

    async def playing(self):
        return (await player_state(self.page))["playing"]


class ParallelPlayback(PlayerFixture):
    async def test_two_loans_pause_bookmark_and_sleep_independently(self):
        opts = json.loads(Path(__file__).with_name("options.json").read_text())
        first, second = profiles(dict(opts, first_name="A", second_name="B",
                                      second_source="vban_receiver--Second://audio_source/main"))
        other_page = await self.browser.new_page()
        other_remote = Mock(page=other_page, lock=asyncio.Lock(), input_data=AsyncMock(side_effect=lambda body: body),
                            status=AsyncMock(return_value=web.json_response({})))
        a = Shelf(self.remote, Mock(), self.marks, profile=first)
        b = Shelf(other_remote, Mock(), Bookmarks(self.path.with_name("second.db")), profile=second)
        a.cache, b.cache = library(), library()

        async def open_book(page, *args, **kwargs):
            await page.set_content(PLAYER)

        with patch("loans.open_loan", side_effect=open_book):
            results = await asyncio.gather(a.play(dict(action="loan", id=BOOK["id"], output=NEST)),
                                           b.play(dict(action="loan", id=OTHER["id"], output=MINI)))
        self.assertEqual([r.status for r in results], [200, 200])
        self.assertEqual((a.link.player, b.link.player), (NEST, MINI))
        self.assertEqual((a.current["id"], b.current["id"]), (BOOK["id"], OTHER["id"]))
        await self.move(410)
        await other_page.evaluate('slider.setAttribute("aria-valuenow", "120")')
        await a.play(dict(action="timer", output=NEST, minutes=15))
        deadline = a.sleep_until
        await b.play(dict(action="timer", output=MINI, minutes=30))
        pause = dict(player=MINI, before="playing", state="paused", at=time.time())
        self.assertFalse(a.capture_speaker(pause))
        self.assertTrue(b.capture_speaker(pause))
        await b.speaker_event(pause)
        self.assertTrue(await self.playing())
        self.assertFalse((await player_state(other_page))["playing"])
        self.assertEqual(b.marks.load(OTHER["id"], OTHER_EDITION)["position"], 120)
        self.assertFalse(a.marks.load(OTHER["id"], OTHER_EDITION))
        await b.speaker_event(dict(player=MINI, before="paused", state="playing", at=time.time()))
        self.assertTrue((await player_state(other_page))["playing"])
        self.assertEqual(a.sleep_until, deadline)
        a.sleep_until = time.time() - 1
        await a.check_timer()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 410)
        self.assertTrue((await player_state(other_page))["playing"])
        self.assertEqual(b.link.player, MINI)
        self.assertGreater(b.sleep_until, deadline)
        await b.play(dict(action="stop", output=MINI))

        # A can continue on the Mini that B just released.
        result = await a.play(dict(action="resume", output=MINI))
        self.assertEqual(result.status, 200)
        self.assertEqual((a.link.player, b.link.player), (MINI, None))
        self.assertTrue(await self.playing())
        self.assertFalse((await player_state(other_page))["playing"])
        self.assertEqual(a.current["id"], BOOK["id"])
        self.assertEqual(b.current["id"], OTHER["id"])


class Playback(PlayerFixture):
    async def seek(self, position, **override):
        return await self.s.play({"action":"seek", "timelineId":self.s.timeline_id,
                                  "output":NEST, "position":position, **override})

    async def test_restart_explicit_zero_survives_reopen(self):
        self.marks.save(BOOK["id"], EDITION, {"position": 3642, "duration": 7200})
        self.assertEqual((await self.start(restart=True)).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 0)
        await self.s.play({"action":"stop"})
        await self.fresh()
        await self.start()
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 0)

    async def test_restart_and_replay_both_end_behaviours(self):
        await self.start()
        await self.move(122)
        await self.s.checkpoint()
        await self.s.play({"action":"timer","minutes":15})
        deadline = self.s.sleep_until
        self.assertEqual((await self.start(restart=True)).status, 200)
        self.assertEqual(self.saved(), 0)
        self.assertEqual(self.s.sleep_until, deadline)
        for end in (7200, 0):
            await self.move(7199)
            await self.s.checkpoint()
            await self.move(end)
            await self.s.play({"action":"pause"})
            self.assertTrue(self.s.completed)
            self.assertIsNone(self.s.sleep_until)
            self.assertEqual((await self.start(restart=True)).status, 200)
            self.assertFalse(self.s.completed)
            self.assertTrue(await self.playing())
            self.assertEqual(self.s.link.player, NEST)
            self.assertEqual(self.saved(), 0)
        self.assertEqual(await self.page.evaluate("played"), [0,0,0,0])

    async def test_seek_preserves_transport_and_timer(self):
        await self.start()
        await self.s.play({"action":"timer","minutes":15})
        deadline = self.s.sleep_until
        self.assertEqual((await self.seek(4123)).status, 200)
        self.assertEqual(self.saved(), 4123)
        self.assertEqual(await self.page.evaluate("played"), [0,4123])
        await self.event("playing","paused")
        self.assertEqual((await self.seek(222)).status, 200)
        self.assertEqual(self.saved(), 222)
        self.assertFalse(await self.playing())
        self.assertEqual(self.s.sleep_until, deadline)
        await self.event("paused","playing")
        self.assertEqual(await self.page.evaluate("played"), [0,4123,222])
        await self.s.play({"action":"stop"})
        self.assertEqual((await self.seek(0)).status, 200)
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.link.player)
        self.assertEqual(self.saved(), 0)

    async def test_timer_outlives_the_book_it_was_set_on(self):
        for case in ("book", "restart", "session", "browser"):
            with self.subTest(case=case):
                await self.start()
                await self.s.play({"action":"timer","minutes":15})
                deadline = self.s.sleep_until
                if case in ("book", "restart"):
                    self.assertEqual((await self.start(OTHER, restart=case == "restart")).status, 200)
                    self.assertEqual(self.s.current["id"], OTHER["id"])
                    self.assertTrue(await self.playing())
                else:
                    # The open fails only after the previous book is forgotten.
                    error = loans.LoanError("session") if case == "session" else BrowserError("closed")
                    with patch("loans.open_loan", side_effect=error):
                        response = await self.s.play({"action":"loan", "id":OTHER["id"], "output":NEST})
                    self.assertEqual(response.status, 409 if case == "session" else 503)
                    self.assertIsNone(self.s.current)
                self.assertEqual(self.s.sleep_until, deadline)
                self.s.sleep_until -= 901
                await self.s.check_timer()
                self.assertFalse(await self.playing())
                self.assertIsNone(self.s.sleep_until)

    async def test_ended_timer_never_follows_the_next_book(self):
        await self.start()
        for end in ({"action":"timer","minutes":0}, {"action":"stop"}):
            await self.s.play({"action":"timer","minutes":15})
            await self.start(OTHER)
            await self.s.play(end)
            self.assertIsNone(self.s.sleep_until)
            self.assertEqual((await self.start()).status, 200)
            self.assertIsNone(self.s.sleep_until)
        # Spent just before the tap: the tap is refused and expiry still runs.
        count = await self.page.evaluate("played.length")
        self.s.sleep_until = time.time() - 1
        self.assertEqual(json.loads((await self.start(OTHER)).body)["error"], "changed")
        self.assertEqual(await self.page.evaluate("played.length"), count)
        await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.sleep_until)
        # Spent while the next book opens: that book never starts.
        await self.start()
        await self.s.play({"action":"timer","minutes":15})
        late = []
        async def open_late(page, *args, **kwargs):
            await page.goto("about:blank")
            await page.set_content(PLAYER)
            late.append(901)
        with patch("shelf.time.time", side_effect=lambda now=time.time: now() + sum(late)), \
                patch("loans.open_loan", side_effect=open_late):
            response = await self.s.play({"action":"loan", "id":OTHER["id"], "output":NEST})
            self.assertEqual(json.loads(response.body)["error"], "changed")
            self.assertEqual(await self.page.evaluate("played"), [])
            await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.sleep_until)
        self.assertEqual((await self.start()).status, 200)
        self.assertTrue(await self.playing())
        self.assertIsNone(self.s.sleep_until)

    async def test_seek_on_preview_never_changes_loan(self):
        await self.start()
        await self.move(601)
        await self.s.checkpoint()
        self.s.current = {**BOOK,"sample":True}
        self.s.suggestions[BOOK["id"]] = BOOK
        self.s.edition = self.s.last_point = None
        self.assertEqual((await self.seek(15)).status, 200)
        self.assertEqual((await self.s.play({"action":"restart","id":BOOK["id"],
                                            "sample":True,"output":NEST})).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0,15,0])
        self.assertEqual(self.saved(), 601)

    async def test_seek_rejects_stale_or_invalid_requests(self):
        await self.start()
        old = self.s.timeline_id
        for bad in (None, -1, True, "32", 7201, float("inf"), float("nan")):
            self.assertEqual((await self.seek(bad)).status, 400)
        self.assertEqual((await self.seek(10, output=MINI)).status, 409)
        self.assertEqual((await self.seek(800)).status, 200)
        self.assertEqual((await self.seek(4, timelineId=old)).status, 409)
        self.assertEqual(self.saved(), 800)
        old = self.s.timeline_id
        await self.start(OTHER)
        self.assertEqual((await self.seek(32, timelineId=old)).status, 409)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertTrue(await self.playing())

    async def test_resume_during_a_samples_restart_ends_the_restart(self):
        import timeline
        await self.start()
        self.s.current = {**BOOK, "sample": True}
        self.s.suggestions[BOOK["id"]] = BOOK
        self.s.edition = self.s.last_point = None
        seek, entered = timeline.seek, asyncio.Event()
        async def slow(*args, **kw):
            entered.set()
            await asyncio.sleep(.4)
            return await seek(*args, **kw)
        with patch("timeline.seek", slow):
            restart = asyncio.create_task(self.s.play(
                {"action": "restart", "id": BOOK["id"], "sample": True, "output": NEST}))
            await asyncio.wait_for(entered.wait(), 5)
            # The move under way is no failed one. A newer Play ends it as any tap does.
            self.assertTrue(self.s.restore_error and self.s.loading)
            serial = self.s.serial
            resume = await self.s.play({"action": "resume", "output": NEST})
        self.assertEqual((resume.status, (await restart).status), (200, 409))
        self.assertGreater(self.s.serial, serial)
        self.assertFalse(self.s.restore_error)
        self.assertTrue(await self.playing())

    async def test_resume_after_a_samples_failed_move_leaves_another_start_alone(self):
        await self.start()
        self.s.current = {**BOOK, "sample": True}
        self.s.suggestions[BOOK["id"]] = BOOK
        self.s.edition = self.s.last_point = None
        with patch("timeline.seek", return_value=False):
            await self.refuse(dict(action="seek", timelineId=self.s.timeline_id, output=NEST, position=15),
                              409, "restore")
        self.assertTrue(self.s.restore_error)
        pause, entered, release = self.s.pause, asyncio.Event(), asyncio.Event()
        async def waiting(page):
            entered.set()
            await release.wait()
            await pause(page)
        with patch.object(self.s, "pause", waiting):
            starting = asyncio.create_task(self.start(OTHER))
            await asyncio.wait_for(entered.wait(), 5)
            # The failed move is none under way. This Play is refused and ends nothing.
            serial = self.s.serial
            await asyncio.wait_for(self.refuse(dict(action="resume", output=NEST), 409, "restore"), 3)
            self.assertEqual(self.s.serial, serial)
            release.set()
            self.assertEqual((await starting).status, 200)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertTrue(await self.playing())

    def refused(self):
        unknown = "work-of:870970-basis:9999"
        return [(dict(action="seek", timelineId=self.s.timeline_id, output=NEST, position=7201), 400, "position"),
                (dict(action="timer", minutes=7), 400, "timer"),
                (dict(action="dance"), 400, "action"), ({}, 400, "action"),
                (dict(action="loan", id="nope", output=NEST), 400, "book"),
                (dict(action="loan", id=unknown, output=NEST), 409, "refresh"),
                (dict(action="preview", id=OTHER["id"], output=NEST), 409, "refresh"),
                (dict(action="restart", id=unknown, sample=False, output=NEST), 409, "refresh"),
                (dict(action="prepare", intent="loan", id="nope", output=NEST), 400, "book"),
                (dict(action="prepare", intent="preview", id=unknown, output=NEST), 409, "refresh"),
                (dict(action="prepare", intent="resume", output=NEST, pausedId="stale"), 409, "changed")]

    async def refuse(self, body, status, code):
        response = await self.s.play(body)
        self.assertEqual((response.status, json.loads(response.body)["error"]), (status, code))

    async def test_refused_request_leaves_monitoring_and_timer_untouched(self):
        await self.start()
        await self.s.play({"action":"timer","minutes":15})
        monitor = self.s.rescue
        other = dict(action="seek", timelineId=self.s.timeline_id, output=MINI, position=10), 409, "changed"
        for case in self.refused() + [other]:
            with self.subTest(body=case[0]):
                # Each case starts from an armed monitor, even after an earlier failure.
                monitor.arm(continuous=True)
                monitor.send.reset_mock()
                before = (monitor.key, monitor.revision, monitor.binding, monitor.playout,
                          self.s.serial, self.s.sleep_until, self.s.timeline_id, self.s.link.player)
                await self.refuse(*case)
                self.assertEqual((monitor.key, monitor.revision, monitor.binding, monitor.playout,
                                  self.s.serial, self.s.sleep_until, self.s.timeline_id,
                                  self.s.link.player), before)
                monitor.send.assert_not_called()
                self.assertTrue(monitor.tracking())
                self.assertNotEqual(monitor.display()[0], "unknown")
        self.assertTrue(await self.playing())
        self.assertEqual(await self.page.evaluate("played"), [0])
        # A request that is acted on still cancels first and arms again.
        key, serial = monitor.key, self.s.serial
        monitor.send.reset_mock()
        self.assertEqual((await self.seek(800)).status, 200)
        self.assertEqual(monitor.send.call_args_list[0].args, ("cancel", key))
        self.assertEqual(monitor.send.call_args_list[-1].args, ("arm", monitor.key, NEST))
        self.assertNotIn(monitor.key, (None, key))
        self.assertGreater(self.s.serial, serial)
        # Cancelling a held recovery releases its speaker, so this seek is honoured as before.
        monitor.held = True
        self.assertEqual((await self.seek(10, output=MINI)).status, 200)
        self.assertEqual(self.saved(), 10)
        self.assertFalse(await self.playing())

    async def test_unanswered_early_reading_does_not_hold_up_a_seek(self):
        import shelf
        await self.start()
        key, reads = self.s.rescue.key, []
        async def hung(page):
            reads.append(page)
            if len(reads) == 1:
                await asyncio.sleep(10)
            return await player_state(page)
        with patch.object(shelf, "player_state", hung):
            self.assertEqual((await asyncio.wait_for(self.seek(300), 3)).status, 200)
        self.assertEqual(self.saved(), 300)
        self.assertNotIn(self.s.rescue.key, (None, key))

    async def test_early_reading_of_a_tab_that_closed_decides_nothing(self):
        # No player is loaded, so this reading alone would refuse a sleep timer.
        type(self.remote).page = PropertyMock(side_effect=[self.page, BrowserError("closed")])
        self.assertIsNone(await self.s.refusal("timer", {"minutes": 15}))

    async def test_refused_request_keeps_a_waiting_ticket(self):
        # No player is loaded yet, so a sleep timer cannot be honoured.
        before = self.s.serial, self.s.rescue.revision
        await self.refuse(dict(action="timer", minutes=15), 409, "book")
        self.assertEqual((self.s.serial, self.s.rescue.revision), before)
        self.assertIsNone(self.s.sleep_until)
        await self.start()
        await self.move(55)
        ticket = json.loads((await self.s.play(dict(action="prepare", intent="resume", output=NEST))).body)["ticket"]
        waiting, serial = self.s.prepared, self.s.serial
        for case in self.refused():
            with self.subTest(body=case[0]):
                # Each case starts with the ticket in place, even after an earlier failure.
                self.s.prepared = waiting
                await self.refuse(*case)
                self.assertIs(self.s.prepared, waiting)
                self.assertEqual(self.s.serial, serial)
        self.assertFalse(waiting.expiry.cancelled())
        self.assertEqual((await self.s.play(dict(action="resume", ticket=ticket, output=NEST))).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0, 55])

    async def test_failed_seek_or_storage_does_not_replace_checkpoint(self):
        await self.start()
        await self.move(900)
        await self.s.checkpoint()
        async def unconfirmed(*args, **kwargs):
            await self.move(12)
            return False
        with patch("timeline.seek", side_effect=unconfirmed):
            self.assertEqual((await self.seek(50)).status, 409)
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 900)
        await self.start()
        with patch.object(self.marks, "save", return_value=False):
            self.assertEqual((await self.start(restart=True)).status, 409)
        self.assertFalse(await self.playing())
        await self.s.check_timer()
        self.assertEqual(self.saved(), 900)

    async def test_intervention_during_seek_never_restarts(self):
        seek = timeline.seek
        for event in ("paused", "away", "stop", "timer"):
            await self.start()
            count = await self.page.evaluate("played.length")
            entered = asyncio.Event()
            async def delay(*args, **kwargs):
                entered.set()
                return await seek(*args, **kwargs)
            with patch("timeline.seek", side_effect=delay):
                operation = asyncio.create_task(self.seek(64))
                await asyncio.wait_for(entered.wait(), 3)
                if event == "timer":
                    self.s.sleep_until = time.time() + .05
                elif event == "stop":
                    await self.s.play({"action":"stop"})
                else:
                    await self.event("playing",event)
                self.assertEqual((await operation).status, 200)
            self.assertFalse(await self.playing(), event)
            self.assertEqual(await self.page.evaluate("played.length"), count)
            await self.s.check_timer()
            self.assertEqual(self.saved(),64)

    async def test_stop_during_restart_is_no_restore_error_and_keeps_bookmark(self):
        seek = timeline.seek
        await self.start()
        await self.move(610)
        await self.s.play({"action":"stop"})
        entered = asyncio.Event()
        async def delay(*args, **kwargs):
            entered.set()
            return await seek(*args, **kwargs)
        with patch("timeline.seek", side_effect=delay):
            operation = asyncio.create_task(self.start(restart=True))
            await asyncio.wait_for(entered.wait(), 3)
            await self.s.play({"action":"stop"})
            self.assertEqual(json.loads((await operation).body), {"error":"changed"})
        self.assertFalse(self.s.restore_error)
        self.assertFalse(await self.playing())
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 610)
        # The abandoned move to zero is no new place in the book.
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0, 605])
        self.assertEqual(self.saved(), 610)

    async def test_abandoned_restart_near_the_end_is_not_a_finished_book(self):
        seek = timeline.seek
        await self.start()
        await self.move(7195)
        await self.s.play({"action":"stop"})
        self.assertEqual(self.saved(), 7195)
        entered = asyncio.Event()
        async def delay(*args, **kwargs):
            entered.set()
            return await seek(*args, **kwargs)
        with patch("timeline.seek", side_effect=delay):
            operation = asyncio.create_task(self.start(restart=True))
            await asyncio.wait_for(entered.wait(), 3)
            await self.s.play({"action":"stop"})
            self.assertEqual(json.loads((await operation).body), {"error":"changed"})
        # GO! sits at zero beside a place six seconds from the end. That is
        # neither a finished book nor a reason to start over.
        state = await player_state(self.page)
        self.assertEqual(state["position"], 0)
        self.assertFalse(self.s.at_end(state))
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [0, 7190])
        self.assertEqual(self.saved(), 7195)

    async def test_offline_phone_physical_pause_resume_and_stop(self):
        self.assertEqual((await self.start()).status, 200)
        await self.move(3610.25)
        await self.s.check_timer()
        self.assertEqual(self.saved(), 3610.25)
        await self.move(3611.25)
        await self.s.check_timer()
        self.assertEqual(self.saved(), 3610.25)
        self.s.last_write -= 5
        await self.s.check_timer()
        self.assertEqual(self.saved(), 3611.25)
        await self.event("playing", "paused", MINI)
        await self.event("playing", "paused", age=500)
        self.assertTrue(await self.playing())
        await self.move(3612.5)
        await self.event("playing", "paused")
        self.assertEqual(self.saved(), 3612.5)
        self.assertFalse(await self.playing())
        await self.event("snapshot", "playing")
        await self.event("paused", "playing", MINI)
        self.assertFalse(await self.playing())
        await self.event("paused", "playing")
        self.assertEqual(await self.page.evaluate("played"), [0,3612.5])
        await self.s.play({"action":"pause"})
        await self.event("playing", "paused")
        self.s.paused_at -= 4 * 86400
        await self.event("paused", "buffering")
        await self.event("buffering", "playing")
        self.assertEqual(await self.page.evaluate("played"), [0,3612.5,3607.5])
        await self.s.play({"action":"stop"})
        await self.event("playing", "paused")
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 3612.5)

    async def test_restart_days_later_multiple_editions_and_failed_restore(self):
        await self.start()
        await self.move(503.625)
        with patch("bookmarks.time.time", return_value=time.time()-6*86400):
            await self.s.play({"action":"stop"})
        await self.browser.close()
        self.browser = await self.pw.firefox.launch(headless=True, firefox_user_prefs={"media.volume_scale":"0.0"})
        self.addAsyncCleanup(self.browser.close)
        await self.fresh()
        self.assertEqual(self.s.points()[BOOK["id"]]["position"],503.625)
        await self.event("paused", "playing")
        self.assertFalse(self.s.current)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [498.625])
        await self.s.play({"action":"stop"})
        self.assertEqual(self.saved(),503.625)
        await self.start(OTHER)
        self.assertEqual(await self.page.evaluate("played"), [0])
        await self.move(262.333)
        self.s.cache[BOOK["id"]]["edition"] = "870970-basis:1111"
        await self.start()
        self.assertEqual(self.marks.load(OTHER["id"], OTHER_EDITION)["position"],262.333)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.s.cache[BOOK["id"]]["edition"] = EDITION
        response = await self.start(duration=2500)
        self.assertEqual(json.loads(response.body)["error"], "restore")
        self.assertTrue(self.s.restore_error)
        self.assertFalse(await self.playing())
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertEqual(self.saved(),503.625)

    async def test_timer_disconnect_and_late_resume(self):
        await self.start()
        await self.move(104.25)
        await self.s.play({"action":"timer","minutes":15})
        await self.event("playing", "paused")
        self.s.sleep_until = time.time() - 3
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.sleep_until)
        await self.start()
        await self.event("playing", "away")
        await self.event("away", "playing")
        # No Cast error follows the loss. Let the recovery hold finish.
        await asyncio.wait_for(self.s.rescue.task, 4)
        self.assertFalse(await self.playing())
        await self.start()
        self.s.link.confirmed -= 60
        await self.s.check_timer()
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(),104.25)

    async def test_speaker_reports_and_playback_share_one_channel(self):
        await self.start()
        await self.move(987)
        left, right = socket.socketpair(type=socket.SOCK_DGRAM)
        browser, observer = Channel(left.detach()), Channel(right.detach())
        self.addCleanup(observer.socket.close)
        reports = Reports(observer.send)
        pacing = Mock()
        task = asyncio.create_task(listen(browser, self.s, pacing))
        try:
            for packet in (b"bad", b"{}", b"x"*(MAX_PACKET+1)):
                observer.socket.send(packet)
            reports.send(NEST, "playing", "paused", time.time())
            async with asyncio.timeout(4):
                while not self.s.link.held:
                    await asyncio.sleep(.025)
            self.assertFalse(await self.playing())
            self.assertEqual(self.saved(), 987)
            reports.send(NEST, "paused", "playing", time.time())
            async with asyncio.timeout(4):
                while not await self.playing():
                    await asyncio.sleep(.025)
            pacing.send.assert_not_called()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_delayed_reconnect_cannot_outlive_a_newer_command_or_expiry(self):
        await self.start()
        await self.move(55)
        for reason in ("stop", "pause", "expiry", "away", "replaced", "superseded"):
            with self.subTest(reason=reason):
                request = dict(action="prepare", intent="resume", output=NEST)
                self.s.sleep_until = time.time() + 60
                ticket = json.loads((await self.s.play(request)).body)["ticket"]
                if reason == "expiry":
                    self.s.sleep_until = time.time()-1
                    await self.s.check_timer()
                elif reason in ("stop", "pause"):
                    await self.s.play({"action":reason})
                elif reason == "superseded":
                    await self.s.play(request)
                else:
                    if reason == "replaced":
                        await self.event("away","playing")
                    await self.event("playing","away")
                response = await self.s.play(dict(action="resume", ticket=ticket, output=NEST))
                self.assertEqual(response.status, 409)
                self.assertEqual(await self.page.evaluate("played"), [0])
                self.assertEqual(self.saved(), 55)

    async def test_prepare_and_tap_while_waiting_for_new_loan(self):
        await self.start()
        await self.move(55)
        await self.event("playing", "paused")
        await self.s.play({"action":"prepare","intent":"resume","output":NEST})
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(),55)
        opened = asyncio.Event()
        release = asyncio.Event()
        async def open_book(page, *args, **kwargs):
            opened.set()
            await release.wait()
            await page.goto("about:blank")
            await page.set_content(PLAYER)
        async def send(receive):
            # One now-irrelevant event arrives just before the new book
            # takes the browser lock. A subsequent Pause must bypass it.
            async with self.remote.lock:
                start = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
                await asyncio.sleep(0)
                receive("speaker", NEST, dict(player=NEST, before="away", state="playing", at=time.time()))
                await asyncio.sleep(0)
            await asyncio.wait_for(opened.wait(), 2)
            receive("speaker", NEST, dict(player=NEST, before="playing", state="paused", at=time.time()))
            self.assertTrue(self.s.pending.held)
            release.set()
            self.assertEqual((await start).status, 200)

        with patch("loans.open_loan", side_effect=open_book):
            await listen(Mock(read=send), self.s, Mock())
        self.assertFalse(await self.playing())
        self.assertEqual(await self.page.evaluate("played"), [])
        await self.event("paused","playing")
        self.assertTrue(await self.playing())
        self.assertEqual(self.saved(),55)

    async def test_long_pause_reopens_loan_and_uses_updated_position(self):
        await self.start()
        await self.move(89)
        await self.s.play({"action":"pause"})
        await self.move(212.25)
        await self.s.check_timer()
        self.assertEqual(self.saved(),212.25)
        self.s.paused_at -= 3 * 86400
        self.s.need_pause = True
        self.assertEqual((await self.start()).status,200)
        self.assertEqual(await self.page.evaluate("played"), [207.25])
        await self.s.check_timer()
        self.assertTrue(await self.playing())

    async def test_failed_read_cannot_clobber_good_bookmark(self):
        self.marks.save(BOOK["id"], EDITION, {"position": 137, "duration": 7200})
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            response = await self.start()
            self.assertEqual(json.loads(response.body)["error"], "restore")
            self.assertFalse(await self.playing())
        finally:
            connection.close()
        await self.s.check_timer()
        self.assertEqual(self.saved(), 137)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.page.evaluate("played"), [132])

    async def test_pausing_during_replayed_context_keeps_original_point(self):
        self.marks.save(BOOK["id"], EDITION, {"position": 27.52, "duration": 7200})
        await self.start()
        await self.move(25.32)
        await self.event("playing", "paused")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 27.52)
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 27.52)
        await self.event("paused", "playing")
        await self.move(28.1)
        await self.s.play({"action":"stop"})
        self.assertEqual(self.saved(), 28.1)

    async def test_transient_zero_and_finished_recording(self):
        await self.start()
        await self.move(300)
        await self.s.check_timer()
        await self.move(0)
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 300)
        await self.move(7199)
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 7199)
        await self.move(0)
        await self.s.play({"action":"pause"})
        self.assertIsNone(self.marks.load(BOOK["id"], EDITION))

    async def test_account_navigation_and_tab_closure_do_not_change_saved_book(self):
        await self.start()
        await self.move(109)
        await self.s.play({"action":"pause"})
        await self.page.goto("about:blank#other")
        await self.page.set_content(PLAYER)
        await self.move(222)
        response = await self.s.play({"action":"resume", "output":NEST})
        self.assertEqual(json.loads(response.body)["error"], "refresh")
        await self.s.checkpoint()
        await self.page.close()
        await self.event("playing", "paused")
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 109)

    async def test_new_buffering_stream_cannot_resume_paused_book(self):
        await self.start()
        await self.event("playing", "paused")
        await self.event("away", "buffering")
        await self.event("buffering", "playing")
        self.assertFalse(await self.playing())
        await self.event("away", "playing")
        self.assertIsNone(self.s.link.player)

    async def test_preview_not_saved_or_restored(self):
        self.marks.save(BOOK["id"], EDITION, {"position":105, "duration":7200})
        await self.page.set_content(PLAYER)
        self.s.bound_page = self.page
        self.s.bound_url = self.page.url
        self.s.current = {**BOOK,"sample": True}
        await self.s.play({"action":"resume", "output":MINI})
        await self.move(20)
        await self.s.check_timer()
        await self.s.play({"action":"pause"})
        self.assertEqual(self.saved(),105)
        self.assertIsNone(self.s.mark_key())


if __name__ == "__main__":
    unittest.main()
