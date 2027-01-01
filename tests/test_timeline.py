"""Reading and moving the time bar of GO!'s player and pressing its button, in a real Firefox."""
import asyncio
from contextlib import contextmanager
from itertools import chain, repeat
import time
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import Error as BrowserError, Locator

from player import Shared
from rescue import play_if_current
from timeline import Rest, press_pause, read, seek, wait_until

# The loan UI seeks to whole-book offsets, including when a chapter is selected.
# This two-hour timeline intentionally rounds the HTML value every 7.2 seconds.
PLAYER = """
<div id="player"></div>
<script>
    const host = document.getElementById("player").attachShadow({mode: "open"});
    host.innerHTML = `
      <button aria-label="Afspil"></button>
      <input type="range" min="0" max="7200" step="7.2" value="3603.5"
             aria-label="Tidsskyder" aria-valuenow="3603.5">`;
    const slider = host.querySelector("input");
    const commits = [];
    let ignore = false;
    slider.onchange = () => {
        if (ignore) return;
        commits.push(slider.valueAsNumber);
        slider.setAttribute("aria-valuenow", slider.value);
    };
</script>
"""


class Timeline(Shared):
    async def asyncSetUp(self):
        await self.start_firefox()
        self.page = await self.firefox.new_page(locale="da-DK", viewport={"width": 412, "height": 740},
                                                service_workers="block")
        self.addAsyncCleanup(self.page.close)
        await self.page.set_content(PLAYER)

    async def test_exact_time_and_context_across_hour_boundary(self):
        point = await read(self.page)
        self.assertEqual(point, {"position": 3603.5, "duration": 7200})
        self.assertNotEqual(await self.page.evaluate("slider.valueAsNumber"), point["position"])
        self.assertTrue(await seek(self.page, point))
        self.assertEqual(await self.page.evaluate("commits"), [3598.5])
        self.assertEqual(await self.page.evaluate("slider.step"), "7.2")
        self.assertEqual((await read(self.page))["position"], 3598.5)
        self.assertTrue(await seek(self.page, {"position": 3, "duration": 7200}))
        self.assertEqual((await read(self.page))["position"], 0)

    async def test_long_recording_with_delayed_change_handler(self):
        await self.page.evaluate("""() => {
            slider.max = "36000"; slider.step = "36";
            const change = slider.onchange;
            slider.onchange = () => setTimeout(change, 90);
        }""")
        self.assertTrue(await seek(self.page, {"duration":36000, "position":17394.75}))
        self.assertEqual(await self.page.evaluate("commits"), [17389.75])
        self.assertEqual(await self.page.evaluate("slider.step"), "36")

    async def test_a_busy_firefox_does_not_use_up_the_time_go_has_to_react(self):
        async def look():
            await asyncio.sleep(.1)
            looks.append(0)
            return len(looks) > 3
        looks = []
        await wait_until(look, .1)
        self.assertEqual(len(looks), 4)
        looks.clear()
        with self.assertRaises(BrowserError):
            await wait_until(look, .05)

    async def test_invalid_or_different_timeline_is_not_moved(self):
        for point in (None, {}, {"duration": 7200, "position": 8000},
                      {"duration": 7200, "position": float("nan")},
                      {"duration": True, "position": 0}, {"duration": 7210, "position": 3}):
            self.assertFalse(await seek(self.page, point))
        await self.page.evaluate("slider.disabled = true")
        self.assertFalse(await seek(self.page, await read(self.page)))
        self.assertEqual(await self.page.evaluate("commits"), [])

    async def test_new_player_can_mount_late(self):
        point = await read(self.page)
        await self.page.evaluate("slider.max = '0'")
        self.assertEqual((await read(self.page))["duration"], 0)
        await self.page.evaluate("""() => {
            slider.max = "7200";
            host.querySelector("button").setAttribute("aria-disabled", "true");
        }""")
        self.assertEqual((await read(self.page))["duration"], 0)
        await self.page.evaluate("""setTimeout(() => {
            host.querySelector("button").setAttribute("aria-disabled", "false");
        }, 180)""")
        self.assertTrue(await seek(self.page, point))
        await self.page.evaluate("slider.removeAttribute('aria-valuenow')")
        self.assertEqual((await read(self.page))["duration"], 0)

    async def test_ignored_input_is_not_success(self):
        await self.page.evaluate("ignore = true")
        self.assertFalse(await seek(self.page, {"position": 700, "duration": 7200}))
        self.assertEqual((await read(self.page))["position"], 3603.5)

    async def test_a_story_without_its_player_can_still_be_read_and_moved(self):
        story = Rest(3603.5, 7200)
        self.assertEqual(await read(story), {"position": 3603.5, "duration": 7200})
        self.assertTrue(await seek(story, {"position": 700, "duration": 7203}))
        self.assertEqual(await read(story), {"position": 695, "duration": 7200})
        self.assertTrue(await seek(story, {"position": 3, "duration": 7200}))
        for point in (None, {}, {"duration": 7200, "position": 8000}, {"duration": 7300, "position": 3},
                      {"duration": 7200, "position": float("nan")}):
            self.assertFalse(await seek(story, point))
        self.assertEqual((await read(story))["position"], 0)


