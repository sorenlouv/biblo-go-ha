"""Offline DOM checks. Run with the app dependencies and Playwright's Firefox installed."""
from datetime import datetime, timezone
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from playwright.async_api import async_playwright

from catalogue import work_url
from loans import LoanError, get_loans, login, open_loan
from policy import HOME, PROFILE_URL

WORK = "work-of:870970-basis:100001"
COVER = "https://fbiinfo-present.dbc.dk/images/id/240px!test"
LISTEN = '<button data-cy="work-page-button-logged-in" aria-label="Lyt til lydbog"'
GUEST = '<button data-cy="profile-button" aria-label="Login">Login</button>'


def edition(isbn, kind="AUDIO_BOOK_ONLINE", *, identifier="ISBN", year=2020):
    return {
        "pid": "870970-basis:" + isbn,
        "identifiers": [{"type": identifier, "value": isbn}],
        "materialTypes": [{"materialTypeSpecific": {"code": kind}}],
        "edition": {"publicationYear": {"year": year}},
        "cover": {"small": {"url": COVER + isbn}, "thumbnail": COVER + isbn + "thumb"},
    }


def work(work_id, title, *editions):
    return {"workId": work_id, "titles": {"full": [title]}, "creators": [{"display": "Forfatter"}],
            "manifestations": {"all": list(editions)}}


