"""Run under the app's Python dependencies, see README. No browser, HA or network."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import web
import main


class IngressTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = Mock(url=main.HOME)
        self.remote = main.Remote(Mock(pages=[self.page]), Mock())
        self.player = main.Player(self.remote.profile)
        self.player.remote = self.remote
        self.request = Mock(path="/", remote="172.30.32.2", headers={"X-Remote-User-Name": "demo"})

    async def page_request(self, request):
        return web.FileResponse(main.HERE / "index.html")

    async def test_no_access_by_username_alone(self):
        self.request.remote = "192.0.2.30"
        with self.assertRaises(web.HTTPForbidden):
            await main.ingress(self.request, self.page_request)

    async def test_service_account_never_allowed(self):
        self.request.headers["X-Remote-User-Name"] = "service-user"
        with self.assertRaises(web.HTTPForbidden):
            await main.ingress(self.request, self.page_request)

    async def test_owner_gets_uncached_shelf(self):
        response = await main.ingress(self.request, self.page_request)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIsInstance(response, web.FileResponse)

    async def test_only_shelf_assets_and_player_actions_are_exposed(self):
        routes = main.application([self.player]).router.routes()
        profile = {"GET": ("", "shelf.js", "shelf.css", "speakers.js", "volume.js", "queue.js", "rooms.js",
                           "status", "books"),
                   "POST": ("login", "speaker", "play", "search", "queue")}
        shared = {("GET", path) for path in ("/", "/rooms", "/idle", "/accounts", "/profiles", "/setup.css",
                                             "/setup.js", "/identity")} | {("POST", "/validate")}
        self.assertEqual({(r.method, r.resource.canonical) for r in routes if r.method != "HEAD"},
                         shared | {(method, "/{id}/" + name) for method, names in profile.items() for name in names})

    async def test_compact_player_pause_is_one_way(self):
        # The compact player's button is excluded from role queries.
        pause = self.page.locator.return_value
        pause.count = AsyncMock(side_effect=[1, 0])
        pause.first.click = AsyncMock()
        pause.first.wait_for = AsyncMock()
        await main.shelf.press_pause(self.page)
        await main.shelf.press_pause(self.page)
        self.page.locator.assert_called_with('button[aria-label="Pause"]:visible')
        pause.first.click.assert_awaited_once()

    async def test_no_cross_site_form_actions(self):
        self.request.content_type = "application/json"
        with self.assertRaises(web.HTTPForbidden):
            await self.remote.speaker(self.request)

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


if __name__ == "__main__":
    unittest.main()
