"""Private, offline end-to-end handoff between the observer, app, GO!'s player in Firefox and SQLite."""
import asyncio
from dataclasses import replace
import json
import socket
import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import Error as BrowserError

from player import BOOK, LOAN, MINI, NEST, OTHER, OTHER_LOAN, PROFILES, PlayerFixture, player_state, until
from channel import Channel, MAX_PACKET
from main import listen
from speaker_sync import Reports
import timeline


class ParallelPlayback(PlayerFixture):
    async def test_two_loans_pause_bookmark_and_sleep_independently(self):
        a = self.s
        other = await self.new_remote(replace(PROFILES[0], id=2, name="Max",
                                              source="vban_receiver--Second://audio_source/main"))
        b = other.shelf
        results = await asyncio.gather(a.play(dict(action="loan", id=BOOK["id"], output=NEST)),
                                       b.play(dict(action="loan", id=OTHER["id"], output=MINI)))
        self.assertEqual([r.status for r in results], [200, 200])
        self.assertEqual((a.link.player, b.link.player), (NEST, MINI))
        self.assertEqual((a.current["id"], b.current["id"]), (BOOK["id"], OTHER["id"]))
        await self.move(410)
        await self.move(120, b.page)
        await a.play(dict(action="timer", output=NEST, minutes=15))
        deadline = a.sleep_until
        await b.play(dict(action="timer", output=MINI, minutes=30))
        pause = dict(player=MINI, before="playing", state="paused", at=time.time())
        self.assertFalse(a.capture_speaker(pause))
        self.assertTrue(b.capture_speaker(pause))
        await b.speaker_event(pause)
        self.assertTrue(await self.playing())
        self.assertFalse(await self.playing(b))
        self.assertEqual(b.marks.load(OTHER)["position"], 120)
        self.assertFalse(a.marks.load(OTHER))
        await self.event("paused", "playing", MINI, shelf=b)
        self.assertTrue(await self.playing(b))
        self.assertEqual(a.sleep_until, deadline)
        a.sleep_until = time.time() - 1
        await a.check_timer()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 410)
        self.assertTrue(await self.playing(b))
        self.assertEqual(b.link.player, MINI)
        self.assertGreater(b.sleep_until, deadline)
        await b.play(dict(action="stop", output=MINI))

        # A can continue on the Mini that B just released.
        result = await a.play(dict(action="resume", output=MINI))
        self.assertEqual(result.status, 200)
        self.assertEqual((a.link.player, b.link.player), (MINI, None))
        self.assertTrue(await self.playing())
        self.assertFalse(await self.playing(b))
        self.assertEqual(a.current["id"], BOOK["id"])
        self.assertEqual(b.current["id"], OTHER["id"])


