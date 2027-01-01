"""How GO!'s page opens books, in a real tab against the offline GO!."""
import asyncio
from contextlib import nullcontext
import time
import unittest
from unittest.mock import Mock, patch

from playwright.async_api import Error as BrowserError

from go import SDK
from player import BOOK, LOAN, OTHER, OTHER_LOAN, PlayerFixture, until
from browser import _OPEN, FRESH, SLOW, WAITING, Tab
from catalogue import work_url
from errors import ShelfError
import timeline


class TabFixture(PlayerFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tab = await self.remote.wake().ready()

    async def open(self, book=BOOK, *, sample=False, fine=True):
        async with self.tab.lock:
            await self.tab.open((self.s.suggestions if sample else self.s.cache)[book["id"]], sample)
            self.tab.clean = fine

    async def load(self):
        async with self.tab.lock:
            await self.tab.load()

    async def fails(self, code, book=BOOK, **options):
        with self.assertRaises(ShelfError) as failed:
            await self.open(book, **options)
        self.assertEqual(failed.exception.code, code)
        self.assertFalse(self.tab.clean)

    @property
    def loads(self):
        """How often Firefox has loaded the waiting page, and the page of a book."""
        return self.go.count("/read?"), self.go.count("&edition=")

    async def place(self):
        return (await timeline.read(self.page))["position"]


class Opening(TabFixture):
    async def test_loans_open_in_the_waiting_page_without_loading_it_again(self):
        self.assertTrue(self.tab.empty)
        await self.open()
        self.assertEqual((self.page.url, self.go.opened, await self.played()), (WAITING, [LOAN], []))
        self.assertFalse(self.tab.empty)
        self.go.recordings[OTHER_LOAN]["start"] = 42
        await self.open(OTHER)
        self.assertEqual((self.go.opened, self.loads, await self.place()), ([LOAN, OTHER_LOAN], (1, 0), 42))
        self.assertEqual(await self.page.locator("wdb-player-bar").count(), 1)

    async def test_a_page_that_cannot_open_the_loan_loads_first(self):
        # There was trouble with the player of this loan.
        await self.open()
        await self.open()
        self.assertEqual((self.go.opened, self.loads), ([LOAN, LOAN], (2, 0)))
        # Something went wrong with the last book.
        await self.open(OTHER, fine=False)
        await self.open()
        self.assertEqual(self.loads, (3, 0))
        # The login on an old page may have ended.
        self.tab.loaded -= FRESH + 1
        await self.open(OTHER)
        self.assertEqual(self.loads, (4, 0))
        # GO! has left the page.
        await self.page.goto(work_url(BOOK["id"]))
        await self.open()
        self.assertEqual((self.loads, self.page.url), ((5, 0), WAITING))

    async def test_a_player_that_needs_a_moment_is_only_ready_once_it_can_play(self):
        self.go.recordings[LOAN].update(wait=600, start=77)
        began = time.monotonic()
        await self.open()
        self.assertGreater(time.monotonic() - began, .55)
        self.assertEqual(await self.place(), 77)

    async def test_a_player_that_is_never_ready_makes_way_for_the_button(self):
        await self.page.evaluate("() => { open_loan = async () => mount({seconds: 9, start: 0, wait: 1e6}); }")
        with patch("browser.QUICK_MS", 300):
            await self.open()
        self.assertEqual(self.loads, (1, 1))
        self.assertIn("GO! opens loans from the page of each book for now (its player is not ready).", self.log)

    async def test_a_player_that_has_come_gets_more_time_than_one_that_has_not(self):
        await self.page.evaluate("() => { open_loan = async () => mount({seconds: 9, start: 0, wait: 1200}); }")
        with patch("browser.QUICK_MS", 1500):
            await self.open()
        self.assertEqual(self.loads, (1, 0))
        await self.page.evaluate("() => { open_loan = async () => {}; }")
        began = time.monotonic()
        found = await self.page.evaluate(_OPEN, {"address": "?loanId=" + OTHER_LOAN, "limit": 3000})
        self.assertEqual(found, "no player came")
        self.assertAlmostEqual(time.monotonic() - began, 2, delta=.7)

    async def test_an_error_on_the_page_ends_the_attempt_at_once(self):
        await self.page.evaluate("() => { history.pushState = () => { throw Error('not now'); }; }")
        with self.assertRaises(BrowserError):
            async with asyncio.timeout(2):
                await self.open()
        self.assertEqual((self.tab.clean, self.loads, Tab.slow), (False, (1, 0), 0))

    async def test_an_old_player_that_stays_is_never_taken_for_the_new_one(self):
        await self.open()
        await self.page.evaluate("""() => {
            customElements.get("wdb-player-bar").prototype.close = undefined;
            open_loan = async () => {};
        }""")
        self.go.recordings[OTHER_LOAN]["start"] = 42
        with patch("browser.QUICK_MS", 300):
            await self.open(OTHER)
        self.assertEqual((self.go.opened, self.loads, await self.place()), ([LOAN, OTHER_LOAN], (1, 1), 42))

    async def test_a_refusal_ends_the_attempt_without_trying_another_way(self):
        for silent in (False, True):  # GO! does not always say anything about it.
            self.go.silent = silent
            for part, status in (("checkoutId=", 403), ("checkoutId=", 401), ("Devices-add", 403), ("Devices-add", 401)):
                with self.subTest(silent=silent, part=part, status=status):
                    self.go.answers = {part: status}
                    await self.load()
                    self.go.asked.clear()
                    await self.fails("refused")
                    self.assertEqual((self.loads, Tab.slow), ((0, 0), 0))
                    self.assertLessEqual(set(self.go.opened), {LOAN})
        # The next explicit choice asks GO! again.
        self.go.answers = {}
        await self.open()
        self.assertEqual(self.go.opened[-1], LOAN)

    async def test_a_player_that_renews_its_own_login_is_no_refusal(self):
        self.go.outdated = 1
        await self.open()
        self.assertEqual((self.go.count("Devices-add"), self.go.opened, self.loads), (2, [LOAN], (1, 0)))

    async def test_a_refusal_counts_even_when_a_player_appears(self):
        self.go.eager = True
        await self.load()
        self.go.answers = {"Devices-add": 403}
        await self.fails("refused")
        self.assertEqual((await self.page.locator("wdb-player-bar").count(), self.loads[1]), (1, 0))

    async def test_a_player_that_may_not_note_the_opening_still_plays(self):
        self.go.answers = {"Checkouts-update_last_opened": 403}
        gate = self.go.gates["checkoutId="] = asyncio.Event()
        opening = asyncio.create_task(self.open())
        await until(lambda: self.tab.refused[0])
        gate.set()
        await opening
        self.tab.stop(ready=True)
        self.assertEqual((self.go.opened, self.loads, Tab.slow), ([LOAN], (1, 0), 0))
        # Without a player it may be the reason, so do not try another way.
        gate.clear()
        await self.fails("refused", OTHER)
        self.assertEqual((self.loads, Tab.slow), ((1, 0), 0))

    async def test_a_login_that_ends_does_not_undo_a_refusal(self):
        await self.open()
        for status, refused in ((401, False), (403, True), (401, True)):
            self.tab.answer(Mock(status=status, url=f"https://{SDK}/Devices-set_active?device=1"))
            with self.assertRaises(ShelfError) if refused else nullcontext():
                self.tab.stop(ready=True)
        self.assertEqual(set(line for line in self.log if "refused" in line),
                         {"GO! refused to play here (Devices-set_active)."})

    async def test_a_question_from_go_ends_the_attempt(self):
        self.go.answers["checkoutId="] = 409
        await self.fails("session")
        self.assertEqual((self.go.opened, self.loads[1], Tab.slow), ([LOAN], 0, 0))

    async def test_a_guest_has_no_player(self):
        await self.s.go.end(self.s.go.part())
        self.s.account.clear()
        await self.load()
        self.assertTrue(self.tab.empty)
        with patch("browser.QUICK_MS", 300):
            await self.fails("login")
        self.assertEqual(self.go.opened, [])

    async def test_a_book_opens_with_the_login_of_now(self):
        async def names():
            return {c["name"]: c["value"] for c in await self.tab.context.cookies()}
        before = await names()
        self.assertTrue(before["go-session.0"].startswith("known-"))
        self.assertTrue(all(c["httpOnly"] and c["secure"] for c in await self.tab.context.cookies()))
        await self.s.go.renew(self.s.go.renewals)
        self.assertFalse(self.tab.empty)
        await self.open()
        after = await names()
        self.assertEqual((self.go.opened, self.loads), ([LOAN], (2, 0)))
        self.assertTrue(after["go-session.0"].startswith("known-"))
        self.assertNotEqual(before["go-session.0"], after["go-session.0"])
        await self.s.go.end(self.s.go.part())
        self.s.account.clear()
        await self.load()
        self.assertEqual(await names(), {})


class Button(TabFixture):
    """GO! no longer opens a loan from its address. Its own button still does."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.go.follows = False
        await self.load()
        self.go.asked.clear()
        self.enterContext(patch("browser.QUICK_MS", 300))

    async def test_the_button_opens_the_loan_and_the_next_ones_for_an_hour(self):
        await self.open()
        self.assertEqual((self.go.opened, self.loads, await self.page.evaluate("clicks")), ([LOAN], (0, 1), 1))
        self.assertEqual(self.page.url, work_url(BOOK["id"]) + "&edition=" + BOOK["edition"].replace(":", "%3A"))
        self.assertAlmostEqual(Tab.slow, time.monotonic() + SLOW, delta=5)
        self.assertIn("GO! opens loans from the page of each book for now (no player came).", self.log)
        with patch("browser._OPEN", "() => { throw Error('not now'); }"):
            await self.open(OTHER)
        self.assertEqual((self.go.opened, self.loads), ([LOAN, OTHER_LOAN], (0, 2)))
        # After an hour GO! gets another chance.
        self.go.follows = True
        Tab.slow = 0
        with patch("browser.QUICK_MS", 3000):
            await self.open()
        self.assertEqual((self.page.url, self.loads), (WAITING, (1, 2)))

    async def test_a_button_that_comes_late_is_pressed_once(self):
        self.go.hydration = 700
        await self.open()
        self.assertEqual((self.go.opened, await self.page.evaluate("clicks")), ([LOAN], 1))

    async def test_a_loan_without_a_button_or_a_login_is_unavailable(self):
        with patch("browser.HYDRATION_MS", 300):
            self.go.loans.clear()
            await self.fails("unavailable")
            self.s.account.clear()
            await self.fails("login")
        self.assertEqual(self.go.opened, [])

    async def test_a_refusal_or_question_ends_the_attempt(self):
        for status, code in ((403, "refused"), (401, "refused"), (409, "session")):
            with self.subTest(code=code):
                self.go.asked.clear()
                self.go.answers["checkoutId="] = status
                await self.fails(code)
                # The player itself asks once more after signing in again.
                self.assertEqual((self.go.opened, self.loads[1]), ([LOAN] * (2 if status == 401 else 1), 1))

    async def test_a_player_that_renews_its_own_login_is_no_refusal(self):
        self.go.outdated = 1
        await self.open()
        self.assertEqual((self.go.count("Devices-add"), self.go.opened), (2, [LOAN]))

    async def test_a_refusal_that_go_keeps_to_itself(self):
        self.go.answers["checkoutId="] = 403
        self.go.silent = True
        await self.fails("refused")
        self.assertEqual((self.go.opened, self.loads[1]), ([LOAN], 1))

    async def test_a_dialog_in_the_way_is_never_answered(self):
        self.go.greeting = "Godkend vilkår"
        await self.fails("session")
        self.assertEqual((self.go.opened, await self.page.evaluate("clicks")), ([], 0))


class Samples(TabFixture):
    async def test_a_sample_opens_from_the_page_of_its_book(self):
        self.lend_sample(seconds=400)
        self.go.hydration = 700
        await self.open(sample=True)
        self.assertEqual((self.go.opened, await self.page.evaluate("clicks"), await self.played()), ([], 1, []))
        self.assertEqual((await timeline.read(self.page))["duration"], 400)
        # The next loan needs the waiting page again.
        self.go.asked.clear()
        await self.open()
        self.assertEqual((self.go.opened, self.loads), ([LOAN], (1, 0)))

    async def test_a_question_in_the_way_of_a_sample_is_never_answered(self):
        self.lend_sample()
        self.go.greeting = "Godkend vilkår"
        self.go.hydration = 60000
        self.tab.context.set_default_timeout(300)
        await self.fails("session", sample=True)
        self.assertEqual(self.go.count("/samples/"), 0)

    async def test_a_book_without_a_sample_fails(self):
        self.s.suggestions[OTHER["id"]] = OTHER
        self.tab.context.set_default_timeout(300)
        with self.assertRaises(BrowserError):
            await self.open(OTHER, sample=True)
        self.assertFalse(self.tab.clean)


if __name__ == "__main__":
    unittest.main()
