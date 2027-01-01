"""One listener's login and loans at GO!, over the same addresses as its website.

The library's own cookies are the whole login. GO!'s player gets a copy of them
in its private Firefox. The library ends every login, so the app also keeps the ID
and the PIN to sign in again. Read only book metadata, and the name and end of the
login. Never read, keep or log GO!'s tokens or IDs.
"""
import asyncio
from datetime import datetime
from html.parser import HTMLParser
import math
import re
import time
import unicodedata

from aiohttp import ClientError, ClientSession, ClientTimeout, CookieJar
from yarl import URL

from account import Account, Credentials
from catalogue import CatalogueError, ISBN, unlisted
from errors import ShelfError
from policy import HOME, allowed

PROVIDER = URL("https://login.bib.dk/login")
CALLBACK = "auth/callback/adgangsplatformen"
SIGNED_IN, GUEST = "/user/profile", "/error/login-failed-ap"
# The login page's code while it cannot reach the library. That says nothing about the ID and the PIN.
AWAY = "sevua"
# The library ends a login after about 34 hours. Renew it well before that, so that it
# does not end during a story, and half a day is left if the library is away.
RENEWAL = 22 * 3600
# After a refusal, the least time before the same ID and PIN are sent once more.
PATIENCE = 3600


class Browser:
    """A session at the library's own sites that follows only their redirects."""

    def __init__(self):
        # Send every value exactly as the library set it.
        self.jar = CookieJar(quote_cookie=False)
        self.http = ClientSession(cookie_jar=self.jar, timeout=ClientTimeout(total=15))

    async def close(self):
        await self.http.close()

    async def walk(self, url, *, data=None):
        """Follow a sign-in or sign-out to its end. Return the last address and its status and text.

        Stop at GO!'s first ordinary page, and as soon as the address of the login page tells
        what went wrong. Only the first request can carry a form.
        """
        for _ in range(12):
            if not allowed(str(url), True):
                raise ShelfError()
            async with self.http.request("GET" if data is None else "POST", url, data=data,
                                         allow_redirects=False) as response:
                if response.status not in (301, 302, 303, 307, 308):
                    return url, response.status, await response.text()
                if data is not None and response.status in (307, 308):
                    raise ShelfError()  # Never send a form anywhere but where it was checked.
                target = url.join(URL(response.headers.get("Location", ""), encoded=True))
            url, data = target, None
            if (url.host == URL(HOME).host and not url.path.startswith("/auth/")
                    or url.with_query(None) == PROVIDER and "error" in url.query):
                return url, 0, ""
        raise ShelfError()


class _Page(HTMLParser):
    """The forms of a page, and every field with the form around it."""

    def __init__(self, text):
        super().__init__()
        self.forms, self.fields, self.inside, self.retargeted = [], [], None, False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = {name: value or "" for name, value in attrs}
        if tag == "form":
            self.inside = attrs
            self.forms.append(attrs)
        elif tag == "base":
            self.retargeted = True
        elif tag in ("input", "button", "select", "textarea"):
            self.fields.append((tag, attrs, self.inside))

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = None


def _form(url, text):
    """Read the library's own sign-in form. Refuse any other form, or one that has changed."""
    page = _Page(text)
    if url.with_query(None).with_fragment(None) != PROVIDER or len(page.forms) != 1 or page.retargeted:
        return None
    form = page.forms[0]
    action = url.join(URL(form.get("action", ""), encoded=True))
    if (form.get("method", "").lower() != "post" or form.get("target") or action.origin() != PROVIDER.origin()
            or not action.path.startswith("/login/") or action.user or action.password):
        return None

    def value(tag, ident, **expected):
        found = [field for field in page.fields if field[1].get("id") == ident]
        if len(found) != 1 or found[0][0] != tag or found[0][2] is not form:
            raise ValueError
        attrs = found[0][1]
        if (any(attrs.get(name) != text for name, text in expected.items())
                or {"disabled", "readonly", "form", "formaction", "formtarget", "formmethod"} & attrs.keys()):
            raise ValueError
        return attrs.get("value", "")

    try:
        filled = (value("input", "userid-input", name="loginBibDkUserId", type="text")
                  + value("input", "pin-input", name="pincode", type="password"))
        value("button", "borchk-submit", type="submit")
        library = value("input", "libraryname-input", name="libraryName", type="hidden")
        agency = value("input", "libraryid-input", name="agency", type="hidden")
    except ValueError:
        return None
    if filled or not 1 <= len(library) <= 160 or not re.fullmatch("[0-9]{6}", agency):
        return None
    hidden = {attrs["name"]: attrs.get("value", "") for tag, attrs, inside in page.fields
              if inside is form and tag == "input" and attrs.get("type") == "hidden" and attrs.get("name")}
    return action, hidden, {"library": library, "agency": agency}


