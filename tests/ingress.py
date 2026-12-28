"""Run under the app's Python dependencies, see README. No browser, HA or network."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import web
import main


class IngressTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = Mock(url=main.HOME)
        self.page.evaluate = AsyncMock(return_value=True)
        self.page.keyboard.insert_text = AsyncMock()
        self.page.screenshot = AsyncMock(return_value=b"frame")
        options = json.dumps({"users": ["owner"], "source": "uri"})
        with patch.object(Path, "read_text", return_value=options):
            self.remote = main.Remote(Mock(pages=[self.page]))
        self.request = Mock(remote="172.30.32.2", headers={"X-Remote-User-Name": "owner"})

    async def test_no_access_by_username_alone(self):
        self.request.remote = "192.0.2.30"
        with self.assertRaises(web.HTTPForbidden):
            await self.remote.ingress(self.request, self.remote.frame)

    async def test_service_account_never_allowed(self):
        self.request.headers["X-Remote-User-Name"] = "service-user"
        with self.assertRaises(web.HTTPForbidden):
            await self.remote.ingress(self.request, self.remote.frame)
        self.page.screenshot.assert_not_called()

    async def test_owner_gets_uncached_pixels_only(self):
        response = await self.remote.ingress(self.request, self.remote.frame)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Biblo-Input"], "1")
        self.assertEqual(response.body, b"frame")
        self.assertEqual(response.content_type, "image/jpeg")

    async def test_compact_player_pause_is_one_way(self):
        # The compact player's button is excluded from role queries.
        pause = self.page.locator.return_value
        pause.count = AsyncMock(side_effect=[1, 0])
        pause.first.click = AsyncMock()
        pause.first.wait_for = AsyncMock()
        await self.remote.perform({"action": "pause"})
        await self.remote.perform({"action": "pause"})
        self.page.locator.assert_called_with('button[aria-label="Pause"]:visible')
        pause.first.click.assert_awaited_once()

    async def test_no_cross_site_form_actions(self):
        self.request.content_type = "application/json"
        with self.assertRaises(web.HTTPForbidden):
            await self.remote.control(self.request)

    async def test_speaker_requires_the_configured_pair(self):
        self.request.content_type = "application/json"
        self.request.headers["X-Biblo"] = "1"
        player = next(iter(main.TARGETS))
        ma_id, cast_uuid = main.TARGETS[player]
        pair = dict(player=player, cast=main.NATIVE[player], ma_id=ma_id, cast_uuid=cast_uuid)
        for key in [None, *pair]:
            data = {**pair, key:"other"} if key else pair
            self.request.json = AsyncMock(return_value=data)
            response = await self.remote.speaker(self.request)
            self.assertEqual(json.loads(response.body), {"matched": key is None})

    async def test_send_text_only_with_focus_on_approved_page(self):
        text = {"action": "text", "text": "test"}
        self.page.evaluate.return_value = False
        with self.assertRaises(web.HTTPConflict):
            await self.remote.perform(text)
        self.page.evaluate.return_value = True
        self.page.url = "https://example.net/"
        with self.assertRaises(web.HTTPConflict):
            await self.remote.perform(text)
        self.page.keyboard.insert_text.assert_not_called()
        self.page.url = "https://login.bib.dk/"
        await self.remote.perform(text)
        self.page.keyboard.insert_text.assert_awaited_once_with(text["text"])


if __name__ == "__main__":
    unittest.main()
