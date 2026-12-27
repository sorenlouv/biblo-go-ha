"""Public audiobook search for the GO! app. Never touches the Firefox profile.

Uses GO!'s searchWithPagination query, material type facet and work-page edition
selection (danskernesdigitalebibliotek/dpl-web, go/lib/graphql/queries/search.fbi.graphql,
go/lib/config/resolvers/materialTypes.ts, go/components/pages/workPageLayout/helper.ts).
"""
import asyncio
import json
import re
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout

from policy import HOME

PAGE_SIZE = 12
WORK_ID = re.compile(r"work-of:[0-9A-Za-z_-]{1,48}:[0-9A-Za-z_-]{1,64}")
_COVER = re.compile(r"https://fbiinfo-present\.dbc\.dk/images/[a-zA-Z0-9_-]+/[a-zA-Z0-9_!.-]+")
_QUERY = """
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
          identifiers { type }
          cover { small { url } thumbnail }
        }
      }
    }
  }
}
"""


class CatalogueError(Exception):
    """The public search service failed or returned an unexpected response."""


def work_url(work_id):
    if not isinstance(work_id, str) or not WORK_ID.fullmatch(work_id):
        raise ValueError("Invalid GO! work ID")
    return f"{HOME}work/{quote(work_id, safe='')}?type=AUDIO_BOOK_ONLINE"


def cover_url(url):
    return url if isinstance(url, str) and _COVER.fullmatch(url) else ""


def _year(item):
    return ((item.get("edition") or {}).get("publicationYear") or {}).get("year") or 0


def _book(work):
    # Work search can return a picture book, ebook and audio recording together.
    # Choose the latest online audio edition, the same one as the GO! work page.
    audio = [m for m in work["manifestations"]["all"]
             if any(t["materialTypeSpecific"]["code"] == "AUDIO_BOOK_ONLINE"
                    for t in m["materialTypes"])]
    if not audio:
        return None
    edition = max(audio, key=_year)
    if not any(i["type"] == "PUBLIZON" for i in edition.get("identifiers") or []):
        return None
    art = edition.get("cover") or {}
    title = next((t.strip() for t in work["titles"]["full"] if t and t.strip()), "")
    work_id = work["workId"]
    if not title or not isinstance(work_id, str) or not WORK_ID.fullmatch(work_id):
        return None
    return {
        "id": work_id,
        "title": title,
        "author": ", ".join(c["display"] for c in work.get("creators") or [] if c.get("display")),
        "cover": cover_url((art.get("small") or {}).get("url")) or cover_url(art.get("thumbnail")),
        "url": work_url(work_id),
    }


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


# One app per process. This anonymous public client never sees a Firefox cookie.
_public = None


async def lifecycle(app):
    """Reuse the public search connection across requests in the HA app."""
    global _public
    async with ClientSession(timeout=ClientTimeout(total=7)) as session:
        _public = session
        try:
            yield
        finally:
            _public = None


async def _fetch(session, body):
    # Visiting GO!'s public search page establishes an anonymous session.
    # After an expiry, visit it again and retry the read once.
    for attempt in range(2):
        if attempt or not session.cookie_jar:
            async with session.get(HOME + "search", allow_redirects=False) as page:
                if page.status != 200:
                    raise CatalogueError()
                await page.read()
        async with session.post(HOME + "ap-service/fbi", allow_redirects=False, data=body,
                                headers={"Content-Type": "application/json"}) as response:
            if response.status == 401 and not attempt:
                continue
            if response.status != 200:
                raise CatalogueError()
            # GO! currently sends JSON with Content-Type text/plain.
            return await response.json(content_type=None)


async def search(query: str, offset: int = 0):
    """Fetch one public page. Invalid input raises ValueError, GO! failures CatalogueError."""
    if (not isinstance(query, str) or not query.isprintable() or not query.strip()
            or len(query) > 120 or type(offset) is not int or not 0 <= offset <= 10000):
        raise ValueError("Invalid search text or offset")
    variables = {"q": {"all": query.strip()}, "offset": offset, "limit": PAGE_SIZE,
                 "filters": {"materialTypesSpecific": ["lydbog (online)"]}}
    # GO!'s Next.js proxy reserializes the body with JSON.stringify before
    # forwarding it with the original Content-Length. Match its compact UTF-8.
    body = json.dumps({"query": _QUERY, "variables": variables},
                      ensure_ascii=False, separators=(",", ":")).encode()
    try:
        async with asyncio.timeout(10):
            if _public is not None:
                return _results(await _fetch(_public, body), offset)
            async with ClientSession(timeout=ClientTimeout(total=7)) as session:
                return _results(await _fetch(session, body), offset)
    except (TimeoutError, ClientError, KeyError, AttributeError, TypeError, ValueError):
        raise CatalogueError() from None
