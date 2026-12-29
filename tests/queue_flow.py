"""Real shelves in Firefox, fake GO! loans and an offline Cast observer."""
import asyncio
from dataclasses import replace
import json
import time
import unittest
from unittest.mock import Mock, patch

from playwright.async_api import Error as BrowserError

from playback import BOOK, EDITION, MINI, OTHER, OTHER_EDITION, NEST, library
from recovery_flow import until
from startup import LISTEN, StartupFixture
import loans
import main
from bookmarks import Bookmarks
from loans import edition_url
from shelf import player_state, press_pause

THIRD = dict(BOOK, id="work-of:870970-basis:1005", title="Tredje", edition="870970-basis:1006")


class QueueFlow(StartupFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.s.cache[THIRD["id"]] = THIRD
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
        self.page = self.remote.page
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
        data = json.loads((await self.remote.status(None)).body)
        self.assertEqual(data["queue"], [dict(id=THIRD["id"], title=THIRD["title"])])
        self.assertTrue(data["canQueue"])
        self.assertTrue(await self.playing())
        self.assertEqual(self.s.rescue.key, key)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual(await self.page.evaluate("played"), [0])
        self.assertFalse(self.link.calls or self.requests)
        self.s.clear_library()
        self.assertFalse(self.s.queue.items)

    async def test_two_natural_endings_without_a_phone_preserve_stream_timer_and_position(self):
        self.marks.save(OTHER["id"], OTHER_EDITION, dict(position=151, duration=7200))
        await self.edit(book=THIRD)
        await self.edit()
        await self.edit("move", target=0)
        for book, edition, end, position in [(OTHER, OTHER_EDITION, 7200, 146), (THIRD, THIRD["edition"], 0, 0)]:
            old_key, old_timeline = self.s.rescue.key, self.s.timeline_id
            await self.finish(end)
            await self.s.check_timer()
            self.assertTrue(self.page.is_closed())
            self.page = self.remote.page
            self.assertEqual(self.page.url, edition_url(book["id"], edition))
            self.assertEqual(await self.page.evaluate("played"), [position])
            self.assertEqual(len(self.remote.context.pages), 1)
            self.assertEqual(self.s.current["id"], book["id"])
            self.assertEqual(self.s.sleep_until, self.deadline)
            self.assertEqual(self.s.link.player, NEST)
            self.assertNotEqual(self.s.timeline_id, old_timeline)
            self.assertNotEqual(self.s.rescue.key, old_key)
            self.assertTrue(self.s.rescue.tracking())
            self.assertTrue(self.g.matches(self.s.rescue.key, "playing"))
            self.assertIsNone(self.marks.load(BOOK["id"], EDITION))
            self.assertFalse(self.link.calls)
        await self.finish()
        await self.s.check_timer()
        self.assertTrue(self.s.completed)
        self.assertIsNone(self.s.sleep_until)
        self.assertFalse(self.s.queue.items)
        self.assertEqual(len(self.requests), 2)

    async def test_pause_keeps_queue_play_now_bypasses_it_and_stop_clears(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.s.play(dict(action="pause"))
        await self.s.check_timer()
        self.assertEqual(len(self.s.queue.items), 2)
        self.assertFalse(self.requests)
        await self.start(THIRD)
        self.assertEqual(self.s.current["id"], THIRD["id"])
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        self.assertEqual(self.s.sleep_until, self.deadline)
        await self.s.play(dict(action="stop"))
        self.assertFalse(self.s.queue.items)
        await self.edit(status=409)

    async def test_other_profile_takes_over_a_paused_book_without_clearing_its_queue(self):
        profile = replace(self.s.profile, id=2, name="Max", source="vban_receiver--Second://audio_source/main")
        peer = main.Remote(await self.browser.new_context(), Mock(), profile)
        self.s.peers, peer.shelf.peers = lambda: [peer.shelf], lambda: [self.s]
        peer.input_data = self.remote.input_data
        peer.shelf.marks = Bookmarks(self.path.with_name("second.db"))
        peer.shelf.cache = library()
        await peer.context.new_page()
        await peer.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=LISTEN))

        await self.edit()
        await self.event("playing", "paused")
        selection = dict(id=OTHER["id"], output=NEST)
        reply = await peer.shelf.play(dict(action="prepare", intent="loan", **selection))
        await self.event("paused", "away")
        result = await peer.shelf.play(dict(action="loan", ticket=json.loads(reply.body)["ticket"], **selection))
        self.assertEqual(result.status, 200)
        self.assertTrue((await player_state(peer.page))["playing"])
        self.assertFalse(await self.playing())
        self.assertIsNone(self.s.link.player)
        self.assertEqual(self.saved(), 610)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        await self.s.play(dict(action="stop"))
        self.assertFalse(self.s.queue.items)
        self.assertTrue((await player_state(peer.page))["playing"])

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

    async def release(self, status=200, **extra):
        result = await self.s.play(dict(dict(action="release", output=NEST, timelineId=self.s.timeline_id,
                                             sleepUntil=self.s.sleep_until, playing=True), **extra))
        self.assertEqual(result.status, status)
        return json.loads(result.body)

    def follow(self, state):
        return self.prepare(intent="resume", output=MINI, id=None, handoff=state["handoff"])

    async def test_moving_to_another_speaker_keeps_queue_timer_and_place(self):
        await self.edit()
        state = await self.release()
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
        state = await self.release(output=MINI, playing=False)
        reply = await self.follow(state)
        result = await self.s.play(dict(action="resume", output=MINI, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertTrue(await self.playing())
        self.assertEqual(await self.page.evaluate("played"), [0, 605])
        self.assertEqual(self.s.link.player, MINI)
        self.assertEqual(self.s.sleep_until, self.deadline)
        self.assertEqual([x["id"] for x in self.s.queue.items], [OTHER["id"]])
        self.assertEqual(self.saved(), 610)
        self.assertFalse(self.requests)

    async def test_stale_move_never_touches_a_newer_listen(self):
        key = self.s.rescue.key
        for stale in (dict(output=MINI), dict(timelineId="older"), dict(timelineId=None),
                      dict(sleepUntil=None), dict(sleepUntil=self.deadline - 60)):
            with self.subTest(stale=stale):
                self.assertEqual(await self.release(409, **stale), {"error": "changed"})
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.rescue.key, self.s.link.player), (key, NEST))
        # Another phone is opening a book on the same shelf.
        self.ready.clear()
        starting = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
        await until(lambda: self.requests)
        await self.release(409)
        self.ready.set()
        self.assertEqual((await starting).status, 200)
        # A tap on the speaker came first. Neither carry a paused book on
        # playing nor silence one that has just been resumed.
        self.page = self.remote.page
        await self.release(409, playing=False)
        await self.event("playing", "paused")
        await self.release(409)
        await self.release(playing=False)

    async def test_nothing_follows_after_the_timer_or_another_phone_acts(self):
        state = await self.release()
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertEqual(await self.follow(dict(handoff=None)), {"error": "changed"})
        await self.start()
        state = await self.release()
        await self.s.play(dict(action="stop"))
        self.assertEqual(await self.follow(state), {"error": "changed"})
        await self.start()
        # A Stop that arrives while the move still pauses GO! also wins.
        async with self.remote.lock:
            moving = asyncio.create_task(self.release())
            serial = self.s.serial
            await until(lambda: self.s.serial != serial)
            stopping = asyncio.create_task(self.s.play(dict(action="stop")))
            await until(lambda: self.s.serial != serial + 1)
        state = await moving
        await stopping
        self.assertIsNone(state["handoff"])
        self.assertTrue(self.s.stopped)
        await self.start()
        state = await self.release()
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
            await self.release(409)
        self.assertFalse(await self.playing())
        # It already waits for the browser when this move arrives.
        for first in (stop, failed_stop, tap):
            with self.subTest(first=first.__name__):
                await self.start()
                async with self.remote.lock:
                    earlier = asyncio.create_task(first())
                    await asyncio.sleep(.05)
                    moving = asyncio.create_task(self.release(409))
                    await asyncio.sleep(.2)
                await asyncio.gather(earlier, moving)
                self.assertIsNone(self.s.handoff)
                await self.s.check_timer()
                self.assertFalse(await self.playing())

    async def test_a_tap_behind_a_move_in_line_stops_it_from_playing_on(self):
        await self.edit()
        async with self.remote.lock:
            moving = asyncio.create_task(self.release())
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
            state = await self.release()
        await asyncio.gather(*taps)
        self.assertEqual(await self.follow(state), {"error": "changed"})
        self.assertFalse(await self.playing())

    async def test_a_move_may_end_a_recovery_that_has_not_paused_yet(self):
        async with self.remote.lock:
            self.s.rescue.hold()
            moving = asyncio.create_task(self.release())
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
            await self.release(409, playing=False)
        self.assertTrue(await self.playing())
        self.assertEqual((self.s.rescue.key, self.s.link.player), (key, NEST))

    async def test_failed_pause_never_leaves_an_unheard_book_running(self):
        for action in (dict(action="release", output=NEST, sleepUntil=self.deadline, playing=True), dict(action="stop")):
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
        await self.edit()
        await self.finish()
        mount = loans.open_loan

        async def open_loan(page, *args, **kwargs):
            await mount(page, *args, **kwargs)
            await page.evaluate("""([position, delayed]) => {
                const ready = () => {
                    slider.setAttribute('aria-valuenow', position);
                    toggle.disabled = false;
                };
                if (delayed) {
                    toggle.disabled = true;
                    setTimeout(ready, 180);
                } else ready();
            }""", [position, delayed])

        with patch("loans.open_loan", side_effect=open_loan):
            await self.s.check_timer()

    async def test_queue_replays_loan_when_library_restores_the_final_seconds(self):
        await self.open_at_library_position(7197.7, delayed=True)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(await self.remote.page.evaluate("played"), [0])
        self.assertFalse(self.s.queue.items or self.link.calls)
        self.assertEqual(self.s.sleep_until, self.deadline)

    async def test_queue_respects_library_position_mid_book(self):
        await self.open_at_library_position(5610)
        self.assertEqual(await self.remote.page.evaluate("played"), [5610])

    async def test_queue_respects_explicit_local_position_even_near_the_end(self):
        self.marks.save(OTHER["id"], OTHER_EDITION, dict(position=7198, duration=7200))
        await self.open_at_library_position(7199)
        self.assertEqual(await self.remote.page.evaluate("played"), [7193])

    async def test_queue_does_not_skip_on_failed_rewind_of_a_finished_loan(self):
        with patch("timeline.seek", return_value=False):
            await self.open_at_library_position(7200)
        self.assertIs(self.remote.page, self.page)
        self.assertTrue(self.s.queue.failed)
        self.assertEqual(self.s.queue.items[0]["id"], OTHER["id"])
        self.assertEqual(self.remote.context.pages, [self.page])
        self.assertFalse(self.link.calls)

    async def test_expired_timer_and_seek_to_end_cannot_advance(self):
        await self.edit()
        await self.finish()
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertFalse(self.requests)
        await self.start()
        await self.s.play(dict(action="seek", timelineId=self.s.timeline_id, position=7200, output=NEST))
        await self.s.check_timer()
        self.assertTrue(self.s.completed)
        self.assertFalse(self.requests or self.link.calls)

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
        self.assertFalse(self.requests or self.link.calls)
        self.assertFalse(self.s.completed)
        self.assertTrue(self.s.queue.items)

    async def test_disarmed_guard_waits_for_explicit_retry_and_keeps_bedtime(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.finish()
        self.g.offline()
        await self.s.check_timer()
        state = json.loads((await self.remote.status(None)).body)
        self.assertTrue(state["queueError"])
        self.assertTrue(state["finished"])
        self.assertEqual(self.s.sleep_until, self.deadline)
        retry = dict(action="loan", output=NEST, id=THIRD["id"], fromTimeline=self.s.timeline_id)
        self.assertEqual((await self.s.play(retry)).status, 409)
        await self.edit("remove")
        self.assertEqual((await self.s.play(dict(retry, fromTimeline="stale"))).status, 409)
        self.assertFalse(self.requests or self.link.calls)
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
        self.assertEqual(await self.page.evaluate("played"), [0])
        result = await self.s.play(dict(action="loan", id=OTHER["id"], sample=False, output=NEST,
                                        fromTimeline=chosen, ticket=reply["ticket"]))
        self.assertEqual(result.status, 200)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(await self.remote.page.evaluate("played"), [0])
        self.assertEqual(self.saved(), 610)
        self.assertFalse(self.link.calls)

    async def test_abandoned_open_at_its_end_with_no_saved_place_is_a_finished_book(self):
        reply = await self.prepare(OTHER)
        mount, later = loans.open_loan, []

        async def mounted(page, *args, **kwargs):
            await mount(page, *args, **kwargs)
            # GO! restores its own place: the end of a loan the shelf holds no place for.
            await page.evaluate("slider.setAttribute('aria-valuenow', 7200)")
            serial = self.s.serial
            later.append(asyncio.create_task(self.s.play(dict(action="stop"))))
            await until(lambda: self.s.serial != serial)

        with patch("loans.open_loan", side_effect=mounted):
            result = await self.redeem(reply, OTHER)
        self.assertEqual(json.loads(result.body), {"error": "changed"})
        state = json.loads((await later[0]).body)
        self.assertEqual((state["book"]["id"], state["playing"], state["finished"]), (OTHER["id"], False, True))
        self.assertEqual((await self.redeem(await self.prepare(OTHER), OTHER)).status, 200)
        self.assertEqual(await self.remote.page.evaluate("played"), [0])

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
        self.assertFalse(self.requests or self.link.calls)
        self.assertFalse(await self.playing())

    async def test_speaker_pause_during_play_now_keeps_only_the_following_loan(self):
        await self.edit()
        await self.edit(book=THIRD)
        mount = loans.open_loan

        async def pause_on_mount(*args, **kwargs):
            await mount(*args, **kwargs)
            await self.event("playing", "paused")

        with patch("loans.open_loan", side_effect=pause_on_mount):
            result = await self.s.play(dict(action="loan", id=OTHER["id"], output=NEST,
                                            fromTimeline=self.s.timeline_id))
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
        with patch("loans.get_loans", side_effect=loans.LoanError()):
            with self.assertRaises(loans.LoanError):
                await self.s.library(force=True)
        self.assertEqual(self.s.queue.version, version)
        updated = {**self.s.cache, OTHER["id"]: dict(OTHER, edition="another")}
        with patch("loans.get_loans", return_value=updated):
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
        self.ready.clear()
        ticking = asyncio.create_task(self.s.check_timer())
        await until(lambda: self.requests)
        updated = {key: book for key, book in self.s.cache.items() if key != OTHER["id"]}
        with patch("loans.get_loans", return_value=updated):
            await self.s.library(force=True)
        await asyncio.wait_for(ticking, 2)
        self.ready.set()
        self.assertEqual(self.remote.context.pages, [self.page])
        self.assertEqual([x["id"] for x in self.s.queue.items], [THIRD["id"]])
        self.assertTrue(self.s.queue.failed)
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(await self.playing())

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
        self.ready.clear()
        ticking = asyncio.create_task(self.s.check_timer())
        await until(lambda: self.requests)
        response = await asyncio.wait_for(self.start(THIRD), 3)
        await ticking
        self.ready.set()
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
        self.assertFalse(self.requests or self.link.calls)

    async def test_stop_while_opening_abandons_hidden_page(self):
        await self.edit()
        await self.finish()
        self.ready.clear()
        ticking = asyncio.create_task(self.s.check_timer())
        await until(lambda: self.requests)
        await self.edit("remove", status=409)
        stop = asyncio.create_task(self.s.play(dict(action="stop")))
        await asyncio.wait_for(asyncio.gather(ticking, stop), 2)
        self.ready.set()
        self.assertIs(self.remote.page, self.page)
        self.assertEqual(len(self.remote.context.pages), 1)
        self.assertFalse(await self.playing())
        self.assertFalse(self.s.queue.items or self.link.calls)

    async def test_pause_on_speaker_while_opening_cancels(self):
        await self.edit()
        await self.finish()
        self.ready.clear()
        ticking = asyncio.create_task(self.s.check_timer())
        await until(lambda: self.requests)
        await self.event("playing", "paused")
        await asyncio.wait_for(ticking, 2)
        self.ready.set()
        self.assertIs(self.remote.page, self.page)
        self.assertFalse(await self.playing())
        self.assertFalse(self.link.calls)
        self.assertFalse(self.s.queue.failed)

    async def cancelled_after_mount(self, cancel):
        await self.edit()
        await self.finish()
        mounted = asyncio.Event()
        mount = loans.open_loan

        async def stalled(*args, **kwargs):
            await mount(*args, **kwargs)
            await args[0].evaluate("toggle.click()")
            mounted.set()
            await asyncio.Event().wait()

        with patch("loans.open_loan", side_effect=stalled):
            ticking = asyncio.create_task(self.s.check_timer())
            await asyncio.wait_for(mounted.wait(), 3)
            cancel()
            await asyncio.wait_for(ticking, 1)
        self.assertEqual(self.remote.context.pages, [self.page])
        self.assertFalse(self.link.calls or self.s.rescue.key)
        self.assertFalse(await self.playing())

    async def test_external_command_aborts_stalled_player_after_listen(self):
        await self.cancelled_after_mount(lambda: self.g.command("media_stop", {NEST}, False, time.time()))

    async def test_cast_error_aborts_stalled_player_after_listen(self):
        await self.cancelled_after_mount(self.link.error)

    async def test_bedtime_while_loading_ends_the_wait(self):
        await self.edit()
        await self.finish()
        self.ready.clear()
        self.s.sleep_until = time.time() + 1
        await asyncio.wait_for(self.s.check_timer(), 3)
        self.ready.set()
        self.assertTrue(self.requests)
        self.assertIs(self.remote.page, self.page)
        self.assertIsNone(self.s.sleep_until)
        self.assertFalse(self.s.queue.failed)
        self.assertFalse(await self.playing())

    async def test_session_change_during_final_play_rolls_back(self):
        import shelf
        await self.edit()
        await self.finish()
        play = shelf.play_if_current

        async def change(page, deadline):
            await play(page, deadline)
            self.g.report(NEST, "playing", self.link.url, (1, 99))
        with patch("shelf.play_if_current", side_effect=change):
            await self.s.check_timer()
        self.assertEqual(len(self.remote.context.pages), 1)
        self.assertIs(self.remote.page, self.page)
        self.assertFalse(await self.playing())
        self.assertTrue(self.s.queue.failed)
        self.assertFalse(self.link.calls)


if __name__ == "__main__":
    unittest.main()
