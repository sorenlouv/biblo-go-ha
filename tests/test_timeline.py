"""Reading and moving the time bar of GO!'s player, in a real Firefox."""
import asyncio
import unittest
from unittest.mock import Mock

from playwright.async_api import Error as BrowserError

from player import Shared
from timeline import Rest, read, seek, shows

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
        async def count():
            await asyncio.sleep(.1)
            looks.append(0)
            return len(looks) > 3
        looks = []
        await shows(Mock(count=count), seconds=.1)
        self.assertEqual(len(looks), 4)
        looks.clear()
        with self.assertRaises(BrowserError):
            await shows(Mock(count=count), seconds=.05)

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


if __name__ == "__main__":
    unittest.main()
