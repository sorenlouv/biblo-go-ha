"""Library sign-in and explicit sign-out in the player's Firefox."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass
import secrets
import time
from urllib.parse import urlsplit

from playwright.async_api import ElementHandle, Error as BrowserError, Page

import loans
from policy import HOME
from shelf import player_state

PROVIDER = "https://login.bib.dk"

# Run the final check and click in the same turn on the *original* form.
# A navigation destroys its handle. Never send text to a focused field or
# select a different identity provider, consent button or account prompt.
FORM = """(form, submission) => {
    if (location.origin !== "https://login.bib.dk" || location.pathname !== "/login" ||
        window.top !== window || document.forms.length !== 1 || document.forms[0] !== form ||
        form.method !== "post" || form.target || document.querySelector("base[target]")) return null;
    const target = new URL(form.action);
    if (target.origin !== location.origin || !target.pathname.startsWith("/login/") ||
        target.username || target.password) return null;
    const user = form.querySelector('input#userid-input[name=loginBibDkUserId][type=text]');
    const pin = form.querySelector('input#pin-input[name=pincode][type=password]');
    const button = form.querySelector('button#borchk-submit[type=submit]');
    const library = form.querySelector('input#libraryname-input[name=libraryName][type=hidden]')?.value;
    const agency = form.querySelector('input#libraryid-input[name=agency][type=hidden]')?.value;
    if (!library || library.length > 160 || !/^[0-9]{6}$/.test(agency) ||
        ![user,pin,button].every(el => el && el.form === form && el.getClientRects().length &&
            getComputedStyle(el).visibility === "visible" && !el.matches(":disabled")) ||
        user.value || pin.value || user.readOnly || pin.readOnly ||
        button.matches("[formaction],[formtarget],[formmethod]")) return null;
    if (submission) {
        if (submission.library !== library || submission.agency !== agency) return null;
        user.value = submission.user;
        pin.value = submission.pin;
        button.click();
    }
    return {library, agency};
}"""


@dataclass
class Attempt:
    owner: str
    ticket: str
    page: Page
    form: ElementHandle
    branch: dict
    revision: int
    expiry: asyncio.TimerHandle


class SignIn:
    def __init__(self, remote, incomplete=None):
        self.remote = remote
        self.shelf = remote.shelf
        # A lost response after sending a PIN stops the development helper
        # until somebody has signed in on the shelf.
        self.incomplete = incomplete or remote.profile.home / "login-incomplete"
        self.lock = asyncio.Lock()
        self.pending = None
        self.generation = 0

    @property
    def active(self):
        return self.pending is not None or self.lock.locked()

    async def available(self, owner):
        # Only the development helper needs an idle player. A person using
        # the shelf can manage the shared account while a story is playing.
        return owner.startswith("ingress:") or await self.idle()

    async def idle(self, *, paused=False):
        """Nothing is playing or under way. A paused story only counts on request. Its place is saved."""
        shelf = self.shelf
        if len(self.remote.tabs) != 1 or self.remote.lock.locked():
            return False
        page = self.remote.page
        state = await player_state(page)
        # Stop leaves the paused controls on screen. Merely losing a
        # speaker while paused is not a Stop.
        stopped = shelf.current and shelf.matches(page) and (shelf.stopped or shelf.completed or paused)
        return (not state["playing"] and (bool(stopped) or not (state["loaded"] or shelf.current))
                and self.remote.tabs == [page] and page.url.startswith(HOME)
                and not (self.remote.lock.locked() or shelf.loading or shelf.prepared or shelf.need_pause
                         or shelf.pending or shelf.queue.items or shelf.sleep_until or shelf.rescue.held
                         or shelf.cleanup_pause or shelf.save_error or shelf.link.player))

    async def account(self, *, fresh=False):
        if not fresh and self.shelf.guest_at and time.monotonic() - self.shelf.guest_at < 30:
            return "guest"
        revision = self.shelf.library_revision
        try:
            # A cached shelf can outlive a session. Share an in-flight
            # profile read, but never claim access from cached loans alone.
            await self.shelf.library(force=fresh or bool(self.shelf.cache))
        except loans.LoanError as error:
            return "guest" if error.code == "login" else "unknown"
        # A profile check may still be closing its tab when someone signs out.
        if revision != self.shelf.library_revision:
            return "unknown"
        self.incomplete.unlink(missing_ok=True)
        return "signed-in"

    async def dismiss_own_form(self, owner):
        # A previous phone page may have gone away before its cancel arrived.
        # Never replace another user, a development client or a submission.
        if owner.startswith("ingress:") and self.pending and self.pending.owner == owner:
            await self.cancel(owner, self.pending.ticket)

    async def prepare(self, owner):
        await self.dismiss_own_form(owner)
        if self.active:
            return {"state":"busy"}
        async with self.lock:
            try:
                async with asyncio.timeout(60):
                    if not await self.available(owner):
                        return {"state":"busy"}
                    state = await self.account()
                    if state != "guest":
                        return {"state":state}
                    if owner == "local" and self.incomplete.exists():
                        return {"state":"manual"}
                    return await self.open_form(owner)
            except (BrowserError, OSError, TimeoutError):
                return {"state":"unknown"}

    async def open_form(self, owner):
        revision = self.shelf.library_revision
        page = await self.shelf.background_page()
        try:
            await page.goto(HOME, wait_until="domcontentloaded", timeout=15000)
            await page.locator(loans._GUEST).click()
            await page.locator('button[data-cy="login-sheet-adgangsplatformen-button"]').click()
            await page.wait_for_url(PROVIDER + "/login**", wait_until="domcontentloaded", timeout=15000)
            await page.locator("form #pin-input").wait_for()
            form = await page.locator("form").element_handle()
            if urlsplit(page.url)._replace(query="", fragment="").geturl() != PROVIDER + "/login":
                return {"state":"unknown"}
            branch = await form.evaluate(FORM)
            if not branch or not await self.available(owner) or revision != self.shelf.library_revision:
                return {"state":"unknown"}
            ticket = secrets.token_urlsafe(24)
            expiry = asyncio.get_running_loop().call_later(
                180, lambda: asyncio.create_task(self.cancel(owner, ticket)))
            self.pending = Attempt(owner, ticket, page, form, branch, revision, expiry)
            return {"state":"ready", "ticket":ticket, **branch}
        finally:
            if not self.pending:
                await self.shelf.close_background(page)

    def take(self, owner, ticket):
        attempt = self.pending
        if not attempt or attempt.owner != owner or attempt.ticket != ticket:
            return None
        self.pending = None
        attempt.expiry.cancel()
        return attempt

    async def cancel(self, owner, ticket):
        if attempt := self.take(owner, ticket):
            await self.shelf.close_background(attempt.page)

    async def submit(self, owner, ticket, fields):
        attempt = self.take(owner, ticket)
        if not attempt:
            return "expired"
        async with self.lock:
            try:
                if set(fields) != {"user", "pin"} or not all(
                    isinstance(v, str) and v.strip() and len(v) <= 128 and v.isprintable()
                    for v in fields.values()
                ):
                    return "invalid"
                async with asyncio.timeout(60):
                    if (asyncio.get_running_loop().time() >= attempt.expiry.when()
                            or not await self.available(owner) or attempt.revision != self.shelf.library_revision
                            or await attempt.form.evaluate(FORM) != attempt.branch):
                        return "expired"
                    # A lost response might mean a rejected PIN or a challenge.
                    # Persist the stop *before* submitting, including across updates.
                    self.incomplete.touch(exist_ok=owner.startswith("ingress:"))
                    if not await attempt.form.evaluate(FORM, {**attempt.branch, **fields}):
                        return "expired"
                    fields.clear()
                    await attempt.page.wait_for_url(HOME + "**", wait_until="domcontentloaded", timeout=20000)
                    await attempt.page.locator(loans._SIGNED_IN).wait_for(timeout=15000)
                    if not attempt.page.url.startswith(HOME):
                        return "unknown"
                    # A catalogue outage after a confirmed login must not
                    # suppress the helper or lose the login at the next restart.
                    self.incomplete.unlink(missing_ok=True)
                    self.shelf.invalidate_library()
                    self.generation += 1
                    await self.shelf.remember_login(attempt.page, self.shelf.library_revision)
                    if await self.account(fresh=True) != "signed-in":
                        return "unknown"
                    return "signed-in"
            except (BrowserError, OSError, TimeoutError, loans.LoanError):
                return "unknown"
            finally:
                fields.clear()
                await self.shelf.close_background(attempt.page)

    async def logout(self, owner):
        """Only an explicit shelf action can end the shared session."""
        await self.dismiss_own_form(owner)
        if self.active:
            return {"state":"busy"}
        async with self.lock:
            shelf = self.shelf
            shelf.intervene()
            shelf.clear_library()
            if shelf.loading:
                shelf.cancelled = True
            result = {"state":"unknown"}
            try:
                async with asyncio.timeout(60), self.remote.lock:
                    if not await shelf.checkpoint():
                        result["saveError"] = True
                    # Replace the player, including its history, before taking
                    # GO!'s logout route through the library and back.
                    previous = self.remote.tabs
                    page = await shelf.background_page()
                    shelf.hidden.remove(page)
                    shelf.forget()
                    for tab in previous:
                        await tab.close()
                    result["stopped"] = True
                    with suppress(BrowserError):
                        await page.goto(HOME + "auth/logout", wait_until="domcontentloaded", timeout=25000)
                    # Also if the library didn't answer.
                    await shelf.drop_login()
                    result["state"] = "signed-out"
                    with suppress(BrowserError):
                        await page.goto(HOME, wait_until="commit", timeout=15000)
            except (BrowserError, TimeoutError):
                pass
            finally:
                # Discard any old profile read begun during the redirects.
                shelf.clear_library()
            if result["state"] == "signed-out":
                shelf.guest_at = time.monotonic()
                shelf.report("needs sign-in")
            if result.get("stopped"):
                # Other phones must recheck, also after an unknown result.
                self.generation += 1
            return result
