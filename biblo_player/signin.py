"""Library sign-in and explicit sign-out for one profile."""
import asyncio
from dataclasses import dataclass
import secrets
import time

from aiohttp import ClientError
from playwright.async_api import Error as BrowserError

from catalogue import CatalogueError
from errors import ShelfError
from library import Login

TROUBLE = (ShelfError, CatalogueError, ClientError, BrowserError, OSError, ValueError)


@dataclass
class Attempt:
    owner: str
    ticket: str
    login: Login
    revision: int
    expiry: asyncio.TimerHandle


class SignIn:
    def __init__(self, remote, incomplete=None):
        self.remote = remote
        self.shelf = remote.shelf
        # A lost response after sending a PIN stops the development helper
        # until somebody has signed in on the shelf, also while an earlier login lasts.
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
        return owner.startswith("ingress:") or await self.shelf.idle()

    async def account(self, *, fresh=False):
        if not fresh and self.shelf.guest_at and time.monotonic() - self.shelf.guest_at < 30:
            return "guest"
        revision = self.shelf.library_revision
        try:
            # A cached shelf can outlive a session. Share a read already
            # under way, but never claim access from cached loans alone.
            await self.shelf.library(force=fresh or bool(self.shelf.cache))
        except ShelfError as error:
            return "guest" if error.code == "login" else "unknown"
        # Somebody may have signed out during this read.
        if revision != self.shelf.library_revision:
            return "unknown"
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
                    if owner == "local":
                        remembered = self.shelf.go.credentials.load()
                        if state == "signed-in" and not remembered:
                            state = "guest"  # The helper brings what the app needs to keep a listener signed in.
                        # The library has refused a login, and the helper may have the same one.
                        if state == "guest" and (remembered or self.incomplete.exists()):
                            return {"state":"manual"}
                    if state != "guest":
                        return {"state":state}
                    return await self.open_form(owner)
            except TROUBLE:
                return {"state":"unknown"}

    async def open_form(self, owner):
        revision = self.shelf.library_revision
        login = Login()
        try:
            site = await self.shelf.go.catalogue.site()
            branch = await login.open(site["login"])
            if not await self.available(owner) or revision != self.shelf.library_revision:
                return {"state":"unknown"}
            ticket = secrets.token_urlsafe(24)
            expiry = asyncio.get_running_loop().call_later(
                180, lambda: asyncio.create_task(self.cancel(owner, ticket)))
            self.pending = Attempt(owner, ticket, login, revision, expiry)
            return {"state":"ready", "ticket":ticket, **branch}
        finally:
            if not self.pending:
                await login.close()

    def take(self, owner, ticket):
        attempt = self.pending
        if not attempt or attempt.owner != owner or attempt.ticket != ticket:
            return None
        self.pending = None
        attempt.expiry.cancel()
        return attempt

    async def cancel(self, owner, ticket):
        if attempt := self.take(owner, ticket):
            await attempt.login.close()

    async def submit(self, owner, ticket, fields, remember=True):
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
                            or not await self.available(owner) or attempt.revision != self.shelf.library_revision):
                        return "expired"
                    # A lost response might mean a rejected PIN or a challenge.
                    # Persist the stop *before* submitting, including across updates.
                    self.incomplete.touch(exist_ok=owner.startswith("ingress:"))
                    if not await attempt.login.submit(**fields):
                        return "unknown"
                    if not remember:
                        attempt.login.credentials = None
                    # A catalogue outage after a confirmed login must not
                    # suppress the helper or lose the login at the next restart.
                    self.incomplete.unlink(missing_ok=True)
                    self.shelf.invalidate_library()
                    self.generation += 1
                    await self.shelf.adopt(attempt.login)
                    return "signed-in" if await self.account(fresh=True) == "signed-in" else "unknown"
            except TROUBLE:
                return "unknown"
            finally:
                fields.clear()
                await attempt.login.close()

    async def logout(self, owner):
        """Only an explicit shelf action can end the shared session."""
        await self.dismiss_own_form(owner)
        if self.active:
            return {"state":"busy"}
        async with self.lock:
            shelf = self.shelf
            shelf.intervene()
            # From here on every phone is a guest, so none of them can bring the old login back.
            login = shelf.go.part()
            shelf.clear_library()
            if shelf.loading:
                shelf.cancelled = True
            result = {"state":"unknown"}
            # Firefox ends with the story, also if that takes longer than anybody waits for it.
            leaving = shelf.later(shelf.leave())
            try:
                async with asyncio.timeout(60):
                    if not await asyncio.shield(leaving):
                        result["saveError"] = True
                result.update(state="signed-out", stopped=True)
            except TimeoutError:
                pass
            finally:
                await shelf.go.end(login)
            shelf.guest_at = time.monotonic()
            shelf.report("needs sign-in")
            # Other phones must recheck, also after an unknown result.
            self.generation += 1
            return result
