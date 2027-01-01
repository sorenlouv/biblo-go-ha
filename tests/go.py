"""An offline GO!: its website with the player, and the library's login.

One Unix socket answers for every address, both to the app and to Firefox, so nothing leaves the machine.
The replies have the form that the real services had in December 2026. Every name and number is invented.
"""
from contextlib import suppress
import json
from pathlib import Path
import re
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
from aiohttp import ClientError, ClientSession, DummyCookieJar, UnixConnector, web
from playwright.async_api import Error as BrowserError
from yarl import URL

SITE, LIBRARY = "www.go.example.dk", "www.example.dk"
SDK = "europe-west1-example-prod.cloudfunctions.net"
COVER = "https://fbiinfo-present.dbc.dk/images/id/240px!test"
USER, PIN, NAME = "fixture-id", "fixture-code", "Liv Søndergaard"

FORM = """<form method="post" id="borchk-login-form" action="/login/identityProviderCallback/borchk/abc">
<input id="libraryid-input" type="hidden" name="agency" value="700000">
<input id="libraryname-input" type="hidden" name="libraryName" value="Testby">
<input id="userid-input" type="text" name="loginBibDkUserId">
<input id="pin-input" type="password" name="pincode">
<button id="borchk-submit" type="submit">Log ind</button></form>"""

# GO!'s page keeps one player. An address with a loan opens that loan in it, and
# the page returns to the address it came from. The player starts paused. When its
# bar closes or is replaced, GO! empties the player, also of the book it has just got.
PAGE = """<!doctype html><html lang="da"><meta charset="utf-8"><title>GO!</title><body>
<script>
const listener = LISTENER, silent = SILENT, follows = FOLLOWS, eager = EAGER, state = {loan: null};
var slider, toggle, played = [], clicks = 0;
customElements.define("wdb-player-bar", class extends HTMLElement {
    close() { this.remove(); }
    disconnectedCallback() {
        queueMicrotask(() => { state.loan = null; document.querySelector("wdb-player-bar")?.remove(); });
    }
});
// The container test listens to the sound of a book.
let sound;
function hum(tone) {
    sound?.close();
    sound = null;
    if (!tone) return;
    sound = new AudioContext();
    const source = sound.createOscillator(), gain = sound.createGain();
    source.frequency.value = tone;
    gain.gain.value = .1;
    source.connect(gain).connect(sound.destination);
    source.start();
}
function mount({seconds, start, wait, tone}) {
    document.querySelector("wdb-player-bar")?.remove();
    const bar = document.createElement("wdb-player-bar"), host = bar.attachShadow({mode: "open"});
    host.innerHTML = `<button aria-label="Afspil">Afspil</button>
        <input type="range" min="0" max="${seconds}" step="${seconds / 1000}" value="0"
               aria-label="Tidsskyder" aria-valuenow="0">`;
    slider = host.querySelector("input");
    toggle = host.querySelector("button");
    played = [];
    toggle.onclick = () => {
        const wasPaused = toggle.ariaLabel === "Afspil";
        if (wasPaused) played.push(+slider.getAttribute("aria-valuenow"));
        toggle.ariaLabel = wasPaused ? "Pause" : "Afspil";
        if (tone) hum(wasPaused && tone);
    };
    slider.onchange = () => slider.setAttribute("aria-valuenow", slider.value);
    // GO! can restore its own place after the controls have appeared.
    toggle.disabled = Boolean(wait);
    setTimeout(() => { slider.setAttribute("aria-valuenow", start); toggle.disabled = false; }, wait);
    if (!wait) slider.setAttribute("aria-valuenow", start);
    document.body.append(bar);
    if (eager) toggle.click();
}
var ask = text => {
    if (silent) return;
    document.querySelector("[role=dialog]")?.remove();
    document.body.insertAdjacentHTML("beforeend", `<div role="dialog">${text}</div>`);
};
async function call(name) {
    const answer = await fetch("https://SDK/" + name);
    // The player signs in again by itself when its login is outdated.
    return answer.status === 401 ? fetch("https://SDK/" + name) : answer;
}
async function open_loan(loan) {
    if (!listener || state.loan === loan) return;  // GO! keeps the player of the loan it has.
    state.loan = loan;
    const device = localStorage["@wdb/device-id"] ??= crypto.randomUUID();
    const known = await call("Devices-add?device=" + device);
    call("Checkouts-update_last_opened").catch(() => {});  // GO!'s player goes on without it.
    const answer = known.ok || eager ? await call("Streaming-audiobook_playlist?checkoutId=" + loan) : known;
    if (!answer.ok) return ask("Du kan ikke lytte her");
    if (state.loan === loan) mount(await answer.json());
}
async function open_sample(isbn) {
    state.loan = null;
    mount(await (await fetch("/ap-service/biblio/v1/samples/" + isbn)).json());
}
</script>CONTENT</body></html>"""
# The page for opening a loan. Next.js follows the address without loading anything.
READER = """<script>
const push = history.pushState.bind(history);
history.pushState = (...args) => { push(...args); follow(); };
async function follow() {
    const loan = new URLSearchParams(location.search).get("loanId");
    if (!follows || !loan || loan === "-") return;
    await open_loan(loan);
    if (listener) history.back();
}
window.next = {router: {}};
follow();
</script>"""