class Button(Shared):
    """GO! has one button for Play and Pause. Its label changes a moment after a press, and two presses cancel out."""

    async def asyncSetUp(self):
        await self.start_firefox()
        self.page = await self.firefox.new_page()
        self.addAsyncCleanup(self.page.close)
        await self.page.set_content("""<button aria-label="Pause">GO!</button><script>
            const button = document.querySelector("button");
            let playing = true, clicks = 0, presses = 0, deaf = false, busy = 0;
            const show = () => { button.ariaLabel = playing ? "Pause" : "Afspil"; };
            button.onclick = () => {
                clicks++;
                if (deaf || button.ariaDisabled === "true") return;
                presses++;
                playing = !playing;
                setTimeout(show, 60);
            };
        </script>""")

    async def story(self, presses, playing):
        self.assertEqual(await self.page.evaluate("[presses, playing]"), [presses, playing])

    @contextmanager
    def between(self, change):
        """Change the page after Playwright has found the button, and before it uses it."""
        async def evaluate_all(locator, function, argument=None):
            found = await self.page.evaluate_handle("controls => controls", await locator.element_handles())
            await self.page.evaluate(change)
            return await found.evaluate(function, argument)
        with patch.object(Locator, "evaluate_all", evaluate_all):
            yield

    async def test_a_press_on_pause_never_starts_a_story_that_has_just_stopped(self):
        with self.between("() => { playing = false; show(); }"):
            await press_pause(self.page)
        await self.story(0, False)

    async def test_a_press_on_play_never_stops_a_story_that_has_just_begun(self):
        await self.page.evaluate("() => { playing = false; show(); }")
        with self.between("() => { playing = true; show(); }"), self.assertRaises(InterruptedError):
            await play_if_current(self.page, None)
        await self.story(0, True)

    async def test_the_button_of_a_player_that_has_just_closed_is_left_alone(self):
        for press, label in ((press_pause, "Pause"), (lambda page: play_if_current(page, None), "Afspil")):
            with self.subTest(label=label):
                await self.page.evaluate("""label => {
                    document.body.append(button);
                    button.ariaLabel = label;
                }""", label)
                with self.between("button.remove()"):
                    await asyncio.gather(press(self.page), return_exceptions=True)
                await self.story(0, True)

    async def test_presses_on_pause_do_not_cancel_out(self):
        await asyncio.gather(*(press_pause(self.page) for _ in range(2)))
        await self.story(1, False)

    async def test_a_new_press_on_pause_waits_for_an_abandoned_one(self):
        first = asyncio.create_task(press_pause(self.page))
        while not await self.page.evaluate("presses"):
            pass
        first.cancel()
        await press_pause(self.page)
        await self.story(1, False)

    async def test_a_pause_soon_after_an_abandoned_one_and_play_counts(self):
        first = asyncio.create_task(press_pause(self.page))
        while not await self.page.evaluate("presses"):
            pass
        first.cancel()
        await self.page.get_by_role("button", name="Afspil").wait_for()
        await play_if_current(self.page, None)
        await self.story(2, True)
        await press_pause(self.page)
        await self.story(3, False)

    async def test_pause_waits_for_a_button_that_cannot_be_pressed_yet(self):
        for count, off in enumerate(("disabled", "aria-disabled"), 1):
            with self.subTest(off=off):
                await self.page.evaluate("""off => {
                    playing = true;
                    show();
                    button.setAttribute(off, "true");
                    setTimeout(() => button.removeAttribute(off), 200);
                }""", off)
                await press_pause(self.page)
                await self.story(count, False)

    async def test_only_a_new_label_shows_that_go_has_reacted(self):
        # GO! can write the same label once more on its way to the next one.
        await self.page.evaluate("button.addEventListener('click', () => { button.ariaLabel = 'Pause'; })")
        await asyncio.gather(*(press_pause(self.page) for _ in range(2)))
        await self.story(1, False)
        await play_if_current(self.page, None)
        await press_pause(self.page)
        await self.story(3, False)

    async def test_an_abandoned_press_does_not_count_for_the_next_button(self):
        await self.page.evaluate("deaf = true")
        first = asyncio.create_task(press_pause(self.page))
        while not await self.page.evaluate("clicks"):
            pass
        first.cancel()
        # GO! shows another player, which takes a moment to be ready.
        await self.page.evaluate("""() => {
            const next = button.cloneNode(true);
            next.onclick = () => { presses++; next.ariaLabel = "Afspil"; };
            next.disabled = true;
            setTimeout(() => { next.disabled = false; }, 200);
            button.replaceWith(next);
        }""")
        await press_pause(self.page)
        await self.story(1, True)

    async def test_a_press_on_play_that_comes_late_is_only_made_if_still_wanted(self):
        for wanted in (False, True):
            with self.subTest(wanted=wanted):
                await self.page.evaluate("() => { playing = false; show(); busy = 300; }")
                check = AsyncMock(side_effect=chain([None], repeat(None if wanted else InterruptedError)))
                # Firefox is busy just before the first press.
                with patch("rescue.PERMISSION", .2), self.between(
                        "() => { for (const end = performance.now() + busy; performance.now() < end;); busy = 0; }"):
                    await asyncio.gather(play_if_current(self.page, None, check), return_exceptions=True)
                self.assertGreater(check.await_count, 1)
                await self.story(int(wanted), wanted)

    async def test_play_is_only_asked_for_again_while_it_may_still_start(self):
        await self.page.evaluate("() => { playing = false; show(); }")
        for name, check, deadline in (("nobody can tell whether it is wanted", None, None),
                                      ("the sleep timer has run out", AsyncMock(), time.time() - 1)):
            with self.subTest(name), patch("rescue.PERMISSION", -1), self.assertRaises(InterruptedError):
                await asyncio.wait_for(play_if_current(self.page, deadline, check), 1)
        with patch.multiple("rescue", PERMISSION=-1, PATIENCE=.3), self.assertRaises(InterruptedError):
            await asyncio.wait_for(play_if_current(self.page, None, check), 2)
        self.assertGreater(check.await_count, 2)
        await self.story(0, False)

    async def test_a_press_on_pause_that_go_has_ignored_is_repeated(self):
        await self.page.evaluate("deaf = true")
        with patch("timeline.ALLOWANCE", .5):
            with self.assertRaises(BrowserError):
                await press_pause(self.page)
            await self.page.evaluate("deaf = false")
            await press_pause(self.page)
        await self.story(1, False)


if __name__ == "__main__":
    unittest.main()
