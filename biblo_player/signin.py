"""Library sign-in and explicit sign-out in the player's Firefox."""
import asyncio
from dataclasses import dataclass
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from playwright.async_api import ElementHandle, Error as BrowserError, Page

import loans
from policy import HOME, LINKS
from shelf import player_state

PROVIDER = "https://login.bib.dk"
MANUAL = Path("/data/home/manual-login")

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
    def __init__(self, remote, manual=MANUAL):
        self.remote = remote
        self.shelf = remote.shelf
        # Keep the existing account-change pause across upgrades. A lost
        # response after sending a PIN is a stricter, independent stop.
        self.manual = manual
        self.incomplete = manual.with_name("login-incomplete")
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

    async def idle(self):
        shelf = self.shelf
        if len(self.remote.tabs) != 1 or self.remote.lock.locked():
            return False
        page = self.remote.page
        state = await player_state(page)
        # Stop leaves the paused controls on screen. Merely losing a
        # speaker while paused is not a Stop.
        stopped = shelf.current and shelf.matches(page) and (shelf.stopped or shelf.completed)
        return (not state["playing"] and (bool(stopped) or not (state["loaded"] or shelf.current))
                and self.remote.tabs == [page] and page.url.startswith(HOME)
                and not (self.remote.lock.locked() or shelf.loading or shelf.prepared or shelf.need_pause
                         or shelf.pending or shelf.queue.items or shelf.sleep_until or shelf.rescue.held
                         or shelf.cleanup_pause or shelf.save_error or shelf.link.player))

    def confirmed(self):
        self.manual.unlink(missing_ok=True)
        self.incomplete.unlink(missing_ok=True)

    def local_stop(self, owner):
        if owner not in ("local", "confirmed"):
            return None
        if self.incomplete.exists():
            return "manual"
        if self.manual.exists():
            return "account-paused" if owner == "local" else None
        # An explicit confirmation applies only to the current account pause.
        return "expired" if owner == "confirmed" else None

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
        # A local profile check may still be closing its tab when someone
        # signs out. Its old result must not re-enable automatic login.
        if revision != self.shelf.library_revision:
            return "unknown"
        # Also recognize a parent who completed a challenge in GO!.
        self.confirmed()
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
                    if stop := self.local_stop(owner):
                        return {"state":stop}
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
                    if stop := self.local_stop(owner):
                        return stop
                    # Older releases understand only the manual stop. Also
                    # suppress automatic retries after a failed shelf login.
                    if not self.manual.exists():
                        self.manual.touch(exist_ok=False)
                    self.incomplete.touch(exist_ok=owner.startswith("ingress:"))
                    if not await attempt.form.evaluate(FORM, {**attempt.branch, **fields}):
                        return "expired"
                    fields.clear()
                    await attempt.page.wait_for_url(HOME + "**", wait_until="domcontentloaded", timeout=20000)
                    await attempt.page.locator(loans._SIGNED_IN).wait_for(timeout=15000)
                    if not attempt.page.url.startswith(HOME):
                        return "unknown"
                    # A catalogue outage after a confirmed login must not
                    # permanently suppress sign-in after the next restart.
                    self.confirmed()
                    self.shelf.invalidate_library()
                    self.generation += 1
                    if await self.account(fresh=True) != "signed-in":
                        return "unknown"
                    return "signed-in"
            except (BrowserError, OSError, TimeoutError):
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
            self.remote.pause_local_login()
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
                    if await self.logout_confirmed(page):
                        result["state"] = "signed-out"
            except (BrowserError, TimeoutError):
                pass
            finally:
                # Discard any old profile read begun during the redirects.
                shelf.clear_library()
            if result["state"] == "signed-out":
                shelf.guest_at = time.monotonic()
                shelf.report("needs sign-in")
            if result.get("stopped"):
                # Other phones must recheck even after a lost redirect.
                self.generation += 1
            return result

    @staticmethod
    async def logout_confirmed(page):
        response = await page.goto(HOME + "auth/logout", wait_until="domcontentloaded", timeout=25000)
        if not response or not response.ok or not page.url.startswith(HOME):
            return False
        # The Login button alone can be temporary. GO! redirects guests
        # away from the protected profile to the front page.
        profile = await page.goto(LINKS["loans"], wait_until="domcontentloaded", timeout=15000)
        if (not profile or not profile.ok or not profile.request.redirected_from
                or page.url.split("?", 1)[0] != HOME):
            return False
        await page.locator(loans._GUEST).wait_for()
        return page.url.split("?", 1)[0] == HOME and not await page.locator(loans._SIGNED_IN).count()
