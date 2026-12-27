"""Read GO!'s digital loan cards and open an existing audiobook in its own player.

Selectors follow DPL's LoanSlider, DigitalLoansModal, ModalMaterialHeader and
WorkPageButtonsLoggedIn. Only book metadata crosses the browser boundary.
"""

import re
from urllib.parse import quote, unquote

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

from catalogue import WORK_ID, cover_url, work_url
from policy import HOME, LINKS

_OTHER_MEDIA = {"EBOOK", "BOOK_ELECTRONIC", "COMIC_ONLINE", "COMIC_ELECTRONIC",
                "GRAPHIC_NOVEL_ONLINE", "GRAPHIC_NOVEL_ELECTRONIC", "PICTURE_BOOK_ONLINE",
                "PICTURE_BOOK_ELECTRONIC", "PODCAST"}
_PID = re.compile(r"[A-Za-z0-9_-]{1,48}:[A-Za-z0-9_-]{1,64}")
_SIGNED_IN = 'button[data-cy="profile-button"][aria-label="Tilgå profilsiden"]'
_GUEST = 'button[data-cy="profile-button"][aria-label="Login"]'
HYDRATION_MS = 12000
_SLIDER = '[data-cy="loan-slider"]'
_CARD = '[data-cy="loan-slider-work"]'
_DETAIL = '[data-cy="loan-details-modal"]'
_DIALOG = '[role="dialog"]:visible, [role="alertdialog"]:visible, dialog[open]:visible'
_LOGGED_IN = 'button[data-cy="work-page-button-logged-in"]'
_LISTEN = _LOGGED_IN + '[aria-label="Lyt til lydbog"]:visible'
_PLAYER = 'button[aria-label="Afspil"]:visible, button[aria-label="Pause"]:visible'


class LoanError(Exception):
    """Only these short codes go to the client. Never echo a browser exception."""

    def __init__(self, code="unavailable"):
        self.code = code
        super().__init__(code)