class Go:
    """The world outside the app. Tests change its attributes, and read what the app asked for."""

    def __init__(self):
        self.form, self.agency_page = FORM, "/login"
        self.patrons, self.sessions = set(), set()
        self.reject = ""  # Why the login page does not let anybody in, in its own code.
        self.lost = False  # A reply to a login that never arrives.
        self.name, self.expires = NAME, "2099-01-01T00:00:00.000Z"
        self.loans, self.works = [], []
        self.recordings = {}  # What the player shows of each loan.
        self.samples = {}  # The same for free samples, by ISBN.
        self.hydration = 0  # Milliseconds before the buttons on the page of a book work.
        self.follows = True  # Whether the page for a loan opens it from its address.
        self.silent = False  # A refusal without a dialog.
        self.eager = False  # A player that starts by itself, and goes on although GO! refuses the device.
        self.outdated = 0  # How many more calls to the sound service come with a login that has ended.
        self.greeting = ""  # A dialog that meets the listener on the page of a book.
        self.asked = []
        self.logins = self.logouts = 0
        self.down = ()  # Parts of addresses that drop the connection.
        self.answers = {}  # Part of an address → HTTP status to give instead.
        self.gates = {}  # Part of an address → event to wait for before replying.

    async def __aenter__(self):
        self.folder = tempfile.TemporaryDirectory(prefix="go")
        self.path = self.folder.name + "/s"
        app = web.Application(client_max_size=1 << 20)
        app.router.add_route("*", "/{path:.*}", self.answer)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=.1, tcp_keepalive=False)
        await self.runner.setup()
        await web.UnixSite(self.runner, self.path).start()
        self.clients = []
        self.firefox = self.session(cookie_jar=DummyCookieJar())
        return self

    async def __aexit__(self, *error):
        for gate in self.gates.values():
            gate.set()
        for client in self.clients:
            await client.close()
        await self.runner.cleanup()
        self.folder.cleanup()

    def session(self, **options):
        """A client for which every https address leads here."""
        client = ClientSession(connector=UnixConnector(self.path), **options)
        self.clients.append(client)
        return client

    async def route(self, route):
        """Answer Firefox like the app itself."""
        request = route.request
        with suppress(BrowserError):  # The page has gone.
            try:
                async with self.firefox.request(request.method, request.url, headers=await request.all_headers(),
                                                data=request.post_data_buffer, allow_redirects=False) as reply:
                    body = await reply.read()
            except ClientError:
                return await route.abort()
            await route.fulfill(status=reply.status, headers=dict(reply.headers), body=body)

    # What tests set up and look at.

    def lend(self, book, **recording):
        """Borrow a book. The number of its work also makes its ISBN and its loan."""
        number = book["id"].rsplit(":", 1)[1]
        isbn, loan = "978" + number.zfill(10), "loan-" + number
        self.loans.append(dict(active=True, author=book.get("author") or "Forfatter", id=loan, license="pay-per-use",
                               material_id=isbn, material_type="audiobook", title=book["title"], uid="patron",
                               start="2026-12-01T10:00:00.000Z", end="2099-01-01T10:00:00.000Z"))
        self.works.append(work(book["id"], book["title"], edition(isbn, pid=book.get("edition"))))
        self.recordings[loan] = {"seconds": 7200, "start": 0, "wait": 0, **recording}
        return dict(isbn=isbn, loan=loan)

    def count(self, part):
        return sum(part in address for address in self.asked)

    @property
    def opened(self):
        """The loans that GO!'s player has asked for, in turn."""
        return re.findall(r"checkoutId=([^&\s]+)", "\n".join(self.asked))

    def sign_in(self, jar, patron="known"):
        """Give a cookie jar a login that the library still knows."""
        self.patrons.add(patron)
        jar.update_cookies_from_headers([f"SSESSexample={patron}; Domain=.example.dk; Path=/; Secure; HttpOnly"],
                                        URL(f"https://{LIBRARY}/"))

    # The services.

    async def answer(self, request):
        reply = await self.reply(request)
        if request.host == SDK:
            reply.headers["Access-Control-Allow-Origin"] = "*"
        return reply

    async def reply(self, request):
        address = f"{request.host}{request.path_qs}"
        self.asked.append(f"{request.method} {address}")
        for part, gate in list(self.gates.items()):
            if part in address:
                await gate.wait()
        if any(part in address for part in self.down):
            request.transport.close()
            return web.Response()
        for part, status in self.answers.items():
            if part in address:
                return web.json_response({"error": {"status": "UNKNOWN"}}, status=status)
        serve = {SITE: self.site, LIBRARY: self.library, "login.bib.dk": self.provider, SDK: self.sound}.get(request.host)
        try:
            reply = serve and await serve(request, request.path)
        except ConnectionResetError:
            return web.Response()  # The app gave up before it had sent everything.
        return reply or web.Response(status=404)

    @staticmethod
    def text(data, status=200):
        # GO!'s proxy sends JSON as plain text.
        return web.Response(text=json.dumps(data), status=status, content_type="text/plain")

    def signed_in(self, request):
        return request.cookies.get("go-session.0") in self.sessions

    async def site(self, request, path):
        if path == "/search":
            config = {"dplCmsConfig": {
                "loginUrls": {"adgangsplatformen": f"https://{LIBRARY}/login?current-path=/go"}}}
            text = json.dumps("7:" + json.dumps(["$", "$L1", None, config], separators=(",", ":")))
            page = web.Response(text='<script>self.__next_f.push([1,"1:null\\n"])</script>'
                                     f"<script>self.__next_f.push([1,{text}])</script>", content_type="text/html")
            page.set_cookie("go-tokens:library-token", "anonymous", secure=True, httponly=True)
            return page
        if path == "/auth/callback/adgangsplatformen":
            patron = request.cookies.get("SSESSexample")
            if patron not in self.patrons:
                return web.Response(status=307, headers={"Location": "/error/login-failed-ap"})
            reply = web.Response(status=307, headers={"Location": "/user/profile"})
            session = f"{patron}-{len(self.sessions)}"
            self.sessions.add(session)
            for part, value in (("0", session), ("1", "rest")):
                reply.set_cookie("go-session." + part, value, secure=True, httponly=True)
            return reply
        if path == "/auth/session":
            if not self.signed_in(request):
                return web.json_response({"isLoggedIn": False})
            return web.json_response({"isLoggedIn": True, "type": "adgangsplatformen", "expires": self.expires,
                                      "user": {"name": self.name}})
        if path == "/auth/logout":
            self.logouts += 1
            known = self.signed_in(request)
            self.sessions.discard(request.cookies.get("go-session.0"))
            reply = web.Response(status=307, headers={
                "Location": f"https://{LIBRARY}/logout" if known else "/"})
            reply.del_cookie("go-session.0")
            reply.del_cookie("go-session.1")
            return reply
        if path.startswith("/ap-service/biblio/v1/samples/"):
            isbn = path.rsplit("/", 1)[1]
            return self.text(self.samples.get(isbn, {}), 200 if isbn in self.samples else 404)
        if path == "/ap-service/fbi":
            if not request.cookies.get("go-tokens:library-token"):
                return self.text({}, 401)
            body = await request.read()
            asked = json.loads(body)
            # The proxy forwards the original length with a compact copy of the text.
            assert body == json.dumps(asked, ensure_ascii=False, separators=(",", ":")).encode()
            return self.text(self.catalogue(asked["variables"]))
        if path.startswith("/ap-service/biblio/v1/"):
            if not self.signed_in(request):
                return self.text({}, 401)
            if path.endswith("/loans"):
                assert dict(request.query) == {"active": "true", "limit": "250"}
                return self.text({"loans": self.loans, "pagination": {}})
        if path.startswith("/work/"):
            return self.page(request, path)

    def page(self, request, path):
        """What GO! shows Firefox: its player, and what a listener can press on the page of a book."""
        ident, reader = path.removeprefix("/work/").removesuffix("/read"), path.endswith("/read")
        content = READER if reader else self.buttons(ident, self.signed_in(request))
        page = PAGE.replace("SDK", SDK).replace("CONTENT", content)
        for name, value in (("LISTENER", self.signed_in(request)), ("SILENT", self.silent), ("FOLLOWS", self.follows),
                            ("EAGER", self.eager)):
            page = page.replace(name, json.dumps(value))
        return web.Response(text=page, content_type="text/html")

    def buttons(self, ident, listener):
        def button(name, action, kind=""):
            return f'<button {kind} aria-label="{name}" onclick="clicks++; {action}" disabled>{name}</button>'

        isbns = [i["value"] for w in self.works if w["workId"] == ident for m in w["manifestations"]["all"]
                 for i in m["identifiers"]]
        out = [button("Prøv lydbog", f"open_sample('{isbn}')") for isbn in isbns if isbn in self.samples]
        if not listener:
            out.append(button("Login", "", 'data-cy="profile-button"'))
        else:
            out += [button("Lyt til lydbog", f"open_loan('{loan['id']}')", 'data-cy="work-page-button-logged-in"')
                    for loan in self.loans if loan["material_id"] in isbns]
        greeting = f"ask({json.dumps(self.greeting)});" if self.greeting else ""
        return "".join(out) + f"""<script>{greeting} setTimeout(() => {{
            for (const button of document.querySelectorAll("button")) button.disabled = false; }}, {self.hydration})</script>"""

    def catalogue(self, variables):
        if "cql" in variables:
            isbns = re.findall("term.isbn=([0-9]{13})", variables["cql"])
            found = [w for w in self.works if any(i["value"] in isbns for m in w["manifestations"]["all"]
                                                  for i in m["identifiers"])]
            return {"data": {"complexSearch": {"works": found}}}
        words = variables["q"]["all"].casefold()
        found = [w for w in self.works if words in w["titles"]["full"][0].casefold()]
        start = variables["offset"]
        return {"data": {"search": {"hitcount": len(found), "works": found[start:start + variables["limit"]]}}}

    async def library(self, request, path):
        if path == "/login":
            return web.Response(status=302, headers={"Location": "https://login.bib.dk/login?token=abc&agency=700000"})
        if path == "/openid-connect/adgangsplatformen":
            patron = f"patron-{len(self.patrons)}"
            self.patrons.add(patron)
            reply = web.Response(status=302, headers={"Location": f"https://{SITE}/auth/callback/adgangsplatformen"})
            reply.set_cookie("SSESSexample", patron, domain="." + LIBRARY.removeprefix("www."), secure=True,
                             httponly=True)
            return reply
        if path == "/logout":
            self.patrons.discard(request.cookies.get("SSESSexample"))
            return web.Response(status=302, headers={"Location": f"https://{SITE}/"})

    async def provider(self, request, path):
        if request.method == "GET" and path == "/login":
            return web.Response(text="<html><head></head><body>" + self.form + "</body></html>", content_type="text/html")
        if request.method == "POST":
            self.logins += 1
            form = dict(await request.post())
            if self.lost:
                request.transport.close()
                return web.Response()
            assert (form.pop("agency"), form.pop("libraryName")) == ("700000", "Testby")
            reason = self.reject or form != {"loginBibDkUserId": USER, "pincode": PIN} and "bonfd"
            if reason:
                return web.Response(status=302, headers={"Location": f"/login?token=abc&error={reason}&retries=2"})
            return web.Response(status=302, headers={
                "Location": f"https://{LIBRARY}/openid-connect/adgangsplatformen?code=1&state=2"})

    async def sound(self, request, path):
        """GO!'s own player asks its sound service, and shows the time bar from the answer."""
        if self.outdated:
            self.outdated -= 1
            return web.json_response({"error": {"status": "UNAUTHENTICATED"}}, status=401)
        if path in ("/Devices-add", "/Checkouts-update_last_opened"):
            return web.json_response({})
        recording = self.recordings.get(request.query.get("checkoutId"))
        return recording and web.json_response(recording)


def edition(isbn, *, pid=None, year=2020, code="AUDIO_BOOK_ONLINE", kind="PUBLIZON", cover=COVER):
    return {"pid": pid or "870970-basis:" + isbn, "identifiers": [{"type": kind, "value": isbn}],
            "materialTypes": [{"materialTypeSpecific": {"code": code}}],
            "edition": {"publicationYear": {"year": year}},
            "cover": {"small": {"url": cover}, "thumbnail": cover + "thumb"}}


def work(ident, title, *editions, creators=("Forfatter",)):
    return {"workId": ident, "titles": {"full": [title]}, "creators": [{"display": name} for name in creators],
            "manifestations": {"all": list(editions)}}
