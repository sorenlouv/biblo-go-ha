"""Private shelf, playback and timer. Only synthetic titles, no HA or library access."""
import asyncio
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import web
import loans
from shelf import Shelf


BOOK = {"id": "work-of:870970-basis:1001", "title": "En fortælling", "author": "A",
        "cover": "https://example.net/private", "loanId": "never-share"}


class LibraryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = Mock()
        self.player.locator.return_value.first.count = AsyncMock(return_value=0)
        self.reader = Mock(close=AsyncMock())
        self.remote = Mock(page=self.player, lock=asyncio.Lock(), status=AsyncMock(return_value=web.json_response({})))
        self.remote.source = "vban_receiver--Example://audio_source/main"
        self.remote.context.pages = [self.player]
        self.remote.context.new_page = AsyncMock(return_value=self.reader)
        self.remote.input_data = AsyncMock(side_effect=lambda body: body)
        self.shelf = Shelf(self.remote)

    async def test_no_private_fields_and_concurrent_reads_share_one_tab(self):
        async def read(page):
            self.assertIs(page, self.reader)
            self.assertIs(self.remote.page, self.player)
            await asyncio.sleep(.01)
            return [BOOK]
        with patch("loans.get_loans", side_effect=read) as lookup:
            a, b = await asyncio.gather(self.shelf.library(), self.shelf.library())
            self.assertEqual(a, b)
            self.assertEqual((await self.shelf.library())[0]["cover"], "")
            self.assertNotIn("loanId", a[0])
            self.assertNotIn("private", json.dumps(a))
            self.reader.close.assert_awaited_once()
            lookup.assert_awaited_once()

    async def test_cold_shelf_shares_guest_check_only_while_in_flight(self):
        async def guest(page):
            await asyncio.sleep(.01)
            raise loans.LoanError("login")
        with patch("loans.get_loans", side_effect=guest) as lookup:
            _, result = await asyncio.gather(self.shelf.warm(), self.shelf.books(Mock(query={})))
            self.assertEqual(json.loads(result.body), {"error": "login"})
            lookup.assert_awaited_once()
        with patch("loans.get_loans", return_value=[BOOK]) as lookup:
            self.assertEqual((await self.shelf.library())[0]["id"], BOOK["id"])
            lookup.assert_awaited_once()

    async def test_empty_shelf_is_not_cached_and_edition_is_server_only(self):
        pid = "870970-basis:1003"
        with patch("loans.get_loans", side_effect=[[], [{**BOOK, "edition": pid}]]):
            self.assertEqual(await self.shelf.library(), [])
            response = await self.shelf.books(Mock(query={}))
        self.assertNotIn(pid, response.text)
        self.assertEqual(json.loads(response.body)["books"][0]["id"], BOOK["id"])
        with patch("loans.open_loan") as open_loan, patch("shelf.press_play"), patch("shelf.press_pause"):
            await self.shelf.play({"action":"loan","id":BOOK["id"], "edition":"bogus"})
            open_loan.assert_awaited_once_with(self.player, BOOK["id"], pid)
        self.shelf.clear_library()
        self.assertFalse(self.shelf.editions)
        self.assertIsNone(self.shelf.cache)

    async def test_stale_list_immediate_then_expired_login_clears(self):
        self.shelf.cache = [BOOK]
        self.shelf.refresh_at = time.monotonic() - 181
        response = await self.shelf.books(Mock(query={}))
        self.assertTrue(json.loads(response.body)["refresh"])
        self.remote.context.new_page.assert_not_called()
        with patch("loans.get_loans", side_effect=loans.LoanError("login")):
            response = await self.shelf.books(Mock(query={"refresh": "1"}))
        self.assertEqual(json.loads(response.body), {"error":"login"})
        self.assertIsNone(self.shelf.cache)
        self.reader.close.assert_awaited_once()

    async def test_unknown_book_and_loan_not_in_shelf_cannot_start(self):
        self.shelf.suggestions[BOOK["id"]] = BOOK
        with patch("loans.open_loan") as open_loan:
            for book_id in ["https://example.net", None, BOOK["id"]]:
                result = await self.shelf.play({"action":"loan", "id":book_id})
                self.assertGreaterEqual(result.status, 400)
            open_loan.assert_not_called()
        self.player.goto.assert_not_called()

    async def test_stop_during_start_does_not_press_play(self):
        self.shelf.cache = [BOOK]
        wait = asyncio.Event()
        async def opened(*args):
            wait.set()
            await asyncio.sleep(.01)
        with patch("loans.open_loan", side_effect=opened), patch("shelf.press_play") as play, \
                patch("shelf.press_pause"):
            start = asyncio.create_task(self.shelf.play({"action":"loan","id":BOOK["id"]}))
            await asyncio.wait_for(wait.wait(), 1)
            await self.shelf.play({"action":"stop"})
            await start
            play.assert_not_called()

    async def test_book_start_and_resume_never_repeat_checkout(self):
        self.shelf.cache = [BOOK]
        with patch("loans.open_loan") as open_loan, patch("shelf.press_play") as play, \
                patch("shelf.press_pause"), patch("shelf.player_state", return_value={
                    "loaded":True, "playing":False, "position":15, "duration":600}):
            for _ in range(2):
                await self.shelf.play({"action":"loan","id":BOOK["id"]})
            open_loan.assert_awaited_once_with(self.player, BOOK["id"], None)
            self.assertEqual(play.await_count, 2)

    async def test_timer_pauses_on_host_and_stop_cancels(self):
        with patch("shelf.press_pause") as pause, patch("shelf.player_state", return_value={"loaded":True}):
            for mins in (True, -3, 5, "12", 90):
                self.assertEqual((await self.shelf.play({"action":"timer","minutes":mins})).status,400)
            await self.shelf.play({"action":"timer","minutes":15})
            await self.shelf.check_timer()
            pause.assert_not_called()
            self.shelf.sleep_until -= 901
            await self.shelf.check_timer()
            await self.shelf.check_timer()
            pause.assert_awaited_once_with(self.player)
            self.assertIsNone(self.shelf.sleep_until)
            await self.shelf.play({"action":"timer","minutes":15})
            await self.shelf.play({"action":"stop"})
            self.assertIsNone(self.shelf.sleep_until)


if __name__ == "__main__":
    unittest.main()
