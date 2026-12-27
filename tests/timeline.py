"""Isolated Firefox tests."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from playwright.async_api import async_playwright
from timeline import read, seek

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


class Timeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        browser = await pw.firefox.launch(headless=True, firefox_user_prefs={
            "media.volume_scale": "0.0", "media.peerconnection.enabled": False,
        })
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page(locale="da-DK", viewport={"width": 412, "height": 740},
                                           service_workers="block")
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

if __name__ == "__main__":
    unittest.main()