class Login:
    """One attempt at the library's sign-in page, with cookies of its own until it succeeds."""

    def __init__(self):
        self.browser = Browser()
        self.action = self.hidden = self.branch = self.credentials = None

    async def open(self, url):
        """Return the name and number of the library that asks for the login."""
        url, status, text = await self.browser.walk(URL(url))
        if status != 200 or not (form := _form(url, text)):
            raise ShelfError()
        self.action, self.hidden, self.branch = form
        return self.branch

    async def submit(self, user, pin):
        """Send the login once. True if GO! then shows the listener's own page, False if the library refuses it."""
        url, status, _ = await self.browser.walk(self.action, data={
            **self.hidden, "loginBibDkUserId": user, "pincode": pin})
        if url.with_query(None) == URL(HOME).with_path(SIGNED_IN):
            self.credentials = dict(user=user, pin=pin, agency=self.branch["agency"], worked=time.time(), refused=0)
            return True
        # A failed login brings the login page back, or 429 after too many of them. Every reason that
        # the page gives, or none, can mean a refusal, except this one.
        if (url == self.action and status == 429
                or url.with_query(None) == PROVIDER and status in (0, 200) and url.query.get("error") != AWAY):
            return False
        raise ShelfError()

    async def close(self):
        if self.browser:
            await self.browser.close()


def _name(session):
    name = (session.get("user") or {}).get("name")
    name = unicodedata.normalize("NFC", " ".join(name.split())) if isinstance(name, str) else ""
    # Reject numeric identifiers, contact details and unexpected labels.
    if (not 1 <= len(name) <= 100 or not name[0].isalpha()
            or not all(c.isalpha() or c in " .-'’" for c in name)):
        return None
    return name


def moment(text):
    """Seconds since 1970 for one of GO!'s ISO dates, or None."""
    try:
        stamp = datetime.fromisoformat(text)
        return stamp.timestamp() if stamp.tzinfo and math.isfinite(stamp.timestamp()) else None
    except (TypeError, ValueError, OverflowError):
        return None