class Playback(PlayerFixture):
    async def test_restart_explicit_zero_survives_reopen(self):
        self.marks.save(BOOK, {"position": 3642, "duration": 7200})
        self.assertEqual((await self.start(restart=True)).status, 200)
        self.assertEqual(await self.played(), [0])
        self.assertEqual(self.saved(), 0)
        await self.s.play({"action":"stop"})
        await self.fresh()
        await self.start()
        self.assertEqual(await self.played(), [0])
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
        self.assertEqual(await self.played(), [0,0,0,0])

    async def test_seek_preserves_transport_and_timer(self):
        await self.start()
        await self.s.play({"action":"timer","minutes":15})
        deadline = self.s.sleep_until
        self.assertEqual((await self.seek(4123)).status, 200)
        self.assertEqual(self.saved(), 4123)
        self.assertEqual(await self.played(), [0,4123])
        await self.event("playing","paused")
        self.assertEqual((await self.seek(222)).status, 200)
        self.assertEqual(self.saved(), 222)
        self.assertFalse(await self.playing())
        self.assertEqual(self.s.sleep_until, deadline)
        await self.event("paused","playing")
        self.assertEqual(await self.played(), [0,4123,222])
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
                    # The open fails only after the previous book has left the player.
                    if case == "session":
                        self.go.answers["checkoutId="] = 409
                    else:
                        self.go.down = ("/read?", "checkoutId=")
                    limit = 3000 if case == "session" else 300  # Only the first gets an answer.
                    with patch.multiple("browser", QUICK_MS=limit, PLAYER_MS=limit):
                        response = await self.s.play({"action":"loan", "id":OTHER["id"], "output":NEST})
                    self.assertEqual(response.status, 409 if case == "session" else 503)
                    self.go.answers, self.go.down = {}, ()
                    # It stays on the shelf, paused at its place.
                    self.assertEqual((self.s.current["id"], self.s.resting), (BOOK["id"], True))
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
        opened = self.go.opened
        self.s.sleep_until = time.time() - 1
        self.assertEqual(json.loads((await self.start(OTHER)).body)["error"], "changed")
        self.assertEqual(self.go.opened, opened)
        await self.s.check_timer()
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.sleep_until)
        # Spent while the next book opens: that book never starts.
        await self.start()
        await self.s.play({"action":"timer","minutes":15})
        self.hold()
        self.s.sleep_until = time.time() + 1
        response = await asyncio.wait_for(self.start(OTHER), 3)
        self.assertEqual(json.loads(response.body)["error"], "changed")
        self.assertEqual(self.go.opened[-1], OTHER_LOAN)
        self.release()
        await self.s.check_timer()
        await asyncio.gather(*self.s.chores)
        self.assertEqual(await self.page.locator("wdb-player-bar").count(), 0)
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
        self.s.loan = self.s.last_point = None
        self.assertEqual((await self.seek(15)).status, 200)
        self.assertEqual((await self.s.play({"action":"restart","id":BOOK["id"],
                                            "sample":True,"output":NEST})).status, 200)
        self.assertEqual(await self.played(), [0,15,0])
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
        self.assertEqual(await self.played(), [0])
        self.assertTrue(await self.playing())

    async def test_resume_during_a_samples_restart_ends_the_restart(self):
        await self.start()
        self.s.current = {**BOOK, "sample": True}
        self.s.suggestions[BOOK["id"]] = BOOK
        self.s.loan = self.s.last_point = None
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
        self.s.loan = self.s.last_point = None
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
        self.assertEqual(await self.played(), [0])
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

    async def test_a_firefox_that_is_busy_as_the_story_begins_only_delays_the_answer(self):
        await self.remote.wake().ready()
        await self.busy(2.7, 1.2, 1.2, press=True)
        self.assertEqual((await self.start()).status, 200)
        self.assertTrue(await self.playing())

    async def test_a_press_on_play_waits_for_a_busy_firefox(self):
        import shelf
        play = shelf.play_if_current

        async def late(*args):
            await self.busy(1)
            await play(*args)
        with patch("shelf.play_if_current", late):
            self.assertEqual((await self.start()).status, 200)
            self.assertTrue(await self.playing())
            self.assertEqual((await self.seek(300)).status, 200)
        self.assertTrue(await self.playing())
        await self.s.pause(self.page)
        await self.busy(3.2)
        await self.s.ensure_playing(self.page, AsyncMock())
        self.assertEqual(await self.played(), [0, 300, 300])

    async def test_a_press_on_play_that_comes_late_is_not_made_after_a_stop(self):
        import shelf
        play = shelf.play_if_current

        async def late(*args):
            # A Stop can also come just after the press. Then it is taken back.
            await self.busy(1, press=pressed)
            stopping.append(asyncio.create_task(self.play("stop", output=NEST)))
            await play(*args)
        for pressed in (False, True):
            with self.subTest(pressed=pressed):
                await self.fresh()
                stopping = []
                with patch("shelf.play_if_current", late):
                    ticket = (await self.play("prepare", intent="loan", id=BOOK["id"], output=NEST))[1]["ticket"]
                    await self.refuse(dict(action="loan", id=BOOK["id"], output=NEST, ticket=ticket), 409, "changed")
                self.assertEqual((await stopping[0])[0], 200)
                self.assertEqual(len(await self.played()), pressed)
                self.assertFalse(await self.playing())
                self.assertIsNone(self.s.link.player)

    async def test_a_pause_at_the_speaker_during_a_slow_move_is_no_failure(self):
        import shelf
        play = shelf.play_if_current

        async def late(*args):
            await self.busy(1, press=pressed)
            asyncio.get_running_loop().call_later(.3, self.s.capture_speaker, dict(
                player=NEST, before="playing", state="paused", at=time.time()))
            await play(*args)
        await self.start()
        for pressed in (False, True):
            with self.subTest(pressed=pressed):
                with patch("shelf.play_if_current", late):
                    self.assertEqual((await self.seek(300)).status, 200)
                self.assertEqual(len(await self.played()), 1 + 2 * pressed)
                self.assertFalse(await self.playing())
                # The speaker still has the story.
                await self.s.check_timer()
                await self.event("paused", "playing")
                self.assertTrue(await self.playing())

    async def test_a_press_on_pause_waits_for_a_busy_firefox(self):
        await self.start()
        await self.move(300)
        await self.busy(.2, 2.7)
        self.assertEqual((await self.play("pause", output=NEST))[0], 200)
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 300)

    async def late(self, *states):
        """Reports from the speaker that Firefox has had no time for until now."""
        now = time.time()
        reports = [dict(player=NEST, before=before, state=state, at=now - 12 + number)
                   for number, (before, state) in enumerate(states)]
        self.s.link.last = now - 60
        for report in reports:
            self.assertTrue(self.s.capture_speaker(report))
        for report in reports:
            await self.s.speaker_event(report)

    async def behind(self, work, waits=0):
        """Pause at the speaker while Firefox is busy with something else."""
        await self.busy(.5)
        working = asyncio.create_task(work)
        await until(self.remote.lock.locked)
        pause = dict(player=NEST, before="playing", state="paused", at=time.time())
        self.assertTrue(self.s.capture_speaker(pause))
        await working
        with patch("speaker_sync.time", Mock(time=lambda: time.time() + waits, monotonic=time.monotonic)):
            await self.s.speaker_event(pause)
        self.assertFalse(await self.playing())

    async def test_a_pause_at_the_speaker_counts_however_long_it_waits_for_firefox(self):
        await self.start()
        await self.behind(self.s.check_timer(), waits=12)
        self.assertTrue(self.s.link.held)

    async def test_a_pause_at_the_speaker_ends_a_play_that_waits_for_firefox(self):
        await self.start()
        await self.event("playing", "paused")
        await self.behind(self.event("paused", "playing"))
        self.assertEqual(await self.played(), [0])
        # The speaker still has the story, and its next Play goes on with it.
        await self.s.check_timer()
        await self.event("paused", "playing")
        self.assertEqual(len(await self.played()), 2)
        self.assertTrue(await self.playing())

    async def test_the_last_tap_at_the_speaker_counts_after_a_freeze(self):
        # Pause comes while Firefox is busy, and Play again just then or soon after.
        for again in (.1, .45, 1.2):
            with self.subTest(again=again):
                await self.fresh()
                await self.start()
                report, handled = self.relay()
                report("playing", "paused")
                await handled()
                await self.busy(.3)
                report("paused", "playing")
                await asyncio.sleep(.05)
                report("playing", "paused")
                await asyncio.sleep(again)
                report("paused", "playing")
                await handled()
                await self.s.check_timer()
                self.assertTrue(await self.playing())
                self.assertEqual((self.s.link.player, self.s.link.held, self.s.sync_error), (NEST, False, False))

    async def test_commands_after_a_play_at_the_speaker_take_their_turn(self):
        for command, playing in ((dict(action="timer", minutes=15), True), (dict(action="seek", position=300), True),
                                 (dict(action="pause"), False), (dict(action="stop"), False)):
            with self.subTest(command["action"]):
                await self.fresh()
                await self.start()
                report, handled = self.relay()
                report("playing", "paused")
                await handled()
                await self.busy(.5)
                report("paused", "playing")
                await until(self.remote.lock.locked)
                if command["action"] == "seek":
                    command["timelineId"] = self.s.timeline_id
                self.assertEqual((await self.play(**command, output=NEST))[0], 200)
                await handled()
                await self.s.check_timer()
                self.assertEqual(await self.playing(), playing)
                self.assertEqual(self.s.link.player, NEST if command["action"] != "stop" else None)
                self.assertFalse(self.s.sync_error)

    async def test_the_last_tap_at_the_speaker_counts_behind_a_move(self):
        seek = timeline.seek
        for state, *then in (("paused",), ("away",), ("paused", "playing"), ("paused", "buffering", "playing")):
            with self.subTest([state, *then]):
                await self.fresh()
                await self.start()
                report, handled = self.relay()

                async def meanwhile(*args, **kwargs):
                    for change in zip([state, *then], then):
                        report(*change)
                    return await seek(*args, **kwargs)
                with patch("timeline.seek", meanwhile):
                    async with self.remote.lock:  # Something else is under way.
                        moving = asyncio.create_task(self.seek(300))
                        await until(lambda: self.s.latest["action"] == "seek")
                        report("playing", state)
                    self.assertEqual((await moving).status, 200)
                await handled()
                if state == "away":
                    await until(lambda: self.s.paused_at)
                self.assertEqual(await self.playing(), bool(then))
                self.assertEqual(self.s.link.player, NEST if state == "paused" else None)
                self.assertEqual(self.s.link.held, state == "paused" and not then)

    async def test_play_at_the_speaker_during_a_move_goes_on_from_there(self):
        await self.start()
        report, handled = self.relay()
        report("playing", "paused")
        await handled()
        await self.busy(.4)
        moving = asyncio.create_task(self.seek(300))
        await until(lambda: self.s.pending)
        report("paused", "playing")
        self.assertEqual((await moving).status, 200)
        await handled()
        self.assertEqual(await self.played(), [0, 300])
        self.assertTrue(await self.playing())

    async def test_play_at_the_speaker_just_after_pause_on_the_phone_counts(self):
        for snapshot in (False, True):
            with self.subTest(snapshot=snapshot):
                await self.fresh()
                await self.start()
                report, handled = self.relay()
                self.assertEqual((await self.play("pause", output=NEST))[0], 200)
                # The phone now pauses the speaker too. All the reports can be in line at once.
                report("playing", "paused")
                report("paused", "playing")
                if snapshot:
                    report("snapshot", "playing")
                await handled()
                self.assertTrue(await self.playing())
                self.assertFalse(self.s.link.held)

    async def test_a_failed_pause_is_not_made_up_for_after_the_next_play(self):
        await self.start()
        await self.event("playing", "paused")
        with patch("shelf.press_pause", side_effect=BrowserError("no answer")):
            await self.refuse(dict(action="pause", output=NEST), 503, "player")
        await self.event("paused", "playing")
        await self.s.check_timer()
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.link.player, NEST)

    async def test_a_failed_rewind_is_a_failure_also_if_the_speaker_has_paused(self):
        await self.start()
        await self.event("playing", "paused")
        self.s.paused_at -= 90
        report, handled = self.relay()

        async def seek(*_, **__):
            report("playing", "paused")
            return False
        with patch("timeline.seek", seek):
            report("paused", "playing")
            await handled()
        self.assertTrue(self.s.restore_error)
        self.assertIsNone(self.s.link.player)
        await self.s.check_timer()
        self.assertTrue(self.s.sync_error)

    async def test_only_the_latest_of_the_late_reports_can_pause_the_story(self):
        await self.start()
        await self.late(("playing", "paused"), ("paused", "buffering"), ("buffering", "playing"))
        self.assertTrue(await self.playing())
        await self.late(("playing", "paused"), ("snapshot", "paused"))
        self.assertFalse(await self.playing())
        self.assertTrue(self.s.link.held)
        # It can never start one.
        await self.late(("paused", "playing"))
        self.assertFalse(await self.playing())
        await self.event("paused", "playing")
        await self.late(("playing", "away"))
        await until(lambda: self.s.paused_at)
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.link.player)

    async def test_a_sample_does_not_start_once_its_ticket_has_run_out(self):
        self.lend_sample()
        self.assertEqual((await self.play("preview", id=BOOK["id"], output=NEST))[0], 200)
        await self.play("pause", output=NEST)
        ticket = (await self.play("prepare", intent="resume", output=NEST))[1]["ticket"]
        await self.busy(.8)
        self.s.prepared.expires = time.monotonic() + .4
        await self.refuse(dict(action="resume", output=NEST, ticket=ticket), 409, "changed")
        self.assertEqual(await self.played(), [0])
        self.assertEqual((await self.play("resume", output=NEST))[0], 200)
        self.assertTrue(await self.playing())

    async def test_early_reading_of_a_player_that_has_gone_decides_nothing(self):
        # Another book takes over meanwhile. Alone, this reading would refuse a sleep timer.
        async def reading(page):
            self.s.page = timeline.Rest(5, 10)
            return {"loaded": False, "playing": False}
        with patch("shelf.player_state", reading):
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
        self.assertEqual(await self.played(), [0, 55])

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
        self.assertEqual(await self.played(), [0, 605])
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
        self.assertEqual(await self.played(), [0, 7190])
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
        self.assertEqual(await self.played(), [0,3612.5])
        await self.s.play({"action":"pause"})
        await self.event("playing", "paused")
        self.s.paused_at -= 4 * 86400
        await self.event("paused", "buffering")
        await self.event("buffering", "playing")
        self.assertEqual(await self.played(), [0,3612.5,3607.5])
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
        await self.close()
        self.firefox = await self.new_firefox()
        self.addAsyncCleanup(self.firefox.close)
        await self.fresh()
        self.assertEqual(self.s.points()[BOOK["id"]]["position"],503.625)
        await self.event("paused", "playing")
        self.assertFalse(self.s.current)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(await self.played(), [498.625])
        await self.s.play({"action":"stop"})
        self.assertEqual(self.saved(),503.625)
        await self.start(OTHER)
        self.assertEqual(await self.played(), [0])
        await self.move(262.333)
        borrowed = self.s.cache[BOOK["id"]]
        # The same book in another recording has a place of its own.
        self.s.cache[BOOK["id"]] = dict(borrowed, edition="870970-basis:1111", isbn="9780000001111", loan="loan-1111")
        self.go.recordings["loan-1111"] = dict(seconds=7200, start=0, wait=0)
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(self.marks.load(OTHER)["position"],262.333)
        self.assertEqual(await self.played(), [0])
        self.s.cache[BOOK["id"]] = borrowed
        response = await self.start(duration=2500)
        self.assertEqual(json.loads(response.body)["error"], "restore")
        self.assertFalse(await self.playing())
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertEqual(self.saved(),503.625)

    async def test_a_book_that_the_catalogue_loses_keeps_its_place(self):
        works = self.go.works

        async def shelf(works):
            self.go.works = works
            self.catalogue.editions.clear()
            await self.s.library(force=True)
            return next(book for book in self.s.cache.values() if book["loan"] == LOAN)

        self.assertEqual((await self.start()).status, 200)
        await self.move(610)
        await self.s.play({"action": "stop"})
        book = await shelf([])
        self.assertNotEqual(book["id"], BOOK["id"])
        self.assertEqual(self.s.points()[book["id"]]["position"], 610)
        self.assertEqual((await self.start(book)).status, 200)
        self.assertEqual(await self.played(), [605])
        await self.move(900)
        await self.s.play({"action": "stop"})
        book = await shelf(works)
        self.assertEqual((book["id"], self.s.points()[book["id"]]["position"]), (BOOK["id"], 900))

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
        pace = Mock()
        task = asyncio.create_task(listen(browser, self.s, pace))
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
            pace.assert_not_called()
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
                self.assertEqual(await self.played(), [0])
                self.assertEqual(self.saved(), 55)

    async def test_prepare_and_tap_while_waiting_for_new_loan(self):
        await self.start()
        await self.move(55)
        await self.event("playing", "paused")
        await self.s.play({"action":"prepare","intent":"resume","output":NEST})
        await self.event("paused", "playing")
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(),55)
        self.hold()

        async def send(receive):
            # One now-irrelevant event arrives just before the new book
            # takes the browser lock. A subsequent Pause must bypass it.
            async with self.remote.lock:
                start = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
                await asyncio.sleep(0)
                receive("speaker", NEST, dict(player=NEST, before="away", state="playing", at=time.time()))
                await asyncio.sleep(0)
            await self.asked(2)
            receive("speaker", NEST, dict(player=NEST, before="playing", state="paused", at=time.time()))
            self.assertTrue(self.s.pending.held)
            self.release()
            self.assertEqual((await start).status, 200)

        await listen(Mock(read=send), self.s, Mock())
        self.assertFalse(await self.playing())
        self.assertEqual(await self.played(), [])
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
        self.assertEqual(await self.played(), [207.25])
        await self.s.check_timer()
        self.assertTrue(await self.playing())

    async def test_failed_read_cannot_clobber_good_bookmark(self):
        self.marks.save(BOOK, {"position": 137, "duration": 7200})
        connection = sqlite3.connect(self.s.profile.home / "bookmarks.sqlite3")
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
        self.assertEqual(await self.played(), [132])

    async def test_pausing_during_replayed_context_keeps_original_point(self):
        self.marks.save(BOOK, {"position": 27.52, "duration": 7200})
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
        self.assertIsNone(self.marks.load(BOOK))

    async def test_go_leaving_its_page_and_tab_closure_do_not_change_saved_book(self):
        await self.start()
        await self.move(109)
        await self.s.play({"action":"pause"})
        # GO! can send its page elsewhere, for instance when a login has ended.
        await self.page.goto(f"https://www.go.example.dk/work/{BOOK['id']}")
        await self.page.evaluate("mount({seconds: 7200, start: 222})")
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
        self.marks.save(BOOK, {"position":105, "duration":7200})
        self.lend_sample()
        self.assertEqual((await self.s.play({"action":"preview", "id":BOOK["id"], "output":MINI})).status, 200)
        self.assertEqual((await self.played(), self.go.opened), ([0], []))
        await self.move(20)
        await self.s.check_timer()
        await self.s.play({"action":"pause"})
        self.assertEqual(self.saved(),105)
        self.assertIsNone(self.s.loan)


if __name__ == "__main__":
    unittest.main()