class LoanDOM(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        browser = await pw.firefox.launch()
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        self.html = ""

        async def fixture(route):
            if route.request.is_navigation_request():
                await route.fulfill(content_type="text/html; charset=utf-8", body="""
                    <script>window.clicks=[];
                    document.addEventListener("click", event => {
                      clicks.push(event.target.dataset.cy || event.target.textContent)
                    },true)</script>""" + self.html)
            else:
                await route.abort()

        await self.page.route("**/*", fixture)

    async def test_only_the_name_and_end_of_the_login_are_returned(self):
        end = int(time.time()) + 86400
        stamp = datetime.fromtimestamp(end, timezone.utc).isoformat().replace("+00:00", ".000Z")
        session = dict(isLoggedIn=True, type="adgangsplatformen", expires=stamp,
                       user=dict(name=" Anne-Lise  d’Øster ", id="private"), access_token="secret")

        async def answer(route):
            await route.fulfill(status=status, content_type="application/json", body=json.dumps(session))

        status = 200
        await self.page.route(HOME + "auth/session", answer)
        await self.page.goto(PROFILE_URL)
        self.assertEqual(await login(self.page), dict(name="Anne-Lise d’Øster", expires=end))
        for name in ("", None, 5, "010101-1234", "12345678901234", "mail@example.org", "Support ID: abc", "a" * 101):
            session["user"]["name"] = name
            with self.subTest(name=name):
                self.assertEqual(await login(self.page), dict(name=None, expires=end))
        for expires, known in ((None, None), ("soon", None), ("2020-01-01T00:00:00.000Z", 1577836800)):
            session["expires"] = expires
            with self.subTest(expires=expires):
                self.assertEqual(await login(self.page), dict(name=None, expires=known))
        session.update(isLoggedIn=False, expires=stamp)
        self.assertEqual((await login(self.page))["expires"], 0)
        # An outage or a changed answer tells nothing about a confirmed login.
        for session in ([], None, "guest"):
            self.assertIn(await login(self.page), (None, dict(name=None, expires=None)))
        await self.page.unroute(HOME + "auth/session", answer)
        self.assertIsNone(await login(self.page))

    async def catalogue_profile(self, delay=0, initial="", *, mismatch=False, missing_pid=False):
        # UserLoans asks for the digital editions in expiry order. FBI returns
        # works in a different order with all editions, including unloaned ones.
        first, ebook, second = "1000000000000", "1000000000001", "1000000000006"
        works = [
            work("work-of:870970-basis:14", "Anden bog", edition(second, identifier="PUBLIZON")),
            work("work-of:870970-basis:15", "Andet hit", edition("1000000000004")),
            work("work-of:870970-basis:16", "Kun e-bogen", edition(ebook, "EBOOK"),
                 edition("1000000000005")),
            work(WORK, "Første bog", edition("1000000000002", "EBOOK"),
                 edition("1000000000003", year=2026), edition(first)),
        ]
        if missing_pid:
            del works[0]["manifestations"]["all"][0]["pid"]
        requests = []

        async def catalogue(route):
            requests.append(route.request.method)
            data = {"data": {"complexSearch": {"hitcount": len(works), "works": works}}}
            await route.fulfill(content_type="text/plain", body=json.dumps(data))

        await self.page.route("https://www.go.example.dk/ap-service/fbi", catalogue)
        cql = " OR ".join("term.isbn=" + isbn for isbn in (first, ebook, second))
        self.html = f"""
          <main>{initial}</main>
          <script>
            async function populate() {{
              const response = await fetch('/ap-service/fbi', {{
                method: 'POST', headers: {{'Content-Type': 'application/json'}},
                body: JSON.stringify({{
                  query: `query complexSearchForWorkTeaser($cql: String!, $offset: Int!,
                    $limit: PaginationLimitScalar!, $filters: ComplexSearchFiltersInput!) {{
                    complexSearch(cql: $cql, filters: $filters) {{
                      works(offset: $offset, limit: $limit) {{ workId titles {{ full }} }}
                    }}
                  }}`,
                  variables: {{cql: '{cql}', offset: 0, limit: 100, filters: {{}}}}
                }})
              }});
              const {{works}} = (await response.json()).data.complexSearch;
              const slider = document.createElement('div');
              slider.dataset.cy = 'loan-slider';
              for (const [index, edition] of [[3, 2], [2, 0], [0, 0]]) {{
                const title = works[index].titles.full[0] + {json.dumps(" (other)" if mismatch else "")};
                const cover = works[index].manifestations.all[edition].cover;
                slider.insertAdjacentHTML('beforeend', `
                  <button type="button" data-cy="loan-slider-work">
                    <img alt="${{title}}" src="${{cover.thumbnail}}">
                    <img alt="${{title}}" srcset="${{cover.small.url}} 240w">
                    <span class="sr-only">Vis detaljer</span>
                  </button>`);
              }}
              document.querySelector('main').replaceChildren(slider);
            }}
            setTimeout(populate, {delay});
          </script>"""
        return requests, first, second

    async def check_catalogue_profile(self, delay=0, initial=""):
        requests, first, second = await self.catalogue_profile(delay, initial)
        books = await get_loans(self.page)
        self.assertEqual(list(books), [WORK, "work-of:870970-basis:14"])
        self.assertEqual(list(books.values()), [
            {"id": WORK, "title": "Første bog", "author": "Forfatter", "cover": COVER + first,
             "edition": "870970-basis:" + first},
            {"id": "work-of:870970-basis:14", "title": "Anden bog", "author": "Forfatter",
             "cover": COVER + second, "edition": "870970-basis:" + second},
        ])
        self.assertEqual(requests, ["POST"])
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_catalogue_matches_exact_loaned_editions_without_opening_modals(self):
        await self.check_catalogue_profile()

    async def test_temporary_empty_slider_before_catalogue_results(self):
        await self.check_catalogue_profile(180, '<div data-cy="loan-slider"><p>Du har ikke lånt noget endnu</p></div>')

    async def test_cards_without_catalogue_are_never_opened_or_treated_as_loans(self):
        self.html = f"""<div data-cy="loan-slider">
          <button type="button" data-cy="loan-slider-work"><span class="sr-only">Vis detaljer</span></button>
          <a data-cy="loan-slider-work" href="{work_url(WORK)}">Titel</a>
        </div>"""
        with self.assertRaises(LoanError) as error:
            await get_loans(self.page)
        self.assertEqual(error.exception.code, "unmatched")
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_unrelated_catalogue_result_is_not_a_loan(self):
        await self.catalogue_profile(mismatch=True)
        with self.assertRaises(LoanError) as error:
            await get_loans(self.page)
        self.assertEqual(error.exception.code, "unmatched")
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_missing_edition_cannot_select_a_different_recording(self):
        await self.catalogue_profile(missing_pid=True)
        with self.assertRaises(LoanError) as error:
            await get_loans(self.page)
        self.assertEqual(error.exception.code, "unmatched")
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_redirect_home_finishes_sign_in(self):
        async def redirect(route):
            # Simulate arrival at home without issuing a real HTTP redirect.
            await route.fulfill(content_type="text/html; charset=utf-8", body="""
              <script>history.replaceState(null, "", "/")</script>
              <button data-cy="profile-button" aria-label="Tilgå profilsiden"></button>""")
        await self.page.route("**/user/profile", redirect, times=1)
        await self.check_catalogue_profile()

    async def test_late_profile_overrides_initial_guest(self):
        await self.check_catalogue_profile(5100, GUEST)

    @patch("loans.HYDRATION_MS", 350)
    async def test_signed_in_during_guest_recheck(self):
        await self.check_catalogue_profile(600, GUEST)

    @patch("loans.HYDRATION_MS", 350)
    async def test_ambiguous_page_does_not_prompt(self):
        for html in ("<main>Vent</main>", GUEST.replace("<button", "<button hidden"),
                     GUEST + '<button data-cy="profile-button" aria-label="Tilgå profilsiden"></button>'):
            self.html = html
            with self.assertRaises(LoanError) as error:
                await get_loans(self.page)
            self.assertEqual(error.exception.code, "unavailable")

    @patch("loans.HYDRATION_MS", 500)
    async def test_empty_and_logged_out(self):
        self.html = '<div data-cy="loan-slider"><p>Du har ikke lånt noget endnu</p></div>'
        self.assertEqual(await get_loans(self.page), {})
        self.html = GUEST
        for action in (get_loans(self.page), open_loan(self.page, WORK, "870970-basis:1003", navigated=False, check=AsyncMock())):
            with self.assertRaises(LoanError) as error:
                await action
            self.assertEqual(error.exception.code, "login")
            self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_existing_loan_opens_player_only(self):
        self.html = GUEST + LISTEN + """>Lyt til lydbog</button><script>
            document.querySelector('[data-cy="work-page-button-logged-in"]').onclick = () => {
              const shadow = document.body.attachShadow({mode: 'open'});
              shadow.innerHTML = '<button aria-label="Afspil">Afspil</button>';
            };
          </script>"""
        await open_loan(self.page, WORK, "870970-basis:1003", navigated=False, check=AsyncMock())
        self.assertEqual(self.page.url, work_url(WORK) + "&edition=870970-basis%3A1003")
        self.assertEqual(await self.page.evaluate("clicks"), ["work-page-button-logged-in"])

    async def test_no_loan_cannot_borrow_or_preview(self):
        self.html = """
          <button data-cy="work-page-button-logged-in" aria-label="Lån lydbog">Lån lydbog</button>
          <button data-cy="work-page-button-logged-in" aria-label="Prøv lydbog">Prøv lydbog</button>
          <button aria-label="Lyt til lydbog">Lyt til lydbog</button>"""
        with self.assertRaises(LoanError) as error:
            await open_loan(self.page, WORK, "870970-basis:1003", navigated=False, check=AsyncMock())
        self.assertEqual(error.exception.code, "unavailable")
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_does_not_confirm_takeover(self):
        self.html = LISTEN + """ onclick="document.querySelector('dialog').showModal()">Lyt til lydbog</button>
          <dialog><button>Åbn igen</button><button>Fjern</button></dialog>"""
        with self.assertRaises(LoanError) as error:
            await open_loan(self.page, WORK, "870970-basis:1003", navigated=False, check=AsyncMock())
        self.assertEqual(error.exception.code, "session")
        self.assertEqual(await self.page.evaluate("clicks"), ["work-page-button-logged-in"])


if __name__ == "__main__":
    unittest.main()
