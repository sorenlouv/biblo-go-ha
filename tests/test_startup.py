"""From a tap to sound: GO!'s player opens the book while the speaker connects."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from player import BOOK, GuardedFixture, LOAN, NEST, OTHER, OTHER_LOAN, SOURCE, until
from rescue import play_if_current
import shelf
import timeline


class Startup(GuardedFixture):
    async def settled(self):
        """Nothing is under way, and GO!'s page waits for the next book."""
        await asyncio.gather(*self.s.chores)
        self.assertTrue(self.remote.browser.tab.empty)
        self.assertFalse(self.remote.browser.tab.lock.locked())

    async def paused_at_rest(self, book=BOOK, position=610):
        """The story has left GO!'s player, but the shelf still shows it at its place."""
        state = await self.status()
        self.assertTrue(self.s.resting)
        self.assertEqual((state["book"]["id"], state["loaded"], state["playing"], state["position"]),
                         (book["id"], True, False, position))
        self.assertFalse(state["restoreError"] or state["syncError"] or state["saveError"])

    async def test_the_book_opens_paused_while_the_speaker_connects(self):
        self.hold()
        reply = await self.prepare()
        self.assertFalse(reply["reuse"])
        await self.asked()
        self.assertEqual(self.go.opened, [LOAN])
        self.assertFalse(self.s.current)
        self.release()
        await self.s.prepared.opening
        self.assertEqual(await self.played(), [])
        self.assertFalse(self.s.current)
        result = await self.redeem(reply)
        self.assertEqual(result.status, 200)
        self.assertEqual(await self.played(), [0])
        self.assertTrue(await self.playing())
        self.assertEqual((self.go.opened, self.go.count("/read?")), ([LOAN], 1))
        self.assertEqual((await self.redeem(reply)).status, 409)

    async def test_the_next_book_is_in_place_before_it_is_heard(self):
        self.marks.save(OTHER, {"position": 300, "duration": 7200})
        self.go.recordings[OTHER_LOAN].update(start=44, wait=200)
        await self.start()
        await self.move(610)
        reply = await self.prepare(OTHER)
        await self.s.prepared.opening
        # The old story stays on the shelf until the new one is chosen for good.
        await self.paused_at_rest()
        self.assertEqual(self.saved(), 610)
        self.assertEqual((await self.redeem(reply, OTHER)).status, 200)
        self.assertEqual(await self.played(), [295])
        self.assertEqual(self.saved(OTHER), 300)
        self.assertEqual((self.go.opened, self.go.count("/read?")), ([LOAN, OTHER_LOAN], 1))

    async def test_stop_while_switching_books_never_waits_for_go(self):
        await self.start()
        await self.move(610)
        self.hold()
        starting = asyncio.create_task(self.s.play(dict(action="loan", id=OTHER["id"], output=NEST)))
        await self.asked(2)
        stop = asyncio.create_task(self.s.play(dict(action="stop")))
        result, stopped = await asyncio.wait_for(asyncio.gather(starting, stop), 2)
        self.assertEqual((result.status, stopped.status), (409, 200))
        self.assertEqual(json.loads(result.body), {"error": "changed"})
        self.release()
        await self.settled()
        await self.paused_at_rest()
        self.assertEqual(self.saved(), 610)
        self.assertTrue(self.s.stopped)

    async def interrupted_just_before_play(self, command):
        self.marks.save(BOOK, {"position": 610, "duration": 7200})
        reply = await self.prepare()
        later = []

        async def pressing(*args):
            serial = self.s.serial
            later.append(asyncio.create_task(self.s.play(command)))
            await until(lambda: self.s.serial != serial)
            await play_if_current(*args)
        with patch("shelf.play_if_current", pressing):
            result = await self.redeem(reply)
        self.assertEqual(json.loads(result.body), {"error": "changed"})
        answer = json.loads((await later[0]).body)
        state = await self.status()
        self.assertFalse(state["restoreError"])
        self.assertEqual((state["book"]["id"], state["playing"], state["point"]["position"]),
                         (BOOK["id"], False, 610))
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertFalse(await self.playing())
        self.assertEqual(self.saved(), 610)
        return answer

    async def test_stop_just_before_play_is_no_restore_error(self):
        await self.interrupted_just_before_play(dict(action="stop", output=NEST))
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual((await self.played())[-1], 605)
        self.assertEqual(self.saved(), 610)

    async def test_newer_choice_just_before_play_is_no_restore_error(self):
        reply = await self.interrupted_just_before_play(
            dict(action="prepare", intent="loan", output=NEST, id=BOOK["id"]))
        self.assertEqual((await self.redeem(reply)).status, 200)
        self.assertEqual((await self.played())[-1], 605)
        self.assertEqual(self.saved(), 610)

    async def test_stop_in_the_moment_the_book_has_opened_keeps_its_place(self):
        self.marks.save(BOOK, {"position": 610, "duration": 7200})
        select = self.s.select

        def chosen(*args):
            select(*args)
            self.s.intervene()
        with patch.object(self.s, "select", chosen):
            result = await self.redeem(await self.prepare())
        self.assertEqual(json.loads(result.body), {"error": "changed"})
        self.assertTrue(self.s.replay_pending)
        # GO! can move a player that nobody has started.
        await self.move(42)
        await self.s.check_timer()
        await self.s.checkpoint()
        self.assertEqual(self.saved(), 610)
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual(await self.played(), [605])

    async def test_stop_while_a_sample_opens(self):
        self.lend_sample()
        self.hold("/samples/")
        reply = await self.prepare(intent="preview")
        starting = asyncio.create_task(self.redeem(reply, intent="preview"))
        await self.asked(part="/samples/")
        stopped = await asyncio.wait_for(self.s.play(dict(action="stop", output=NEST)), 2)
        self.assertEqual((json.loads((await starting).body), stopped.status), ({"error": "changed"}, 200))
        self.release("/samples/")
        await self.settled()
        state = await self.status()
        self.assertEqual((state["book"], state["loaded"], state["playing"], state["restoreError"]),
                         (None, False, False, False))
        reply = await self.prepare(intent="preview")
        self.assertEqual((await self.redeem(reply, intent="preview")).status, 200)
        self.assertEqual(await self.played(), [0])

    async def test_sample_starts_although_its_page_needs_a_moment(self):
        self.lend_sample()
        self.go.hydration = 1500
        reply = await self.prepare(intent="preview")
        shown = json.loads((await self.redeem(reply, intent="preview")).body)
        self.assertEqual((shown["book"]["sample"], shown["playing"]), (True, True))
        self.assertEqual(await self.page.evaluate("clicks"), 1)

    async def test_unreachable_saved_place_is_kept_and_reported(self):
        self.marks.save(BOOK, {"position": 610, "duration": 2500})
        result = await self.redeem(await self.prepare())
        self.assertEqual(json.loads(result.body), {"error": "restore"})
        state = await self.status()
        self.assertEqual((state["book"], state["playing"]), (None, False))
        self.assertEqual(self.saved(), 610)
        await self.settled()

    async def test_receiver_time_and_source_time_stay_separate_through_status(self):
        response = await self.start()
        self.assertEqual(json.loads(response.body)["playout"], "waiting")
        # A short PLAYING burst does not establish a stable receiver.
        self.g.report(NEST, "playing", self.link.url, self.link.sid, 0)
        view = self.s.rescue.playout
        start = view.started

        async def sample(tick):
            await self.move(300+tick)
            now = 1000+tick
            meter = dict(updated_at=now, last_signal_at=now-.2, packets=172*tick, dropped=0,
                         feed=self.g.feed[3], offset=0)
            with patch("rescue.time") as clock, patch("rescue.report", return_value=meter):
                clock.time.return_value = now
                clock.monotonic.return_value = start + tick
                await self.s.check_timer()
                return await self.status()

        self.assertEqual((await sample(1))["playout"], "waiting")
        self.link.cast_state("buffering")
        self.assertEqual((await sample(2))["playout"], "waiting")
        self.link.cast_state("playing")
        self.g.report(NEST, "playing", self.link.url, self.link.sid, 23.1)
        self.g.session.active_since -= 2
        self.g.flow_since = self.g.session.active_since
        for tick in range(3, 25):
            state = await sample(tick)
            self.assertTrue(state["playing"])  # Pause is still the correct action.
            self.assertEqual(state["playout"], "waiting")
            self.assertIsNone(state["listenPosition"])
        state = await sample(25)
        self.assertEqual(state["position"], 325)
        self.assertEqual(state["listenPosition"], 301)
        self.assertEqual(state["playout"], "ready")
        self.assertNotIn(self.link.url, json.dumps(state))
        self.g.report(NEST, "playing", self.link.url, self.link.sid)
        self.assertEqual((await sample(26))["playout"], "unknown")
        self.assertFalse(self.link.calls)

    async def test_display_reply_cannot_cross_book_bindings_or_authorize_play(self):
        await self.start()
        monitor = self.s.rescue
        with patch.object(monitor, "send"):
            await self.s.check_timer()
            old = monitor.output_probe
        self.assertTrue(old)
        await self.start(OTHER)
        monitor.message("delay", old, 0)
        self.assertIsNone(monitor.playout.output)
        self.assertEqual(monitor.display(), ("waiting", None))
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.link.calls)

    async def test_replace_paused_book_without_echoing_old_book(self):
        await self.paused()
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        self.assertTrue(reply["reuse"])
        await self.s.prepared.opening
        self.speaker_plays()
        await self.event("paused", "playing")
        self.assertEqual(await self.played(), [])
        await self.paused_at_rest()
        result = await self.redeem(reply, OTHER)
        self.assertEqual(result.status, 200)
        self.assertEqual(self.s.current["id"], OTHER["id"])
        self.assertEqual(self.saved(), 610)
        self.assertEqual(await self.played(), [0])
        self.assertFalse(self.link.calls)
        self.assertEqual(self.g.session.original, (self.link.url, self.link.sid))

    async def test_two_taps_cannot_claim_one_selection_twice(self):
        reply = await self.prepare()
        await self.s.prepared.opening
        async with self.remote.lock:
            requests = [asyncio.create_task(self.redeem(reply)) for _ in range(2)]
            await asyncio.sleep(.025)
        responses = await asyncio.gather(*requests)
        self.assertEqual(sorted(r.status for r in responses), [200, 409])
        self.assertEqual((self.go.opened, await self.played()), ([LOAN], [0]))

    async def test_timer_expiry_cancels_waiting_switch(self):
        await self.paused()
        self.s.sleep_until = time.time() + 30
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id, sleepUntil=self.s.sleep_until)
        self.assertTrue(reply["reuse"])
        await self.s.prepared.opening
        self.s.sleep_until = time.time() - 1
        await self.s.check_timer()
        self.assertEqual((await self.redeem(reply, OTHER)).status, 409)
        await self.settled()
        await self.paused_at_rest()
        self.assertEqual(self.saved(), 610)

    async def test_a_ticket_nobody_uses_leaves_the_old_story_at_its_place(self):
        with patch("shelf.TICKET", .4):
            await self.paused()
            self.s.link.bind(None)
            await self.prepare(OTHER)
            await until(lambda: not self.s.prepared)
        await self.settled()
        await self.paused_at_rest()
        # It opens again where it was left.
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual((await self.played(), self.go.opened), ([605], [LOAN, OTHER_LOAN, LOAN]))
        self.assertEqual(self.saved(), 610)

    async def test_timer_follows_ticketed_switch_sample_and_failed_open(self):
        await self.paused()
        self.s.sleep_until = deadline = time.time() + 900
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id, sleepUntil=deadline)
        self.assertEqual((reply["reuse"], reply["sleepUntil"]), (True, deadline))
        self.speaker_plays()
        await self.event("paused", "playing")
        shown = json.loads((await self.redeem(reply, OTHER)).body)
        self.assertEqual((shown["book"]["id"], shown["playing"], shown["sleepUntil"]),
                         (OTHER["id"], True, deadline))
        # The observer learns the same bedtime for the new book's recovery.
        self.assertEqual(self.g.session.title[1], deadline)
        self.lend_sample()
        shown = json.loads((await self.s.play(dict(action="preview", id=BOOK["id"], output=NEST))).body)
        self.assertEqual((shown["book"]["sample"], shown["playing"], shown["sleepUntil"]),
                         (True, True, deadline))
        self.go.answers["checkoutId="] = 409
        failed = await self.s.play(dict(action="loan", id=BOOK["id"], output=NEST))
        self.assertEqual(json.loads(failed.body), {"error": "session"})
        shown = await self.status()
        self.assertEqual((shown["book"]["sample"], shown["playing"], shown["sleepUntil"]), (True, False, deadline))
        self.s.sleep_until -= 901
        await self.s.check_timer()
        self.assertIsNone((await self.status())["sleepUntil"])
        self.assertEqual(self.saved(), 610)

    async def test_changed_cast_cannot_authorize_reuse(self):
        await self.paused()
        self.link.sid = (2,1)
        self.link.cast_state("paused")
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        self.assertFalse(reply["reuse"])
        await self.s.prepared.opening
        self.assertFalse(await self.playing())

    async def test_stop_while_the_next_book_opens_keeps_the_paused_story(self):
        await self.paused()
        self.hold()
        reply = await self.prepare(OTHER, pausedId=self.s.timeline_id)
        await self.asked(2)
        starting = asyncio.create_task(self.redeem(reply, OTHER))
        await asyncio.sleep(.025)
        await asyncio.wait_for(self.s.play(dict(action="stop", output=NEST)), 2)
        self.release()
        self.assertEqual((await starting).status, 409)
        await self.settled()
        await self.paused_at_rest()
        self.assertEqual(self.saved(), 610)

    async def test_a_change_while_the_book_waits_cannot_start_it(self):
        for fault in ("loan", "login", "expiry"):
            with self.subTest(fault=fault):
                await self.s.library(force=True)
                reply = await self.prepare()
                p = self.s.prepared
                await p.opening
                if fault == "loan":
                    self.s.cache[BOOK["id"]] = {**self.s.cache[BOOK["id"]], "loan": "another"}
                elif fault == "login":
                    self.s.clear_library()
                else:
                    self.s.discard(p)
                self.assertEqual((await self.redeem(reply)).status, 409)
                await self.settled()
                self.assertFalse(await self.playing())

    async def test_a_player_that_go_closes_before_play_opens_again_on_the_next_tap(self):
        self.marks.save(BOOK, {"position": 610, "duration": 7200})
        reply = await self.prepare()
        await self.s.prepared.opening
        await self.page.evaluate("document.querySelector('wdb-player-bar').remove()")
        failed = await self.redeem(reply)
        self.assertEqual((failed.status, json.loads(failed.body)), (503, {"error": "player"}))
        self.assertFalse(await self.playing())
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual((await self.played(), self.go.opened), ([605], [LOAN, LOAN]))
        self.assertEqual(self.saved(), 610)

    async def test_five_second_rewind_does_not_reload_current_loan(self):
        await self.paused()
        self.s.paused_at -= 231
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.assertTrue(reply["reuse"])
        self.speaker_plays()
        await self.event("paused", "playing")
        self.assertEqual((await self.redeem(reply)).status, 200)
        self.assertEqual(await self.played(), [0, 605])
        self.assertEqual(self.saved(), 610)
        self.assertEqual(self.go.opened, [LOAN])

    async def test_replacement_during_rewind_never_plays(self):
        await self.paused()
        self.s.paused_at -= 90
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.speaker_plays()
        real = timeline.seek

        async def replace(*args, **kwargs):
            result = await real(*args, **kwargs)
            self.link.sid = (2,1)
            self.link.cast_state("playing")
            return result
        with patch.object(timeline, "seek", replace):
            self.assertEqual((await self.redeem(reply)).status, 409)
        self.assertEqual(await self.played(), [0])
        self.assertEqual(self.saved(), 610)

    async def test_away_while_claim_waits_for_browser_lock(self):
        await self.paused()
        self.s.paused_at -= 90
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.speaker_plays()
        async with self.remote.lock:
            pending = asyncio.create_task(self.redeem(reply))
            await asyncio.sleep(.025)
            away = asyncio.create_task(self.event("playing", "away"))
            await asyncio.sleep(.025)
        self.assertEqual((await pending).status, 409)
        await away
        self.assertEqual(await self.played(), [0])

    async def test_browsing_or_a_missing_book_opens_nothing(self):
        await self.paused()
        self.s.paused_at -= 301
        status = await self.s.books(type("Req", (), {"query": {}})())
        self.assertEqual(json.loads(status.body)["source"], SOURCE)
        self.assertIn("error", await self.prepare({"id": "unavailable"}))
        reply = await self.prepare(pausedId=self.s.timeline_id)
        self.assertFalse(reply["reuse"])
        self.assertEqual(self.go.opened, [LOAN])

    async def test_a_refusal_reaches_the_phone_and_is_not_repeated(self):
        self.go.answers["checkoutId="] = 403
        reply = await self.prepare()
        failed = await self.redeem(reply)
        self.assertEqual((failed.status, json.loads(failed.body)), (409, {"error": "refused"}))
        self.assertEqual((self.go.opened, self.go.count("&edition=")), ([LOAN], 0))
        await self.settled()

    async def test_a_refused_player_is_gone_before_the_next_tap(self):
        self.go.eager = True
        self.go.answers["Devices-add"] = 403
        reply = await self.prepare()
        await until(lambda: self.s.prepared.opening.done())
        await asyncio.gather(*self.s.chores)
        self.assertTrue(self.remote.browser.tab.empty)
        self.assertIsNone(self.s.claim)
        self.assertEqual(await self.page.locator("wdb-player-bar").count(), 0)
        self.assertEqual(json.loads((await self.redeem(reply)).body), {"error": "refused"})

    async def test_a_refusal_after_the_player_is_ready_still_counts(self):
        reply = await self.prepare()
        await self.s.prepared.opening
        self.go.answers["Devices-set_active"] = 403
        await self.page.evaluate("call('Devices-set_active')")
        await until(lambda: self.remote.browser.tab.refused[0])
        with patch("shelf.play_if_current") as play:
            self.assertEqual(json.loads((await self.redeem(reply)).body), {"error": "refused"})
            play.assert_not_called()
        # The next tap asks GO! again.
        self.assertEqual((await self.start()).status, 200)
        self.assertEqual(self.go.opened, [LOAN, LOAN])

    async def refresh(self, **renewed):
        """Another phone updates the shelf. GO! may renew the login on the way."""
        if renewed:
            self.go.sessions.clear()
        stamp = self.s.go.stamp
        await self.s.library(force=True)
        self.assertEqual(self.s.go.stamp != stamp, bool(renewed))
        await asyncio.gather(*self.s.chores)

    async def test_an_updated_shelf_leaves_a_book_on_its_way_alone(self):
        for renewed in ({}, {"renewed": True}):
            with self.subTest(**renewed):
                reply = await self.prepare()
                await self.s.prepared.opening
                loads = self.go.count("/read?")
                await self.refresh(**renewed)
                self.assertEqual((await self.redeem(reply)).status, 200)
                self.assertTrue(await self.playing())
                self.assertEqual(self.go.count("/read?"), loads)
                await self.start(OTHER)

    async def test_a_second_choice_takes_over_the_tab_without_loading_it_again(self):
        await self.prepare()
        await self.s.prepared.opening
        reply = await self.prepare(OTHER)
        self.assertEqual((await self.redeem(reply, OTHER)).status, 200)
        self.assertEqual((self.go.opened, self.go.count("/read?")), ([LOAN, OTHER_LOAN], 1))
        self.assertEqual((self.s.current["id"], await self.played()), (OTHER["id"], [0]))
        self.assertIsNone(self.s.claim)

    async def test_a_player_that_starts_by_itself_waits_for_the_tap(self):
        self.lend_sample()
        self.go.eager = True
        for intent in ("loan", "preview"):
            with self.subTest(intent=intent):
                reply = await self.prepare(intent=intent)
                page = (await self.s.prepared.opening).tab.page
                self.assertEqual(await self.played(page), [0])
                self.assertFalse((await shelf.player_state(page))["playing"])
                self.assertEqual((await self.redeem(reply, intent=intent)).status, 200)
                self.assertTrue(await self.playing())

    async def test_no_play_goes_past_a_question_from_go(self):
        self.marks.save(BOOK, {"position": 610, "duration": 7200})
        reply = await self.prepare()
        await self.s.prepared.opening
        page = self.remote.browser.tab.page
        await page.evaluate("ask('Vil du lytte her?')")
        failed = await self.redeem(reply)
        self.assertEqual((failed.status, json.loads(failed.body)), (409, {"error": "session"}))
        self.assertEqual((await self.played(page), self.saved()), ([], 610))
        # Only another tap opens the book again. GO! can then repeat its question.
        self.assertEqual((await self.redeem(await self.prepare())).status, 200)
        self.assertEqual((await self.played(), self.go.opened), ([605], [LOAN, LOAN]))

    async def test_a_speakers_play_or_a_move_goes_past_no_question_either(self):
        for command in ("speaker", "quick", "seek"):
            with self.subTest(command=command):
                await self.paused()
                played = await self.played()
                if command == "quick":
                    reply = await self.prepare(intent="resume", pausedId=self.s.timeline_id)
                    self.assertTrue(reply["native"])
                if command == "seek":
                    self.speaker_plays()
                    await self.event("paused", "playing")
                    played = await self.played()
                await self.page.evaluate("ask('Vil du lytte her?')")
                if command == "seek":
                    response = await self.seek(900)
                    self.assertEqual(json.loads(response.body), {"error": "session"})
                else:
                    self.speaker_plays()
                    await self.event("paused", "playing")
                self.assertFalse(await self.playing())
                self.assertEqual(await self.played(), played)
                await self.s.check_timer()
                self.assertEqual((await self.start()).status, 200)
                self.assertTrue(await self.playing())
                self.assertEqual(await self.page.locator("[role=dialog]").count(), 0)
                self.link.ready = True
                self.link.replace()

    async def test_an_expired_loan_never_opens(self):
        self.s.cache[BOOK["id"]]["end"] = time.time() - 1
        self.assertEqual(await self.prepare(), {"error": "ended"})
        await self.refuse(dict(action="loan", id=BOOK["id"], output=NEST), 409, "ended")
        self.assertEqual(self.go.opened, [])
        self.assertFalse(self.s.prepared or self.link.calls)

    async def test_a_loan_that_expires_in_the_player_never_goes_on(self):
        for command in ("tap", "ticket", "quick", "rest", "speaker", "restart"):
            with self.subTest(command=command):
                await self.s.library(force=True)
                await self.paused()
                opened, played = self.go.opened, await self.played()
                if command == "ticket":
                    ticket = await self.prepare()
                self.s.cache[BOOK["id"]]["end"] = time.time() - 1
                if command == "tap":
                    await self.refuse(dict(action="resume", output=NEST), 409, "ended")
                elif command == "ticket":
                    self.assertEqual(json.loads((await self.redeem(ticket)).body), {"error": "ended"})
                elif command == "quick":
                    reply = await self.prepare(intent="resume", pausedId=self.s.timeline_id)
                    self.assertNotIn("native", reply)
                elif command == "rest":
                    await self.remote.sleep()
                    ticket = await self.prepare(intent="resume", id=None)
                    await until(lambda: self.s.prepared.opening.done())
                    await self.refuse(dict(action="resume", output=NEST, ticket=ticket["ticket"]), 409, "ended")
                elif command == "restart":
                    await self.refuse(dict(action="restart", id=BOOK["id"], sample=False, output=NEST), 409, "ended")
                if command == "speaker":
                    self.assertFalse((await self.remote.room())["canResume"])
                self.speaker_plays()
                await self.event("paused", "playing")
                self.assertFalse(await self.playing())
                self.assertEqual((self.go.opened, self.saved()), (opened, 610))
                if not self.s.resting:
                    self.assertEqual(await self.played(), played)
                self.link.replace()

    async def test_a_loan_that_ends_while_it_opens_never_starts(self):
        self.hold()
        starting = asyncio.create_task(self.start())
        await self.asked()
        self.s.cache[BOOK["id"]]["end"] = time.time() - 1
        self.release()
        answer = await starting
        self.assertEqual((answer.status, json.loads(answer.body)), (409, {"error": "ended"}))
        self.assertEqual((await self.playing(), await self.played()), (False, []))

    async def test_a_cold_start_gives_the_speaker_ticket_more_time(self):
        self.assertIsNone(self.remote.browser)
        self.hold("/read?")
        reply = await asyncio.wait_for(self.prepare(), 2)
        cold = self.s.prepared.expires - time.monotonic()
        self.release("/read?")
        self.assertEqual((await self.redeem(reply)).status, 200)
        await self.prepare(OTHER)
        warm = self.s.prepared.expires - time.monotonic()
        self.assertAlmostEqual(cold - warm, shelf.COLD, delta=1)


if __name__ == "__main__":
    unittest.main()