# The digital slider's UserLoans component looks up all its editions in one
# catalogue query. Read only this query on this tab. Never inspect headers,
# account API responses, provider checkout requests or browser storage.
def _lookup(response):
    if (response.url != HOME + "ap-service/fbi" or response.request.method != "POST"
            or response.status != 200):
        return None
    try:
        body = response.request.post_data_json
        if not re.match(r"\s*query\s+complexSearchForWorkTeaser\s*\(", body["query"]):
            return None
        terms = body["variables"]["cql"].split(" OR ")
        if all(re.fullmatch(r"term\.isbn=[\w.-]{1,64}", term) for term in terms):
            return [term.removeprefix("term.isbn=") for term in terms]
    except (BrowserError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def _editions(works, identifiers):
    # Match the borrowed edition as GO!'s pairDigitalLoanWorks does. The
    # search result order can differ from the cards. An ebook can share the
    # work with several recordings. Never promote it to an audiobook.
    by_id = {}
    wanted = set(identifiers)
    for work in works:
        for edition in work["manifestations"]["all"]:
            for item in edition.get("identifiers") or []:
                if item.get("value") in wanted:
                    by_id.setdefault(item["value"], (work, edition))
    for key in identifiers:
        if key in by_id:
            yield by_id[key]


async def _from_catalogue(lookups, cards):
    # Require agreement with GO!'s rendered digital cards. In particular,
    # other catalogue results on the profile must never become loans.
    titles = await cards.evaluate_all("""cards => cards.map(c =>
        c.querySelector('img[alt]')?.alt.trim() || '')""")
    for response, identifiers in reversed(lookups):
        try:
            data = await response.json()
            if data.get("errors"):
                continue
            matches = list(_editions(data["data"]["complexSearch"]["works"], identifiers))
            if len(matches) != len(titles) or not matches:
                continue
            books = {}
            for title, (work, edition) in zip(titles, matches):
                name = work["titles"]["full"][0].strip()
                codes = {t["materialTypeSpecific"]["code"] for t in edition["materialTypes"]}
                if not name or (title and title != name) or not codes:
                    break
                if "AUDIO_BOOK_ONLINE" not in codes:
                    if not codes.intersection(_OTHER_MEDIA):
                        break
                    continue
                work_id = work["workId"]
                if not WORK_ID.fullmatch(work_id):
                    break
                cover = edition.get("cover") or {}
                books[work_id] = {
                    "id": work_id, "title": name,
                    "author": ", ".join(c["display"] for c in work.get("creators") or []
                                        if c.get("display")),
                    "cover": cover_url((cover.get("small") or {}).get("url")) or
                             cover_url(cover.get("thumbnail")),
                }
                pid = edition.get("pid")
                if isinstance(pid, str) and _PID.fullmatch(pid):
                    books[work_id]["edition"] = pid
            else:
                return list(books.values())
        except (BrowserError, AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue
    return None


# Avoid reading personal details elsewhere on the profile. A work can have
# several editions. Use the typed work link from "Dit lån", never its ISBN,
# the loan ID or the manifestation's PID. The larger image is lazy-loaded.
_METADATA = """card => {
    const link = card.matches('a') ? card : card.querySelector('a[href^="/work/"]');
    if (!link || link.origin !== location.origin) return null;
    const url = new URL(link.href);
    if (!url.pathname.startsWith('/work/')) return null;
    const type = url.searchParams.get('type');
    if (type !== 'AUDIO_BOOK_ONLINE') return {type};
    const title = card.querySelector('.text-typo-heading-5')?.textContent ||
        link.textContent.trim() || card.querySelector('img[alt]')?.alt || '';
    const author = card.querySelector('p.text-typo-subtitle-sm')?.textContent || '';
    const srcset = card.querySelector('img[srcset]')?.srcset || '';
    const cover = srcset.split(',').map(s => s.trim().split(/\\s+/))
        .find(([, size]) => size === '240w')?.[0] || card.querySelector('img')?.src || '';
    return {path: url.pathname, edition: url.searchParams.get('edition'), title: title.trim(), author: author.trim(), cover};
}"""


def _book(meta):
    if not meta or "path" not in meta:
        return None
    work_id = unquote(meta["path"].removeprefix("/work/"))
    if not WORK_ID.fullmatch(work_id) or not meta["title"]:
        return None
    book = {"id": work_id, "title": meta["title"], "author": meta["author"].removeprefix("Af "),
            "cover": cover_url(meta["cover"])}
    if isinstance(meta.get("edition"), str) and _PID.fullmatch(meta["edition"]):
        book["edition"] = meta["edition"]
    return book


async def _details(page, card):
    # The current UI has a button per card, even for offscreen works. Only
    # this details button may be activated while browsing. Older links need
    # no clicks. Do not select any of the dialog's loan actions.
    if await card.evaluate("el => el.matches('a') || !!el.querySelector('a[href]')"):
        return await card.evaluate(_METADATA)
    if not await card.evaluate("""el => el.matches('button[type="button"]') &&
            el.querySelector(':scope > .sr-only')?.textContent.trim() === 'Vis detaljer'"""):
        raise LoanError()
    await card.dispatch_event("click")
    detail = page.locator(_DETAIL)
    await detail.locator('a[href^="/work/"]').wait_for(state="attached", timeout=5000)
    meta = await detail.evaluate(_METADATA)
    dialog = page.locator('[role="dialog"]').filter(has=detail)
    close = dialog.locator('button[data-cy="global-sheet-close-button"][aria-label="Luk"]')
    if await close.count():
        await close.dispatch_event("click")
    else:
        await page.keyboard.press("Escape")
    await detail.wait_for(state="detached", timeout=2000)
    return meta


async def _wait_for_content(page, selector):
    # GO! renders Login while resolving the account, even for signed-in
    # patrons. Give both states the full budget. An incomplete page, a
    # challenge or a signed-in profile with missing cards is inconclusive.
    content = page.locator(selector).first
    try:
        await content.wait_for(state="attached", timeout=HYDRATION_MS)
    except BrowserTimeout:
        if await page.locator(_GUEST).is_visible() and not await page.locator(_SIGNED_IN).count():
            # A signed-in profile can paint its first cards just as the wait
            # expires. Confirm the guest control is still there after a repaint.
            try:
                await content.wait_for(state="attached", timeout=1000)
                return
            except BrowserTimeout:
                if await page.locator(_GUEST).is_visible() and not await page.locator(_SIGNED_IN).count():
                    raise LoanError("login") from None
        if not await content.count():
            raise LoanError() from None


async def _read_profile(page, lookups):
    await _wait_for_content(page, _SLIDER)
    slider = page.locator(_SLIDER)
    cards = slider.locator(_CARD)
    empty = slider.get_by_text("Du har ikke lånt noget endnu", exact=True)
    await cards.or_(empty).first.wait_for(state="attached", timeout=6000)
    if not await cards.count():
        # A second provider may still be loading when GO! first paints its
        # empty state. A failed catalogue match is never proof of zero loans.
        try:
            await cards.first.wait_for(state="attached", timeout=2500)
        except BrowserTimeout:
            if await empty.count() and not lookups:
                return []
            raise LoanError("unmatched") from None

    books = await _from_catalogue(lookups, cards)
    if books is not None:
        return books

    # Compatibility path for GO! versions without a client catalogue query.
    # Do not let an unrecognised card hide other readable books.
    found = {}
    unknown = False
    for index in range(await cards.count()):
        try:
            meta = await _details(page, cards.nth(index))
            if meta and meta.get("type") in _OTHER_MEDIA:
                continue
            book = _book(meta)
            if book:
                found[book["id"]] = book
            else:
                unknown = True
        except (LoanError, BrowserTimeout):
            unknown = True
            if await page.locator(_DIALOG).count():
                break
    if unknown and not found:
        raise LoanError("unmatched")
    return list(found.values())


async def get_loans(page):
    """Refresh a dedicated, non-player page. Empty list means no audio loans."""
    lookups = []

    def catalogue_response(response):
        if identifiers := _lookup(response):
            lookups.append((response, identifiers))

    page.on("response", catalogue_response)
    try:
        await page.set_viewport_size({"width": 1280, "height": 850})
        for attempt in range(2):
            await page.goto(LINKS["loans"], wait_until="domcontentloaded", timeout=15000)
            path = page.url.split("?", 1)[0].rstrip("/")
            if path == LINKS["loans"]:
                return await _read_profile(page, lookups)
            # A redirect home can itself finish signing in. Retry only when
            # GO! actually displays its signed-in profile control.
            if path != HOME.rstrip("/"):
                raise LoanError()
            await _wait_for_content(page, _SIGNED_IN)
            if attempt:
                raise LoanError()
    except BrowserError:
        raise LoanError() from None
    finally:
        page.remove_listener("response", catalogue_response)


def edition_url(book_id, edition):
    url = work_url(book_id)
    if edition and _PID.fullmatch(edition):
        url += "&edition=" + quote(edition, safe="")
    return url


async def open_loan(page, book_id, edition=None, *, navigated=False, check=None):
    """Open an explicitly selected existing loan. Caller controls Play/Pause."""
    try:
        url = edition_url(book_id, edition)
        if not navigated:
            await page.goto(url, wait_until="commit", timeout=15000)
        await _wait_for_content(page, f"{_LOGGED_IN}, {_DIALOG}")
        if await page.locator(_DIALOG).count():
            raise LoanError("session")
        if page.url != url:
            raise LoanError()
        # During hydration GO! may render a disabled action first.
        listen = page.locator(_LISTEN + ':enabled:not([aria-disabled="true"])')
        await listen.or_(page.locator(_DIALOG)).first.wait_for(timeout=4000)
        if await page.locator(_DIALOG).count():
            raise LoanError("session")
        # DPL only shows this control when an active audiobook loan exists.
        # Neither "Lån", "Prøv", nor a retry/takeover dialog may match.
        if check:
            await check()
        # A Playwright auto-waiting click can fire after a later Stop or
        # select a different button following navigation. Check and click
        # exactly once in the same browser turn.
        clicked = await listen.evaluate_all("""(buttons, url) => {
            if (location.href !== url || buttons.length !== 1 ||
                buttons[0].matches(':disabled, [aria-disabled="true"]') ||
                [...document.querySelectorAll('[role=dialog],[role=alertdialog],dialog[open]')]
                    .some(d => d.getClientRects().length)) return false;
            buttons[0].click();
            return true;
        }""", url)
        if not clicked:
            raise LoanError()
        await page.locator(f"{_PLAYER}, {_DIALOG}").first.wait_for(timeout=15000)
        if await page.locator(_DIALOG).count():
            raise LoanError("session")
    except (BrowserError, ValueError):
        raise LoanError() from None