class Library:
    def __init__(self, home, catalogue):
        self.file = home / "library.json"
        self.incomplete = home / "login-incomplete"  # See SignIn.
        self.account = Account(home)
        self.credentials = Credentials(home)
        self.catalogue = catalogue
        self.door = asyncio.Lock()
        self.renewals = 0
        self.browser = Browser()

    def open(self):
        """Continue the login of an earlier run. Without a readable file the listener is a guest."""
        try:
            self.browser.jar.load(self.file)
        except FileNotFoundError:
            self.credentials.clear()  # Somebody has signed out, in a version before 2.2 too.
        except Exception:
            self.browser.jar.clear()

    async def close(self):
        # The profile can be opened again, and signed out there. Nothing still under way may write after that.
        closed, self.browser = self.browser, Browser()
        await closed.close()
        await self.browser.close()

    def keep(self, browser):
        if browser is self.browser:
            fresh = self.file.with_suffix(".tmp")
            try:
                browser.jar.save(fresh)
                fresh.replace(self.file)
            except OSError:
                print("GO! login could not be saved.")

    async def adopt(self, login):
        """Replace the listener's cookies with those of a completed login, and what renews it."""
        browser, login.browser = login.browser, None
        # Late replies to the previous login update its own cookies only.
        previous, self.browser = self.browser, browser
        self.renewals += 1
        self.credentials.save(login.credentials)
        self.keep(browser)
        await previous.close()

    @staticmethod
    async def exchange(browser):
        """Have GO! make a session from a login at the library. Where it then sends the listener tells whether it did."""
        async with browser.http.get(HOME + CALLBACK, allow_redirects=False) as response:
            return URL(response.headers.get("Location", ""), encoded=True).path

    def check(self, browser):
        """Nothing may go on for a listener who has signed out, or after somebody has signed in."""
        if browser is not self.browser:
            raise ShelfError("refresh")

    async def renew(self, earlier):
        """Exchange a live library login for a fresh GO! session, or sign in again. False for a guest."""
        async with self.door:
            if self.renewals != earlier:
                return True  # Another request has just done it.
            browser = self.browser
            for attempt in range(2):
                path = await self.exchange(browser)
                self.check(browser)
                if path == SIGNED_IN:
                    self.renewals += 1
                    self.keep(browser)
                    return True
                if path != GUEST:
                    raise ShelfError()
                # GO! also answers this way when the library's site is briefly
                # away. Ask again before giving up a login that should still last.
                if attempt or not self.account.load():
                    return await self.again()
                await asyncio.sleep(1)

    @property
    def due(self):
        """Whether it is time to sign in again, long before the library ends the login."""
        saved = self.credentials.load()
        return bool(saved) and time.time() - saved["worked"] > RENEWAL

    async def extend(self):
        """Sign in again while the login lasts. If that does not work now, it simply goes on."""
        async with self.door:
            if self.account.load():
                try:
                    await self.again()
                except (ClientError, TimeoutError, ShelfError):
                    print("GO! login could not be renewed yet.")

    async def again(self):
        """Sign in with what the listener last used. False if there is nothing that the library accepts.

        Any other trouble is an error. It says nothing about the ID and the PIN, so the app goes on trying.
        """
        saved, browser = self.credentials.load(), self.browser
        if not saved or time.time() - saved["refused"] < PATIENCE:
            return False
        login = Login()
        try:
            branch = await login.open((await self.catalogue.site())["login"])
            self.check(browser)
            if branch["agency"] != saved["agency"]:
                # The app has been set up for another library. That one must not get this PIN.
                self.credentials.clear()
                return False
            accepted = await login.submit(saved["user"], saved["pin"])
            if accepted and browser is not self.browser:
                await self.end(login.browser)
            self.check(browser)
            if accepted:
                # Whoever reads the loans next also asks when the new login ends.
                self.account.save({"name": (self.account.load() or {}).get("name"), "expires": None})
                await self.adopt(login)
                print("GO! login renewed.")
            elif saved["refused"]:
                self.credentials.clear()
                self.incomplete.touch()  # The development helper may have the same one.
                print("The library refused the remembered login again. Sign in on the shelf.")
            else:
                # The library's check of a login can fail for a while.
                self.credentials.save({**saved, "refused": time.time()})
                print("The library refused the remembered login. The app tries once more later.")
            return accepted
        except CatalogueError:
            raise ShelfError() from None
        finally:
            await login.close()

    async def call(self, method, path, **options):
        """One reply from the services that need this listener's login."""
        try:
            for attempt in range(2):
                renewals, browser = self.renewals, self.browser
                async with browser.http.request(method, HOME + "ap-service/" + path,
                                                allow_redirects=False, **options) as response:
                    if response.status in (200, 201):
                        # GO! currently sends JSON with Content-Type text/plain.
                        return await response.json(content_type=None)
                    reason = f"HTTP {response.status}"
                    if response.status not in (401, 403) or attempt:
                        break
                if not await self.renew(renewals):
                    raise ShelfError("login")
        except (ClientError, TimeoutError, ValueError, RuntimeError) as error:
            reason = type(error).__name__  # A session closed by a new login or a logout raises RuntimeError.
        print(f"GO! gave no answer about a listener ({reason}).")
        raise ShelfError() from None

    async def login(self):
        """Who is signed in, and until when. None if GO! does not tell."""
        try:
            async with self.browser.http.get(HOME + "auth/session", allow_redirects=False) as response:
                session = await response.json(content_type=None)
            if session["isLoggedIn"] is not True:
                return None
            return {"name": _name(session), "expires": moment(session.get("expires"))}
        except (ClientError, TimeoutError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            return None

    async def loans(self):
        """Current audiobook loans by work ID, in the library's order.

        The loan and the exact edition stay on the server. Never promote an ebook to an audiobook.
        """
        reply = await self.call("GET", "biblio/v1/loans", params={"active": "true", "limit": "250"})
        try:
            loans = [loan for loan in reply["loans"]
                     if loan["material_type"] == "audiobook" and loan["active"] is True]
            if not all(ISBN.fullmatch(loan["material_id"]) and re.fullmatch(r"[^/\s]{1,200}", loan["id"])
                       for loan in loans):
                raise ValueError
            editions = await self.catalogue.lookup(list(dict.fromkeys(loan["material_id"] for loan in loans)))
            books = {}
            for loan in loans:
                isbn = loan["material_id"]
                book = editions.get(isbn)
                if not book:  # It is still playable.
                    work, edition = unlisted(isbn)
                    book = {"id": work, "edition": edition, "cover": "", "title": " ".join(loan["title"].split()),
                            "author": " ".join(loan["author"].split())}
                if book["title"] and book["id"] not in books:
                    books[book["id"]] = {**book, "isbn": isbn, "loan": loan["id"], "end": moment(loan["end"])}
            return books
        except CatalogueError:
            raise ShelfError() from None
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ShelfError("unmatched") from None

    @property
    def stamp(self):
        """Another value for each login, also after GO! has renewed one. None for a guest."""
        return self.renewals if self.account.load() else None

    def cookies(self):
        """The login for GO!'s own page. Empty for a guest."""
        if not self.account.load():
            return []
        return [dict(name=cookie.key, value=cookie.value, url=HOME, httpOnly=True, secure=True)
                for cookie in self.browser.jar.filter_cookies(URL(HOME)).values()]

    def part(self):
        """Be a guest from now on, whoever asks. Return the session that is still signed in, for end()."""
        session, self.browser = self.browser, Browser()
        self.renewals += 1
        self.file.unlink(missing_ok=True)
        self.credentials.clear()
        return session

    async def end(self, session):
        """End a login at GO! and the library too. It is already forgotten here, also if they do not answer."""
        try:
            async with asyncio.timeout(25):
                # GO! only passes a live session on to the library's own logout.
                if await self.exchange(session) == SIGNED_IN:
                    await session.walk(URL(HOME + "auth/logout"))
        except (ClientError, TimeoutError, ShelfError, KeyError, ValueError):
            pass
        finally:
            await session.close()
