"""GO!'s public catalogue and the address of its login. Never sees anybody's login.

Uses GO!'s searchWithPagination and complexSearchForWorkTeaser queries, material type
facet and work-page edition selection (danskernesdigitalebibliotek/dpl-web,
go/lib/graphql/queries, go/lib/config/resolvers/materialTypes.ts,
go/components/pages/workPageLayout/helper.ts).
"""
import asyncio
from itertools import batched
import json
import re
from urllib.parse import quote

from aiohttp import ClientError

from policy import HOME, allowed

PAGE_SIZE = 12
# GO! asks for all of a listener's loans in one query. Keep ours to a readable size.
LOOKUP_SIZE = 50
KNOWN = 500  # Editions to remember.
WORK_ID = re.compile(r"work-of:[0-9A-Za-z_-]{1,48}:[0-9A-Za-z_-]{1,64}")
ISBN = re.compile(r"[0-9]{13}")
_PID = re.compile(r"[A-Za-z0-9_-]{1,48}:[A-Za-z0-9_-]{1,64}")
_COVER = re.compile(r"https://fbiinfo-present\.dbc\.dk/images/[a-zA-Z0-9_-]+/[a-zA-Z0-9_!.-]+")
_SEARCH = """
query searchWithPagination($q: SearchQueryInput!, $offset: Int!,
                           $limit: PaginationLimitScalar!, $filters: SearchFiltersInput) {
  search(q: $q, filters: $filters) {
    hitcount
    works(offset: $offset, limit: $limit) {
      workId
      titles { full }
      creators { display }
      manifestations {
        all {
          materialTypes { materialTypeSpecific { code } }
          edition { publicationYear { year } }
          identifiers { type value }
          cover { small { url } thumbnail }
        }
      }
    }
  }
}
"""
_LOOKUP = """
query complexSearchForWorkTeaser($cql: String!, $offset: Int!,
                                 $limit: PaginationLimitScalar!, $filters: ComplexSearchFiltersInput!) {
  complexSearch(cql: $cql, filters: $filters) {
    works(offset: $offset, limit: $limit) {
      workId
      titles { full }
      creators { display }
      manifestations {
        all {
          pid
          materialTypes { materialTypeSpecific { code } }
          identifiers { value }
          cover { small { url } thumbnail }
        }
      }
    }
  }
}
"""


class CatalogueError(Exception):
    """A public service failed or returned an unexpected response."""


def work_url(work_id):
    if not isinstance(work_id, str) or not WORK_ID.fullmatch(work_id):
        raise ValueError("Invalid GO! work ID")
    return f"{HOME}work/{quote(work_id, safe='')}?type=AUDIO_BOOK_ONLINE"


def cover_url(url):
    return url if isinstance(url, str) and _COVER.fullmatch(url) else ""


def unlisted(isbn):
    """The work and edition of a borrowed recording that the catalogue lacks."""
    return "work-of:biblio:" + isbn, "biblio:" + isbn


def _audio(edition):
    return any(t["materialTypeSpecific"]["code"] == "AUDIO_BOOK_ONLINE" for t in edition["materialTypes"])


def _year(item):
    return ((item.get("edition") or {}).get("publicationYear") or {}).get("year") or 0


def _described(work, edition):
    title = next((t.strip() for t in work["titles"]["full"] if t and t.strip()), "")
    if not title or not isinstance(work["workId"], str) or not WORK_ID.fullmatch(work["workId"]):
        return None
    art = edition.get("cover") or {}
    return {
        "id": work["workId"],
        "title": title,
        "author": ", ".join(c["display"] for c in work.get("creators") or [] if c.get("display")),
        "cover": cover_url((art.get("small") or {}).get("url")) or cover_url(art.get("thumbnail")),
    }


def _book(work):
    # Work search can return a picture book, ebook and audio recording together.
    # Choose the latest online audio edition, the same one as the GO! work page.
    audio = [m for m in work["manifestations"]["all"] if _audio(m)]
    if not audio:
        return None
    edition = max(audio, key=_year)
    isbn = next((i.get("value") for i in edition.get("identifiers") or [] if i["type"] == "PUBLIZON"), None)
    book = isinstance(isbn, str) and ISBN.fullmatch(isbn) and _described(work, edition)
    return {**book, "isbn": isbn} if book else None


def _results(payload, offset):
    if payload.get("errors"):
        raise CatalogueError()
    result = payload["data"]["search"]
    works = result["works"]
    books = [book for work in works if (book := _book(work))]
    # Count consumed results, even if an edition wasn't suitable for the app.
    following = offset + len(works)
    more = bool(works) and following < result["hitcount"] and following <= 10000
    return {"books": books, "next": following if more else None}


