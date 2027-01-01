"""Real shelves with GO!'s player in Firefox, and an offline Cast observer."""
import asyncio
from dataclasses import replace
import json
import time
import unittest
from unittest.mock import Mock, patch

from playwright.async_api import Error as BrowserError

from player import (BOOK, GuardedFixture, LOAN, MINI, NEST, OTHER, OTHER_LOAN, PROFILES, THIRD, THIRD_LOAN,
                    player_state, until)
from browser import Tab
from errors import ShelfError
from shelf import press_pause


class QueueFlow(GuardedFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.go.lend(THIRD)
        await self.s.library(force=True)
        await self.start()
        self.deadline = self.s.sleep_until = time.time() + 180
        await self.move(610)
        await self.s.check_timer()

    async def edit(self, action="add", book=OTHER, status=200, **extra):
        data = dict(action=action, id=book["id"], timelineId=self.s.timeline_id,
                    version=self.s.queue.version)
        response = await self.s.edit_queue({**data, **extra})
        self.assertEqual(response.status, status)
        self.assertNotIn("edition", response.text)
        return json.loads(response.body)

    async def finish(self, end=7200):
        await self.move(7199)
        await self.s.check_timer()
        await self.page.evaluate("toggle.click()")
        await self.move(end)

    async def test_edits_never_touch_the_stream_or_its_guard(self):
        key = self.s.rescue.key
        await self.edit(book=BOOK, status=409)
        self.assertEqual(await self.edit(id="unknown", status=409), {"error": "refresh"})
        await self.edit(timelineId="stale", status=409)
        await self.edit()
        await self.edit(status=409)
        await self.edit(book=THIRD)
        await self.edit("remove", version=1, status=409)
        await self.edit("remove", timelineId="older", status=409)
        for target in [None, -1, 0, 2, True, 1.0, "1"]:
            await self.edit("move", target=target, status=409)
        moved = await self.edit("move", THIRD, target=0)
        self.assertEqual(moved["queueVersion"], 3)
        self.assertEqual([b["id"] for b in moved["queue"]], [THIRD["id"], OTHER["id"]])
        await self.edit("move", THIRD, target=1, version=2, status=409)
        await self.edit("move", THIRD, target=1, timelineId="older", status=409)
        await self.edit("move", THIRD, target=1)
        await self.edit("remove")
        data = await self.status()
        self.assertEqual(data["queue"], [dict(id=THIRD["id"], title=THIRD["title"])])
        self.assertTrue(data["canQueue"])
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.rescue.key, key)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.link.calls)
        self.assertEqual(self.go.opened, [LOAN])
        self.s.clear_library()
        self.assertFalse(self.s.queue.items)

    async def test_two_natural_endings_without_a_phone_preserve_stream_timer_and_position(self):
        self.marks.save(OTHER, dict(position=151, duration=7200))
        await self.edit(book=THIRD)
        await self.edit()
        await self.edit("move", target=0)
        for book, end, position in [(OTHER, 7200, 146), (THIRD, 0, 0)]:
            old_key, old_timeline = self.s.rescue.key, self.s.timeline_id
            await self.finish(end)
            await self.s.check_timer()
            self.assertEqual(await self.played(), [position])
            self.assertEqual(self.s.current["id"], book["id"])
            self.assertEqual(self.s.sleep_until, self.deadline)
            self.assertEqual(self.s.link.player, NEST)
            self.assertNotEqual(self.s.timeline_id, old_timeline)
            self.assertNotEqual(self.s.rescue.key, old_key)
            self.assertTrue(self.s.rescue.tracking())
            self.assertTrue(self.g.matches(self.s.rescue.key, "playing"))
            self.assertIsNone(self.marks.load(BOOK))
            self.assertFalse(self.link.calls)
        await self.finish()
        await self.s.check_timer()
        self.assertTrue(self.s.completed)
        self.assertIsNone(self.s.sleep_until)
        self.assertFalse(self.s.queue.items)
        # The same page has opened every book.
        self.assertEqual((self.go.opened, self.go.count("/read?")), ([LOAN, OTHER_LOAN, THIRD_LOAN], 1))

    async def test_pause_keeps_queue_play_now_bypasses_it_and_stop_clears(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.s.play(dict(action="pause"))
        await self.s.check_timer()
        self.assertEqual(len(self.s.queue.items), 2)
        self.assertEqual(self.go.opened, [LOAN])
        await self.start(THIRD)
        self.assertEqual(self.s.current["id"], THIRD["id"])
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        self.assertEqual(self.s.sleep_until, self.deadline)
        await self.s.play(dict(action="stop"))
        self.assertFalse(self.s.queue.items)
        await self.edit(status=409)

    async def test_other_profile_takes_over_a_paused_book_without_clearing_its_queue(self):
        peer = await self.new_remote(replace(PROFILES[0], id=2, name="Max",
                                             source="vban_receiver--Second://audio_source/main"))
        self.s.peers, peer.shelf.peers = lambda: [peer.shelf], lambda: [self.s]
        await self.edit()
        await self.event("playing", "paused")
        selection = dict(id=OTHER["id"], output=NEST)
        reply = await peer.shelf.play(dict(action="prepare", intent="loan", **selection))
        await self.event("paused", "away")
        result = await peer.shelf.play(dict(action="loan", ticket=json.loads(reply.body)["ticket"], **selection))
        self.assertEqual(result.status, 200)
        self.assertTrue(await self.playing(peer.shelf))
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.link.player)
        self.assertEqual(self.saved(), 610)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        await self.s.play(dict(action="stop"))
        self.assertFalse(self.s.queue.items)
        self.assertTrue(await self.playing(peer.shelf))

    async def test_takeover_that_ended_before_its_report_was_handled_keeps_the_queue(self):
        peer = Mock(prepared=None, pending=None)
        peer.link.player = NEST
        self.s.peers = lambda: [Mock(prepared=None, pending=None), peer]
        await self.edit()
        await self.event("playing", "paused")
        message = dict(player=NEST, before="paused", state="away", at=time.time())
        self.assertTrue(self.s.capture_speaker(message))
        peer.link.player = None
        await self.s.speaker_event(message)
        self.assertIsNone(self.s.link.player)
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])

    async def move_away(self, status=200, **extra):
        result = await self.s.play(dict(dict(action="release", output=NEST, timelineId=self.s.timeline_id,
                                             sleepUntil=self.s.sleep_until, playing=True), **extra))
        self.assertEqual(result.status, status)
        return json.loads(result.body)

    def follow(self, state):
        return self.prepare(intent="resume", output=MINI, id=None, handoff=state["handoff"])

    async def test_moving_to_another_speaker_keeps_queue_timer_and_place(self):
        await self.edit()
        state = await self.move_away()
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.link.player)
        self.assertFalse(self.s.stopped)
        # The old speaker reports its Stop only after the book let go of it.
        await self.event("playing", "away")
        await self.s.check_timer()
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(self.saved(), 610)
        # A second change of mind must not rewind the saved place further.
        state = await self.move_away(output=MINI, playing=False)
        reply = await self.follow(state)
        result = await self.s.play(dict(action="resume", output=MINI, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.played(), [0, 605])
        self.assertEqual(self.s.link.player, MINI)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        self.assertEqual(self.saved(), 610)
        self.assertEqual(self.go.opened, [LOAN])

    async def test_stale_move_never_touches_a_newer_listen(self):
        key = self.s.rescue.key
        for stale in (dict(output=MINI), dict(timelineId="older"), dict(timelineId=None),
                      dict(sleepUntil=None), dict(sleepUntil=self.deadline - 60)):
            with self.subTest(stale=stale):
                self.assertEqual(await self.move_away(409, **stale), {"error": "changed"})
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.rescue.key, self.s.link.player), (key, NEST))
        # Another phone is opening a book on the same shelf.
        self.hold()
        starting = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
        await self.asked(2)
        await self.move_away(409)
        self.release()
        self.assertEqual((await starting).status, 200)
        # A tap on the speaker came first. Neither carry a paused book on
        # playing nor silence one that has just been resumed.
        await self.move_away(409, playing=False)
        await self.event("playing", "paused")
        await self.move_away(409)
        await self.move_away(playing=False)

    async def test_nothing_follows_after_the_timer_or_another_phone_acts(self):
        state = await self.move_away()
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertEqual(await self.follow(dict(handoff=None)), {"error": "changed"})
        await self.start()
        state = await self.move_away()
        await self.s.play(dict(action="stop"))
        self.assertEqual(await self.follow(state), {"error": "changed"})
        await self.start()
        # A Stop that arrives while the move still pauses GO! also wins.
        async with self.remote.lock:
            moving = asyncio.create_task(self.move_away())
            serial = self.s.serial
            await until(lambda: self.s.serial != serial)
            stopping = asyncio.create_task(self.s.play(dict(action="stop")))
            await until(lambda: self.s.serial != serial + 1)
        state = await moving
        await stopping
        self.assertIsNone(state["handoff"])
        self.assertTrue(self.s.stopped)
        await self.start()
        state = await self.move_away()
        other = await self.prepare(intent="resume", output=NEST, id=None)
        self.assertEqual(await self.follow(state), {"error": "changed"})
        result = await self.s.play(dict(action="resume", output=NEST, ticket=other["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.link.player, NEST)

    async def test_a_stop_or_tap_just_before_a_move_wins(self):
        async def stop():
            await self.s.play(dict(action="stop"))

        async def failed_stop():
            with patch("shelf.press_pause", side_effect=BrowserError("")):
                await stop()

        async def tap():
            await self.event("playing", "paused")

        # The other phone acts while this one still reads the player.
        async def reading(page):
            state = await player_state(page)
            with patch("shelf.player_state", player_state):
                await stop()
            return state
        with patch("shelf.player_state", reading):
            await self.move_away(409)
        self.assertFalse(await self.playing())
        # It already waits for the browser when this move arrives.
        for first in (stop, failed_stop, tap):
            with self.subTest(first=first.__name__):
                await self.start()
                async with self.remote.lock:
                    earlier = asyncio.create_task(first())
                    await asyncio.sleep(.05)
                    moving = asyncio.create_task(self.move_away(409))
                    await asyncio.sleep(.2)
                await asyncio.gather(earlier, moving)
                self.assertIsNone(self.s.handoff)
                await self.s.check_timer()
                self.assertFalse(await self.playing())

    async def test_a_tap_behind_a_move_in_line_stops_it_from_playing_on(self):
        await self.edit()
        async with self.remote.lock:
            moving = asyncio.create_task(self.move_away())
            await asyncio.sleep(.2)
            tap = asyncio.create_task(self.event("playing", "paused"))
            await asyncio.sleep(.05)
        state = await moving
        await tap
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertFalse(await self.playing())
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        # The same while the move is pausing GO!.
        await self.start()
        taps = []

        async def pausing(page):
            taps.append(asyncio.create_task(self.event("playing", "paused")))
            await asyncio.sleep(.05)
            await press_pause(page)
        with patch("shelf.press_pause", pausing):
            state = await self.move_away()
        await asyncio.gather(*taps)
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertFalse(await self.playing())

    async def test_a_move_may_end_a_recovery_that_has_not_paused_yet(self):
        async with self.remote.lock:
            self.s.rescue.hold()
            moving = asyncio.create_task(self.move_away())
            await asyncio.sleep(.2)
        state = await moving
        self.assertFalse(await self.playing())
        reply = await self.follow(state)
        result = await self.s.play(dict(action="resume", output=MINI, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.link.player, self.s.sleep_until), (MINI, self.deadline))

    async def test_a_move_is_refused_while_the_player_cannot_be_read(self):
        key = self.s.rescue.key

        async def busy(page):
            await asyncio.sleep(5)
        with patch("shelf.player_state", busy):
            await self.move_away(409, playing=False)
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.rescue.key, self.s.link.player), (key, NEST))

    async def test_failed_pause_never_leaves_an_unheard_book_running(self):
        for action in (dict(action="release", output=NEST, sleepUntil=self.deadline, playing=True),
                       dict(action="stop"), dict(action="pause", output=NEST)):
            with self.subTest(action=action["action"]):
                with patch("shelf.press_pause", side_effect=BrowserError("")):
                    result = await self.s.play(dict(action, timelineId=self.s.timeline_id))
                self.assertEqual(result.status, 503)
                self.assertTrue(await self.playing())
                await self.s.check_timer()
                self.assertFalse(await self.playing())
                self.assertFalse(self.s.sync_error or self.s.need_pause or self.s.cleanup_pause)
                self.assertEqual(self.saved(), 610)
                await self.start()
                self.deadline = self.s.sleep_until

    async def open_at_library_position(self, position, *, delayed=False):
        # GO! can restore its own listening position after the transport mounts,
        # even when the previous listen finished and the shelf has no bookmark.
        self.go.recordings[OTHER_LOAN].update(start=position, wait=180 if delayed else 0)
        await self.edit()
        await self.finish()
        await self.s.check_timer()

    async def test_queue_replays_loan_when_library_restores_the_final_seconds(self):
        await self.open_at_library_position(7197.7, delayed=True)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.s.queue.items or self.link.calls)
        self.assertEqual(self.s.sleep_until, self.deadline)

    async def test_queue_respects_library_position_mid_book(self):
        await self.open_at_library_position(5610)
        self.assertEqual(await self.played(), [5610])

    async def test_queue_respects_explicit_local_position_even_near_the_end(self):
        self.marks.save(OTHER, dict(position=7198, duration=7200))
        await self.open_at_library_position(7199)
        self.assertEqual(await self.played(), [7193])

    async def test_queue_does_not_skip_on_failed_rewind_of_a_finished_loan(self):
        with patch("timeline.seek", return_value=False):
            await self.open_at_library_position(7200)
        self.assertTrue(self.s.resting and self.s.queue.failed)
        self.assertEqual((self.s.current["id"], self.s.queue.items[0]["id"]), (BOOK["id"], OTHER["id"]))
        self.assertFalse(self.link.calls)

    async def test_expired_timer_and_seek_to_end_cannot_advance(self):
        await self.edit()
        await self.finish()
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertEqual(self.go.opened, [LOAN])
        await self.start()
        await self.s.play(dict(action="seek", timelineId=self.s.timeline_id, position=7200, output=NEST))
        await self.s.check_timer()
        self.assertTrue(self.s.completed)
        self.assertNotIn(OTHER_LOAN, self.go.opened)
        self.assertFalse(self.link.calls)

    async def test_explicit_end_even_when_the_last_tick_was_missed(self):
        await self.edit()
        await self.move(7200)
        await self.page.evaluate("toggle.click()")
        await self.s.check_timer()
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertFalse(self.s.queue.items)

    async def test_mid_book_pause_does_not_count_as_completion(self):
        await self.edit()
        await self.page.evaluate("toggle.click()")
        await self.s.check_timer()
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN], []))
        self.assertFalse(self.s.completed)
        self.assertTrue(self.s.queue.items)

    async def test_disarmed_guard_waits_for_explicit_retry_and_keeps_bedtime(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.finish()
        self.g.offline()
        await self.s.check_timer()
        state = await self.status()
        self.assertTrue(state["queueError"])
        self.assertTrue(state["finished"])
        self.assertEqual(self.s.sleep_until, self.deadline)
        retry = dict(action="loan", output=NEST, id=THIRD["id"], fromTimeline=self.s.timeline_id)
        self.assertEqual((await self.s.play(retry)).status, 409)
        await self.edit("remove")
        self.assertEqual((await self.s.play(dict(retry, fromTimeline="stale"))).status, 409)
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN], []))
        self.assertEqual((await self.s.play(retry)).status, 200)
        self.assertEqual(self.s.current["id"], THIRD["id"])
        self.assertFalse(self.s.queue.failed or self.s.queue.items)
        self.assertEqual(self.s.sleep_until, self.deadline)

    async def test_buffering_can_settle_on_the_same_receiver(self):
        await self.edit()
        await self.finish()
        self.link.cast_state("buffering")
        asyncio.get_running_loop().call_later(.15, self.link.cast_state, "playing")
        await self.s.check_timer()
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertFalse(self.s.queue.failed or self.link.calls)

    async def test_play_now_on_an_idle_speaker_during_recovery_ends_it(self):
        # The choice dialog opened on a live book. Its speaker failed before the tap.
        chosen = self.s.timeline_id
        self.link.error()
        await until(lambda: self.s.rescue.held and self.s.paused_at)
        # Adding to the queue is another request. It still waits for the book to play.
        await self.edit(status=409)
        self.assertTrue(self.s.rescue.held)
        reply = await self.prepare(OTHER, fromTimeline=chosen)
        self.assertIn("ticket", reply)
        self.assertFalse(self.s.rescue.key or self.g.session)
        self.assertEqual(await self.played(), [0])
        result = await self.s.play(dict(action="loan", id=OTHER["id"], sample=False, output=NEST,
                                        fromTimeline=chosen, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(await self.played(), [0])
        self.assertEqual(self.saved(), 610)
        self.assertFalse(self.link.calls)

    async def test_play_now_starts_a_loan_over_that_go_left_at_its_end(self):
        self.go.recordings[OTHER_LOAN].update(start=7200)
        self.assertEqual((await self.redeem(await self.prepare(OTHER), OTHER)).status, 200)
        self.assertEqual(await self.played(), [0])
        self.assertFalse((await self.status())["finished"])

    async def test_stop_supersedes_play_now_waiting_on_the_browser(self):
        await self.edit()
        serial = self.s.serial
        async with self.remote.lock:
            play = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST,
                                                        fromTimeline=self.s.timeline_id)))
            await until(lambda: self.s.serial > serial)
            stop = asyncio.create_task(self.s.play(dict(action="stop")))
            await until(lambda: self.s.serial > serial + 1)
        result, stopped = await asyncio.gather(play, stop)
        self.assertEqual(result.status, 409)
        self.assertEqual(stopped.status, 200)
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN], []))
        self.assertFalse(await self.playing())

    async def test_speaker_pause_during_play_now_keeps_only_the_following_loan(self):
        await self.edit()
        await self.edit(book=THIRD)
        self.hold()
        starting = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST,
                                                        fromTimeline=self.s.timeline_id)))
        await self.asked(2)
        await self.event("playing", "paused")
        self.release()
        result = await starting
        self.assertEqual(result.status, 200)
        self.assertFalse(await self.playing())
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual([x["id"] for x in self.s.queue.items], [THIRD["id"]])
        await self.event("paused", "playing")
        self.assertTrue(await self.playing())
        await self.finish()
        await self.s.check_timer()
        self.assertEqual(self.s.current["id"], THIRD["id"])

    async def test_quick_resume_can_end_at_zero_before_next_tick(self):
        await self.edit()
        await self.move(7199)
        await self.event("playing", "paused")
        await self.event("paused", "playing")
        await self.page.evaluate("toggle.click()")
        await self.move(0)
        await self.s.check_timer()
        self.assertEqual(self.s.current["id"], OTHER["id"])

    async def test_refresh_reconciles_exact_editions_without_touching_playback(self):
        await self.edit()
        await self.edit(book=THIRD)
        version = self.s.queue.version
        with patch.object(self.s.go, "loans", side_effect=ShelfError()):
            with self.assertRaises(ShelfError):
                await self.s.library(force=True)
        self.assertEqual(self.s.queue.version, version)
        updated = {**self.s.cache, OTHER["id"]: dict(self.s.cache[OTHER["id"]], edition="another")}
        with patch.object(self.s.go, "loans", return_value=updated):
            await self.s.library(force=True)
        self.assertEqual(len(self.s.queue.items), 1)
        self.assertEqual(self.s.queue.items[0]["id"], THIRD["id"])
        self.assertGreater(self.s.queue.version, version)
        self.assertTrue(await self.playing())
        self.assertFalse(self.link.calls)

    async def test_return_during_handoff_cancels_the_load_without_skipping_ahead(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        del self.go.loans[1]
        await self.s.library(force=True)
        await asyncio.wait_for(ticking, 2)
        self.release()
        self.assertTrue(self.s.resting)
        self.assertEqual([x["id"] for x in self.s.queue.items], [THIRD["id"]])
        self.assertTrue(self.s.queue.failed)
        self.assertEqual(self.go.opened, [LOAN, OTHER_LOAN])
        self.assertFalse(await self.playing())

    async def test_an_updated_shelf_leaves_the_next_book_on_its_way_alone(self):
        await self.edit()
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        await self.s.library(force=True)
        self.release()
        await ticking
        await asyncio.gather(*self.s.chores)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertTrue(await self.playing())
        self.assertEqual((await self.played(), self.go.count("/read?")), ([0], 1))
        self.assertFalse(self.s.queue.failed or self.link.calls)

    async def test_stop_on_speaker_ends_queue_even_if_away_report_arrives_first(self):
        await self.edit()
        await self.event("playing", "away")
        self.g.report(NEST, "idle", self.link.url, self.link.sid)
        await until(lambda: not self.s.rescue.key)
        await self.s.check_timer()
        self.assertFalse(self.s.queue.items)
        self.assertFalse(await self.playing())

    async def test_away_followed_by_confirmed_failure_retains_queue(self):
        await self.edit()
        await self.event("playing", "away")
        self.link.error()
        await until(lambda: not self.s.rescue.detached)
        self.assertTrue(self.s.queue.items)
        self.assertTrue(self.s.rescue.held)

    async def test_new_selection_during_handoff_inherits_bedtime(self):
        await self.edit()
        await self.finish()
        self.hold(OTHER_LOAN)
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        response = await asyncio.wait_for(self.start(THIRD), 3)
        await ticking
        self.release(OTHER_LOAN)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.s.current["id"], THIRD["id"])
        self.assertEqual(self.s.sleep_until, self.deadline)
        points = json.loads((await self.s.books(Mock(query={"points": "1"}))).body)
        self.assertNotIn(BOOK["id"], points["points"])

    async def test_unavailable_first_item_stays_in_place_without_retry_or_skip(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.finish()
        self.s.cache[OTHER["id"]]["edition"] = THIRD["edition"]
        for _ in range(3):
            await self.s.check_timer()
        self.assertTrue(self.s.queue.failed)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(len(self.s.queue.items), 2)
        self.assertTrue(self.s.completed)
        self.assertIsNone(self.s.rescue.key)
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN], []))

    async def test_a_loan_that_is_replaced_during_the_handoff_never_plays(self):
        await self.edit()
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        # Returned and borrowed again, or borrowed by the listener who has just signed in.
        self.go.loans[1]["id"] = "loan-2002"
        self.go.recordings["loan-2002"] = self.go.recordings[OTHER_LOAN]
        await self.s.library(force=True)
        self.release()
        await ticking
        self.assertTrue(self.s.queue.failed and self.s.resting)
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN, OTHER_LOAN], []))
        retry = dict(action="loan", output=NEST, id=OTHER["id"], fromTimeline=self.s.timeline_id)
        self.assertEqual((await self.s.play(retry)).status, 200)
        self.assertEqual((self.go.opened[-1], await self.played()), ("loan-2002", [0]))

    async def test_a_loan_that_ends_during_the_handoff_never_plays(self):
        await self.edit()
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        self.s.cache[OTHER["id"]]["end"] = time.time() - 1
        self.release()
        await ticking
        self.assertTrue(self.s.queue.failed and self.s.resting)
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN, OTHER_LOAN], []))
        self.assertFalse(await self.playing())

    async def test_a_loan_that_has_ended_never_opens_from_the_queue(self):
        await self.edit()
        await self.finish()
        self.s.cache[OTHER["id"]]["end"] = time.time() - 1
        await self.s.check_timer()
        self.assertEqual((self.go.opened, self.link.calls), ([LOAN], []))
        self.assertTrue(self.s.queue.failed and self.s.completed)
        self.assertFalse(await self.playing())

    async def test_stop_while_opening_abandons_the_next_book(self):
        await self.edit()
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        await self.edit("remove", status=409)
        stop = asyncio.create_task(self.s.play(dict(action="stop")))
        await asyncio.wait_for(asyncio.gather(ticking, stop), 2)
        self.release()
        self.assertTrue(self.s.resting)
        self.assertEqual(self.s.current["id"], BOOK["id"])
        self.assertFalse(await self.playing())
        self.assertFalse(self.s.queue.items or self.link.calls)

    async def test_pause_on_speaker_while_opening_cancels(self):
        await self.edit()
        await self.finish()
        self.hold()
        ticking = asyncio.create_task(self.s.check_timer())
        await self.asked(2)
        await self.event("playing", "paused")
        await asyncio.wait_for(ticking, 2)
        self.release()
        self.assertTrue(self.s.resting)
        self.assertFalse(await self.playing())
        self.assertFalse(self.link.calls)
        self.assertFalse(self.s.queue.failed)

    async def test_pause_on_speaker_ends_a_play_that_waits_for_firefox(self):
        import shelf
        await self.edit()
        await self.finish()
        play, played = shelf.play_if_current, []

        async def late(page, *args):
            await self.busy(1, page=page)
            asyncio.get_running_loop().call_later(.3, self.s.capture_speaker, dict(
                player=NEST, before="playing", state="paused", at=time.time()))
            try:
                await play(page, *args)
            finally:
                played.append(await self.played(page))
        with patch("shelf.play_if_current", late):
            await self.s.check_timer()
        self.assertEqual(played, [[]])
        self.assertTrue(self.s.resting)
        self.assertFalse(self.s.queue.failed)

    async def test_a_pause_that_is_over_cannot_stop_the_next_book(self):
        for over, age in ((True, 12), (True, 1), (False, 12), (False, 1)):
            with self.subTest(over=over, age=age):
                await self.start()
                await self.edit()
                await self.finish()
                # It had to wait for a busy Firefox, behind the tick that starts the next book.
                pause = dict(player=NEST, before="playing", state="paused", at=time.time() - age)
                self.s.link.last = pause["at"] - 1
                self.assertTrue(self.s.capture_speaker(pause))
                begin = self.s.begin

                def meanwhile(*args):
                    if over:
                        self.s.capture_speaker(dict(pause, before="snapshot", state="playing", at=time.time()))
                    return begin(*args)
                with patch.object(self.s, "begin", meanwhile):
                    await self.s.check_timer()
                self.assertEqual(self.s.current["id"], OTHER["id"])
                await self.s.speaker_event(pause)
                self.assertEqual(await self.playing(), over)

    async def cancelled_after_mount(self, cancel):
        await self.edit()
        await self.finish()
        mounted, mount = asyncio.Event(), Tab.open

        async def stalled(tab, *args):
            await mount(tab, *args)
            await tab.page.evaluate("toggle.click()")
            mounted.set()
            await asyncio.Event().wait()

        with patch("browser.Tab.open", stalled):
            ticking = asyncio.create_task(self.s.check_timer())
            await asyncio.wait_for(mounted.wait(), 3)
            cancel()
            await asyncio.wait_for(ticking, 2)
        self.assertTrue(self.s.resting)
        self.assertEqual(await self.page.locator("wdb-player-bar").count(), 0)
        self.assertFalse(self.link.calls or self.s.rescue.key)
        self.assertFalse(await self.playing())

    async def test_external_command_aborts_a_player_that_stalls(self):
        await self.cancelled_after_mount(lambda: self.g.command("media_stop", {NEST}, False, time.time()))

    async def test_cast_error_aborts_a_player_that_stalls(self):
        await self.cancelled_after_mount(self.link.error)

    async def test_bedtime_while_loading_ends_the_wait(self):
        await self.edit()
        await self.finish()
        self.hold()
        self.s.sleep_until = time.time() + 1
        await asyncio.wait_for(self.s.check_timer(), 3)
        self.release()
        self.assertEqual(self.go.opened, [LOAN, OTHER_LOAN])
        self.assertTrue(self.s.resting)
        self.assertIsNone(self.s.sleep_until)
        self.assertFalse(self.s.queue.failed)
        self.assertFalse(await self.playing())

    async def test_session_change_during_final_play_rolls_back(self):
        import shelf
        await self.edit()
        await self.finish()
        play = shelf.play_if_current

        async def change(*args):
            await play(*args)
            self.g.report(NEST, "playing", self.link.url, (1, 99))
        with patch("shelf.play_if_current", side_effect=change):
            await self.s.check_timer()
        self.assertTrue(self.s.resting and self.s.queue.failed)
        self.assertEqual(await self.page.locator("wdb-player-bar").count(), 0)
        self.assertFalse(await self.playing())
        self.assertFalse(self.link.calls)


if __name__ == "__main__":
    unittest.main()
