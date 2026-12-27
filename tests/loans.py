"""Offline DOM checks. Run with the app dependencies and Playwright's Firefox installed."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from playwright.async_api import async_playwright

from catalogue import work_url
from loans import LoanError, get_loans, open_loan

WORK = "work-of:870970-basis:100001"
COVER = "https://fbiinfo-present.dbc.dk/images/id/240px!test"
LISTEN = '<button data-cy="work-page-button-logged-in" aria-label="Lyt til lydbog"'
GUEST = '<button data-cy="profile-button" aria-label="Login">Login</button>'
# Model the GO! desktop dialog and translated slider cards. Track every click,
# including any accidental changes or attempts to confirm a dialog.
PROFILE = """
  <p>Unrelated personal information</p>
  <div data-cy="physical-loan-slider"><button data-cy="physical-loan-slider-work">Book</button></div>
  <div data-cy="loan-slider"></div>
  <script>
    function add(id, type, title) {
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.cy = 'loan-slider-work';
      button.style.transform = 'translateX(3000px)';
      button.innerHTML = '<span class="sr-only">Vis detaljer</span>';
      document.querySelector('[data-cy="loan-slider"]').append(button);
      button.onclick = () => {
        const dialog = document.createElement('div');
        dialog.role = 'dialog';
        dialog.innerHTML = `
          <button data-cy="global-sheet-close-button" aria-label="Luk"
                  onclick="this.parentNode.remove()">Luk</button>
          <div data-cy="loan-details-modal">
            <img srcset="https://example.net/art 120w, COVER 240w">
            <a class="text-typo-heading-5"
               href="/work/${encodeURIComponent(id)}?type=${type}">${title}</a>
            <p class="text-typo-subtitle-sm">Af Test Forfatter</p>
            <p>Other details</p>
          </div>
          <button data-cy="listen-loan-button">Lyt til lydbog</button>`;
        document.body.append(dialog);
      };
    }
    add('work-of:870970-basis:100001', 'AUDIO_BOOK_ONLINE', 'Første bog');
    add('work-of:870970-basis:12', 'EBOOK', 'Bog');
    add('work-of:870970-basis:13', 'PODCAST', 'Podcast');
    add('work-of:870970-basis:14', 'AUDIO_BOOK_ONLINE', 'Anden bog');
  </script>""".replace("COVER", COVER)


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

    async def check_catalogue_profile(self, late=False):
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
        requests = []

        async def catalogue(route):
            requests.append(route.request.method)
            data = {"data": {"complexSearch": {"hitcount": len(works), "works": works}}}
            await route.fulfill(content_type="text/plain", body=json.dumps(data))

        await self.page.route("https://www.go.example.dk/ap-service/fbi", catalogue)
        cql = " OR ".join("term.isbn=" + isbn for isbn in (first, ebook, second))
        initial = '<div data-cy="loan-slider"><p>Du har ikke lånt noget endnu</p></div>' if late else ""
        self.html = f"""
          <button data-cy="profile-button" aria-label="Tilgå profilsiden"></button>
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
                const title = works[index].titles.full[0];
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
            setTimeout(populate, {180 if late else 0});
          </script>"""
        self.assertEqual(await get_loans(self.page), [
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
        await self.check_catalogue_profile(late=True)

    async def test_only_audiobooks_including_offscreen(self):
        self.html = GUEST + PROFILE
        self.assertEqual(await get_loans(self.page), [
            {"id": WORK, "title": "Første bog", "author": "Test Forfatter", "cover": COVER},
            {"id": "work-of:870970-basis:14", "title": "Anden bog",
             "author": "Test Forfatter", "cover": COVER},
        ])
        self.assertEqual(await self.page.evaluate("clicks"),
                         ["loan-slider-work", "global-sheet-close-button"] * 4)

    async def test_direct_links_never_followed(self):
        self.html = f"""<div data-cy="loan-slider">
          <a data-cy="loan-slider-work" href="{work_url(WORK)}">Titel</a>
          <a data-cy="loan-slider-work" href="https://example.net/work/{WORK}?type=AUDIO_BOOK_ONLINE">Other</a>
          <a data-cy="loan-slider-work" href="/work/not-a-work?type=AUDIO_BOOK_ONLINE">Bad</a>
        </div>"""
        self.assertEqual(await get_loans(self.page), [
            {"id": WORK, "title": "Titel", "author": "", "cover": ""}])
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_unrecognised_card_is_not_an_empty_shelf(self):
        self.html = f"""<div data-cy="loan-slider">
          <a data-cy="loan-slider-work" href="/work/{WORK}">Bog</a>
        </div>"""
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
        self.html = f"""<button data-cy="profile-button" aria-label="Tilgå profilsiden"></button>
        <div data-cy="loan-slider">
          <a data-cy="loan-slider-work" href="{work_url(WORK)}">Titel</a>
        </div>"""
        self.assertEqual([book["id"] for book in await get_loans(self.page)], [WORK])
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_late_profile_overrides_initial_guest(self):
        self.html = GUEST + f"""<script>setTimeout(() => {{
          document.body.innerHTML = '<div data-cy="loan-slider"><a data-cy="loan-slider-work" href="{work_url(WORK)}">Titel</a></div>';
          }}, 5100)</script>"""
        self.assertEqual([book["id"] for book in await get_loans(self.page)], [WORK])

    @patch("loans.HYDRATION_MS", 350)
    async def test_signed_in_during_guest_recheck(self):
        self.html = GUEST + f"""<script>setTimeout(() => {{
          document.body.innerHTML = '<div data-cy="loan-slider"><a data-cy="loan-slider-work" href="{work_url(WORK)}">Titel</a></div>';
          }}, 600)</script>"""
        self.assertEqual([book["id"] for book in await get_loans(self.page)], [WORK])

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
        self.assertEqual(await get_loans(self.page), [])
        self.html = GUEST
        for action in (get_loans(self.page), open_loan(self.page, WORK)):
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
        await open_loan(self.page, WORK, "870970-basis:1003")
        self.assertEqual(self.page.url, work_url(WORK) + "&edition=870970-basis%3A1003")
        self.assertEqual(await self.page.evaluate("clicks"), ["work-page-button-logged-in"])

    async def test_no_loan_cannot_borrow_or_preview(self):
        self.html = """
          <button data-cy="work-page-button-logged-in" aria-label="Lån lydbog">Lån lydbog</button>
          <button data-cy="work-page-button-logged-in" aria-label="Prøv lydbog">Prøv lydbog</button>
          <button aria-label="Lyt til lydbog">Lyt til lydbog</button>"""
        with self.assertRaises(LoanError) as error:
            await open_loan(self.page, WORK)
        self.assertEqual(error.exception.code, "unavailable")
        self.assertEqual(await self.page.evaluate("clicks"), [])

    async def test_does_not_confirm_takeover(self):
        self.html = LISTEN + """ onclick="document.querySelector('dialog').showModal()">Lyt til lydbog</button>
          <dialog><button>Åbn igen</button><button>Fjern</button></dialog>"""
        with self.assertRaises(LoanError) as error:
            await open_loan(self.page, WORK)
        self.assertEqual(error.exception.code, "session")
        self.assertEqual(await self.page.evaluate("clicks"), ["work-page-button-logged-in"])


if __name__ == "__main__":
    unittest.main()