def _editions(payload, isbns):
    """Match each borrowed edition by its own ISBN. A work can hold several recordings."""
    if payload.get("errors"):
        raise CatalogueError()
    found = {}
    for work in payload["data"]["complexSearch"]["works"]:
        for edition in filter(_audio, work["manifestations"]["all"]):
            for item in edition.get("identifiers") or []:
                isbn = item.get("value")
                if isbn in isbns and isbn not in found and _PID.fullmatch(edition["pid"]):
                    if book := _described(work, edition):
                        found[isbn] = {**book, "edition": edition["pid"]}
    return found


def _settings(html):
    """GO!'s own page tells its scripts where to sign in."""
    try:
        text = "".join(json.loads(part)[1] for part in
                       re.findall(r"self\.__next_f\.push\((\[1,.*?\])\)</script>", html, re.S))
        name = '"dplCmsConfig":'
        config = json.JSONDecoder().raw_decode(text, text.index(name) + len(name))[0]
        if allowed(login := config["loginUrls"]["adgangsplatformen"], True):
            return {"login": login}
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None


class Catalogue:
    """One anonymous visitor shared by every profile. It never sees a library cookie."""

    def __init__(self, session):
        self.session = session
        self.door = asyncio.Lock()
        self.visits = 0
        self.settings = None
        self.editions = {}

    async def visit(self, earlier):
        # GO!'s public search page establishes an anonymous session. Requests
        # that miss it at the same time share one new visit.
        async with self.door:
            if self.visits == earlier:
                async with self.session.get(HOME + "search", allow_redirects=False) as page:
                    if page.status != 200:
                        raise CatalogueError()
                    self.settings = _settings(await page.text())
                    self.visits += 1

    async def read(self, method, path, **options):
        """One public reply. After an expired visit, visit again and retry the read once."""
        try:
            async with asyncio.timeout(10):
                for attempt in range(2):
                    visits = self.visits
                    if attempt or not visits:
                        await self.visit(visits)
                    async with self.session.request(method, HOME + "ap-service/" + path,
                                                    allow_redirects=False, **options) as response:
                        if response.status in (401, 403) and not attempt:
                            continue
                        if response.status == 404:
                            return None
                        if response.status != 200:
                            break
                        # GO! currently sends JSON with Content-Type text/plain.
                        return await response.json(content_type=None)
        except (TimeoutError, ClientError, ValueError):
            pass
        raise CatalogueError() from None

    async def ask(self, query, variables, interpret, *context):
        # GO!'s Next.js proxy reserializes the body with JSON.stringify before
        # forwarding it with the original Content-Length. Match its compact UTF-8.
        body = json.dumps({"query": query, "variables": variables},
                          ensure_ascii=False, separators=(",", ":")).encode()
        payload = await self.read("POST", "fbi", data=body, headers={"Content-Type": "application/json"})
        try:
            return interpret(payload, *context)
        except (KeyError, AttributeError, TypeError, ValueError):
            raise CatalogueError() from None

    async def search(self, query, offset=0):
        """Fetch one public page. Invalid input raises ValueError, GO! failures CatalogueError."""
        if (not isinstance(query, str) or not query.isprintable() or not query.strip()
                or len(query) > 120 or type(offset) is not int or not 0 <= offset <= 10000):
            raise ValueError("Invalid search text or offset")
        return await self.ask(_SEARCH, {
            "q": {"all": query.strip()}, "offset": offset, "limit": PAGE_SIZE,
            "filters": {"materialTypesSpecific": ["lydbog (online)"]}}, _results, offset)

    async def lookup(self, isbns):
        """The catalogue's entry for each borrowed edition, by ISBN. An edition it lacks is left out."""
        found = {isbn: self.editions[isbn] for isbn in isbns if isbn in self.editions}
        for some in batched([isbn for isbn in isbns if isbn not in found], LOOKUP_SIZE):
            found |= await self.ask(_LOOKUP, {
                "cql": " OR ".join("term.isbn=" + isbn for isbn in some),
                "offset": 0, "limit": 2 * LOOKUP_SIZE, "filters": {}}, _editions, some)
        if len(self.editions) > KNOWN:
            self.editions.clear()
        self.editions |= found
        return found

    async def site(self):
        """Where GO! signs people in."""
        try:
            async with asyncio.timeout(10):
                if not self.settings:
                    await self.visit(self.visits)
        except (TimeoutError, ClientError, ValueError):
            pass
        if not self.settings:
            raise CatalogueError()
        return self.settings
