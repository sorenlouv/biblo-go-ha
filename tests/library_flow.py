"""Private shelf, playback and timer. Only synthetic titles, no HA or library access."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import web
import loans
from shelf import Shelf
from settings import PLAYERS


BOOK = {"id": "work-of:870970-basis:1001", "title": "En fortælling", "author": "A",
        "cover": "https://example.net/private", "loanId": "never-share", "edition": "870970-basis:1003"}
LOANS = {BOOK["id"]: BOOK}


class LibraryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = Mock()
        self.player.locator.return_value.count = AsyncMock(return_value=0)
        self.player.locator.return_value.first.count = AsyncMock(return_value=0)
        self.player.locator.return_value.first.wait_for = AsyncMock()
        self.reader = Mock(close=AsyncMock())
        self.reader.evaluate = AsyncMock(return_value=["Liv Søndergaard", time.time() + 86400])
        self.remote = Mock(page=self.player, lock=asyncio.Lock(), status=AsyncMock(return_value=web.json_response({})))
        self.remote.context.pages = [self.player]
        self.remote.context.new_page = AsyncMock(return_value=self.reader)
        self.remote.context.cookies = AsyncMock(return_value=[dict(name="SSESSexample", value="secret", expires=-1)])
        self.remote.context.add_cookies = AsyncMock()
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("settings.HOMES", Path(home)))
        Path(home, "1").mkdir()
        self.remote.input_data = AsyncMock(side_effect=lambda body: body)
        self.shelf = Shelf(self.remote, Mock())

    async def test_no_private_fields_and_concurrent_reads_share_one_tab(self):
        async def read(page):
            self.assertIs(page, self.reader)
            self.assertIs(self.remote.page, self.player)
            await asyncio.sleep(.01)
            return LOANS.copy()
        with patch("loans.get_loans", side_effect=read) as lookup:
            a, b = await asyncio.gather(*(self.shelf.books(Mock(query={})) for _ in range(2)))
            self.assertEqual(a.body, b.body)
            self.assertEqual(json.loads(a.body)["books"][0]["cover"], "")
            self.assertEqual(self.shelf.account.load()["name"], "Liv Søndergaard")
            self.assertNotIn("Liv", a.text)
            self.assertNotIn("loanId", a.text)
            self.assertNotIn("private", a.text)
            self.assertNotIn("edition", a.text)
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
        with patch("loans.get_loans", return_value=LOANS.copy()) as lookup:
            await self.shelf.library()
            self.assertIn(BOOK["id"], self.shelf.cache)
            lookup.assert_awaited_once()

    async def test_account_change_invalidates_in_flight_guest_or_loan_result(self):
        for guest in (True, False):
            with self.subTest(guest=guest):
                self.shelf.clear_library()
                opened, release = asyncio.Event(), asyncio.Event()

                async def read(page):
                    opened.set()
                    await release.wait()
                    if guest:
                        raise loans.LoanError("login")
                    return LOANS.copy()

                with patch("loans.get_loans", side_effect=read):
                    earlier = asyncio.create_task(self.shelf.warm())
                    await asyncio.wait_for(opened.wait(), 1)
                    self.shelf.clear_library()
                    release.set()
                    await earlier
                self.assertFalse(self.shelf.cache)
                self.assertIsNone(self.shelf.account.load())
                self.remote.context.add_cookies.assert_not_awaited()
                self.assertFalse(self.shelf.guest_at)
                with patch("loans.get_loans", return_value=LOANS.copy()) as latest:
                    response = await self.shelf.books(Mock(query={}))
                    self.assertEqual(response.status, 200)
                    latest.assert_awaited_once()
                self.remote.context.add_cookies.reset_mock()

    async def test_empty_shelf_is_not_cached_and_edition_is_server_only(self):
        pid = BOOK["edition"]
        with patch("loans.get_loans", side_effect=[{}, LOANS.copy()]):
            await self.shelf.library()
            self.assertFalse(self.shelf.cache)
            response = await self.shelf.books(Mock(query={}))
        self.assertNotIn(pid, response.text)
        self.assertEqual(json.loads(response.body)["books"][0]["id"], BOOK["id"])
        with patch("loans.open_loan") as open_loan, patch("shelf.play_if_current"), patch("shelf.press_pause"):
            await self.shelf.play({"action":"loan", "output":PLAYERS[0],"id":BOOK["id"], "edition":"bogus"})
            open_loan.assert_awaited_once_with(self.player, BOOK["id"], pid, navigated=False, check=ANY)
        self.assertNotIn("edition", self.shelf.current)
        self.assertNotIn("loanId", self.shelf.current)
        self.shelf.clear_library()
        self.assertFalse(self.shelf.cache)

    async def test_stale_list_immediate_then_expired_login_clears(self):
        self.shelf.cache = LOANS.copy()
        self.shelf.account.save(dict(name="Liv", expires=None))
        self.shelf.refresh_at = time.monotonic() - 181
        response = await self.shelf.books(Mock(query={}))
        self.assertTrue(json.loads(response.body)["refresh"])
        self.remote.context.new_page.assert_not_called()
        with patch("loans.get_loans", side_effect=loans.LoanError("login")):
            response = await self.shelf.books(Mock(query={"refresh": "1"}))
        self.assertEqual(json.loads(response.body), {"error":"login"})
        self.assertFalse(self.shelf.cache)
        self.assertIsNone(self.shelf.account.load())
        self.reader.close.assert_awaited_once()

    async def test_login_is_kept_until_the_library_says_guest(self):
        # GO! shows loans that this app cannot match. Somebody is still signed in.
        with patch("loans.get_loans", side_effect=loans.LoanError("unmatched")), self.assertRaises(loans.LoanError):
            await self.shelf.library()
        self.assertEqual(self.shelf.account.load()["name"], "Liv Søndergaard")
        self.remote.context.add_cookies.assert_awaited_once()
        with patch("loans.get_loans", return_value=LOANS.copy()):
            await self.shelf.library()
        cookie, = self.remote.context.add_cookies.await_args.args[0]
        self.assertEqual((cookie["name"], cookie["value"]), ("SSESSexample", "secret"))
        self.assertGreater(cookie["expires"], time.time() + 7 * 86400)
        self.reader.evaluate.side_effect = TimeoutError
        with patch("loans.get_loans", return_value=LOANS.copy()):
            await self.shelf.library(force=True)
        self.assertEqual(self.shelf.account.load()["name"], "Liv Søndergaard")
        for error in (loans.LoanError("unmatched"), TimeoutError()):
            with patch("loans.get_loans", side_effect=error), self.assertRaises(type(error)):
                await self.shelf.library(force=True)
            self.assertEqual(self.shelf.account.load()["name"], "Liv Søndergaard")
        with patch("loans.get_loans", side_effect=loans.LoanError("login")), self.assertRaises(loans.LoanError):
            await self.shelf.library(force=True)
        self.assertIsNone(self.shelf.account.load())

    async def test_an_ended_login_is_neither_shown_nor_kept(self):
        for end in (0, time.time() - 1):
            self.reader.evaluate.return_value = ["Liv Søndergaard", end]
            with patch("loans.get_loans", return_value=LOANS.copy()):
                await self.shelf.library(force=True)
            self.assertIsNone(self.shelf.account.load())
        self.remote.context.add_cookies.assert_not_awaited()

    async def test_start_requires_a_configured_speaker_and_explicit_intent(self):
        self.shelf.cache = LOANS.copy()
        for output in (None, "manual", "media_player.unconfigured"):
            for action in ("prepare", "loan", "preview", "resume", "restart"):
                result = await self.shelf.play(dict(action=action, output=output, id=BOOK["id"], intent="loan"))
                self.assertEqual(result.status, 400)
                self.assertEqual(json.loads(result.body)["error"], "speaker")
        result = await self.shelf.play(dict(action="prepare", output=PLAYERS[0]))
        self.assertEqual(result.status, 400)
        self.assertEqual(json.loads(result.body)["error"], "action")
        self.assertIsNone(self.shelf.prepared)
        self.player.goto.assert_not_called()

    async def test_unknown_book_and_loan_not_in_shelf_cannot_start(self):
        self.shelf.suggestions[BOOK["id"]] = BOOK
        with patch("loans.open_loan") as open_loan:
            for book_id in ["https://example.net", None, BOOK["id"]]:
                result = await self.shelf.play({"action":"loan", "output":PLAYERS[0], "id":book_id})
                self.assertGreaterEqual(result.status, 400)
            open_loan.assert_not_called()
        self.player.goto.assert_not_called()

    async def test_stop_during_start_does_not_press_play(self):
        self.shelf.cache = LOANS.copy()
        wait = asyncio.Event()
        async def opened(*args, **kwargs):
            wait.set()
            await asyncio.sleep(.01)
        with patch("loans.open_loan", side_effect=opened), patch("shelf.play_if_current") as play, \
                patch("shelf.press_pause"):
            start = asyncio.create_task(self.shelf.play({"action":"loan", "output":PLAYERS[0],"id":BOOK["id"]}))
            await asyncio.wait_for(wait.wait(), 1)
            await self.shelf.play({"action":"stop"})
            await start
            play.assert_not_called()

    async def test_book_start_and_resume_never_repeat_checkout(self):
        self.shelf.cache = LOANS.copy()
        with patch("loans.open_loan") as open_loan, patch("shelf.play_if_current") as play, \
                patch("shelf.press_pause"), patch("shelf.player_state", return_value={
                    "loaded":True, "playing":False, "position":15, "duration":600}):
            for _ in range(2):
                await self.shelf.play({"action":"loan", "output":PLAYERS[0],"id":BOOK["id"]})
            open_loan.assert_awaited_once_with(self.player, BOOK["id"], BOOK["edition"], navigated=False, check=ANY)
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
