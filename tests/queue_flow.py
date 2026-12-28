"""One real shelf and Firefox, fake GO! loans and an offline Cast observer."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from playback import BOOK, EDITION, OTHER, OTHER_EDITION, NEST
from recovery_flow import until
from startup import StartupFixture
from loans import edition_url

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
        await self.edit(id="unknown", status=409)
        await self.edit(timelineId="stale", status=409)
        await self.edit()
        await self.edit(status=409)
        await self.edit(book=THIRD)
        await self.edit("remove", version=1, status=409)
        await self.edit("remove", timelineId="older", status=409)
        await self.edit("up", status=409)
        await self.edit("down", THIRD, status=409)
        await self.edit("up", THIRD)
        await self.edit("down", THIRD)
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
        await self.edit("up")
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

    async def test_unavailable_first_item_stays_in_place_without_retry_or_skip(self):
        await self.edit()
        await self.edit(book=THIRD)
        await self.finish()
        self.s.cache[OTHER["id"]]["edition"] = THIRD["edition"]
        for _ in range(3):
            await self.s.check_timer()
        self.assertTrue(self.s.queue.failed)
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
