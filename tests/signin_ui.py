"""Mobile login exercise with all requests handled by local fixtures."""
import time
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from volume_ui import APP, AUDIO, BOOK, DISPLAY, MA, ORIGIN, PARENT, PANEL, SOURCE, speakers, start


def exercise(browser, width, theme, origin=ORIGIN, capture=None, *, admin=False):
    page = browser.new_page(viewport={"width":width, "height":690}, has_touch=True, is_mobile=browser.browser_type.name == "chromium",
                            color_scheme=theme)
    page.set_default_timeout(4000)
    errors, actions = [], []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    signed = False
    display = dict(DISPLAY, outputs=DISPLAY["outputs"][:1])
    def handler(route):
        nonlocal signed
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(origin + "/"):
            return route.abort()
        assert "test-id" not in req.url and "test-code" not in req.url
        if path == PANEL:
            parent = PARENT.replace('id:"owner"', 'id:"owner",is_admin:true') if admin else PARENT
            return route.fulfill(body=parent, content_type="text/html")
        if path == "/remote/account":
            assert signed and req.method == "GET"
            return route.fulfill(json={"name":"Liv Søndergaard"})
        if path == "/remote/books":
            if signed:
                return route.fulfill(json=dict(books=[],points={},speakers=display,source=SOURCE))
            return route.fulfill(status=409,json={"error":"login"})
        if path == "/remote/status":
            return route.fulfill(json=dict(speakers=display,source=SOURCE,loaded=False,playing=False))
        if path == "/remote/login":
            assert req.method == "POST" and req.headers.get("x-biblo") == "1"
            assert req.headers.get("origin") == origin
            assert req.headers.get("referer", origin + "/") == origin + "/"
            data = req.post_data_json
            actions.append(data["action"])
            if data["action"] == "prepare":
                assert data == {"action":"prepare"}
                if signed:
                    return route.fulfill(json=dict(state="signed-in"))
                return route.fulfill(json=dict(state="ready",ticket="fixture",library="Testby Bibliotekerne"))
            if data["action"] == "submit":
                assert data == dict(action="submit", ticket="fixture", user="test-id", pin="test-code")
                signed = actions.count("submit") > 1
                return route.fulfill(json=dict(state="signed-in" if signed else "unknown"))
            if data == {"action":"logout"}:
                assert signed
                signed = False
                return route.fulfill(json=dict(state="signed-out", stopped=True))
            assert data == dict(action="cancel", ticket="fixture")
            return route.fulfill(json=dict(state="cancelled"))
        if path in ["/remote/", "/remote/shelf.css", "/remote/shelf.js", "/remote/speakers.js",
                    "/remote/volume.js", "/remote/rooms.js", "/remote/queue.js"]:
            return route.fulfill(path=APP / (path[8:] or "index.html"), headers={"Referrer-Policy":"no-referrer"})
        errors.append(path)
        route.abort()
    page.route("**/*",handler)
    page.goto(origin+PANEL)
    frame=page.frame(name="shelf")
    assert not frame.locator("#empty a, #notice a").count()
    assert frame.locator("#account a").evaluate_all("links => links.map(a => a.getAttribute('href'))") == ["profiles"]
    frame.locator("#empty").get_by_role("button", name="Log ind").tap()
    dialog=frame.locator("#account")
    dialog.wait_for()
    privacy = dialog.locator("#privacy").inner_text()
    assert "Bibliotekslogin" in privacy and "gemmer dem ikke" in privacy
    assert ("ukrypteret" in privacy) == origin.startswith("http:")
    frame.wait_for_function("!loginButton.disabled")
    frame.wait_for_function("!!lastState")
    assert frame.locator("#mine").inner_text() == "Mine lån" and not frame.locator("#output .down").count()
    assert dialog.locator("#add-account").is_visible() == admin
    assert frame.url.endswith("/remote/") and "Testby" in dialog.inner_text()
    assert dialog.evaluate("e=> e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight")
    if capture:
        page.screenshot(path=capture)
    user, pin=dialog.locator("#borrower"), dialog.locator("#pin")
    user.fill("test-id")
    pin.fill("test-code")
    assert pin.get_attribute("type") == "password"
    dialog.locator("#reveal").tap()
    assert pin.get_attribute("type") == "text"
    assert actions == ["prepare"]
    dialog.get_by_role("button", name="Luk").tap()
    frame.wait_for_function("!attempt")
    assert pin.input_value()==user.input_value()=="" and pin.get_attribute("type")=="password"
    frame.locator(".account").tap()
    for index in range(2):
        frame.wait_for_function("!loginButton.disabled")
        user.fill("test-id")
        pin.fill("test-code")
        pin.press("Enter")
        if not index:
            dialog.locator("#retry-login").tap()
            assert pin.input_value()==user.input_value()==""
    dialog.wait_for(state="hidden")
    frame.get_by_text("Ingen lånte lydbøger").wait_for()
    assert not frame.locator("#library-action").is_visible()
    frame.get_by_role("button", name="Find lydbøger").tap()
    frame.locator("#query").wait_for()
    frame.get_by_role("button", name="Mine lån").tap()
    frame.locator(".account").tap()
    dialog.get_by_text("Du er logget ind som Liv Søndergaard.").wait_for()
    dialog.get_by_role("button", name="Log ud").tap()
    frame.get_by_text("Log ind på biblioteket").wait_for()
    assert actions == ["prepare","cancel","prepare","submit","prepare","submit","logout"]
    assert not errors and not page.evaluate("calls.length")
    page.close()


def account_setup_waits_for_login(browser):
    page, frame, errors = start(browser, 390, {}, SOURCE,
                                playback=dict(source=SOURCE, loaded=False, playing=False))
    page.evaluate("hass.user.is_admin = true")
    frame.evaluate("hasAccount = false")
    pending = []
    page.route("**/remote/login", pending.append)
    page.route("**/remote/profiles", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body="Opsætning"))
    with page.expect_request("**/remote/login"):
        frame.locator(".account").tap()
    link = frame.locator("#add-account")
    assert not link.is_visible()
    pending[0].fulfill(json=dict(state="ready", ticket="fixture", library="Bibliotek"))
    link.wait_for()
    with page.expect_request("**/remote/login"):
        link.tap()
    assert pending[1].request.post_data_json == dict(action="cancel", ticket="fixture")
    assert frame.url.endswith("/remote/")
    pending[1].fulfill(json=dict(state="cancelled"))
    frame.get_by_text("Opsætning").wait_for()
    assert not errors and not page.evaluate("calls.length")
    page.close()


def native_retries(browser, capture=None):
    state = dict(loaded=False, playing=False, source=SOURCE)
    page, _, errors = start(browser, 320, {}, SOURCE, playback=state)
    responses = iter(["library", "login"])
    page.route("**/remote/books*",
               lambda route: route.fulfill(status=409, json={"error":next(responses)}))
    actions = []
    replies = iter(["busy", None, "unknown", "unknown"])

    def login(route):
        body = route.request.post_data_json
        actions.append(body["action"])
        if body == {"action":"logout"}:
            return route.fulfill(json=dict(state="signed-out", stopped=True))
        assert body == {"action":"prepare"}
        reply = next(replies)
        if reply is None:
            return route.abort()
        return route.fulfill(json={"state":reply})

    page.route("**/remote/login", login)
    page.reload()
    frame = page.frame(name="shelf")
    frame.get_by_text("Dine lån kunne ikke hentes").wait_for()
    frame.locator(".account").tap()
    dialog = frame.locator("#account")
    retry = dialog.get_by_role("button", name="Prøv igen")
    logout = dialog.get_by_role("button", name="Log ud")
    for reason in ("Et andet login er i gang", "Ingen forbindelse"):
        dialog.get_by_text(reason).wait_for()
        assert not logout.is_visible()
        retry.tap()
    logout.wait_for()
    assert retry.is_visible() and "Kunne ikke se" in dialog.inner_text()
    assert "stopper afspilningen" in dialog.inner_text() and "køen ryddes" in dialog.inner_text()
    if capture:
        page.screenshot(path=capture)
    dialog.get_by_role("button", name="Luk").tap()
    frame.wait_for_function("!attempt")
    frame.locator("#empty").get_by_role("button", name="Prøv igen").tap()
    frame.locator("#empty").get_by_role("button", name="Log ind").wait_for()
    for reason in ("session", "library", "restore", "player", "unavailable"):
        frame.evaluate("reason => report(new Error(reason))", reason)
        assert frame.locator("#notice").is_visible()
        assert not frame.locator("#notice-login").is_visible()
    frame.evaluate("report(new Error('login'))")
    frame.locator("#notice-login").tap()
    retry.wait_for()
    assert not frame.locator("#notice").is_visible()
    logout.tap()
    dialog.wait_for(state="hidden")
    frame.get_by_text("Log ind på biblioteket").wait_for()
    assert actions == ["prepare"] * 4 + ["logout"]
    assert frame.url.endswith("/remote/") and not errors and not page.evaluate("calls.length")
    page.close()


def during_story(browser, playing, capture=None):
    states = speakers()
    if not playing:
        states[AUDIO]["state"] = states[MA]["state"] = "paused"
    state = dict(loaded=True, playing=playing, source=SOURCE, book=BOOK, position=120, duration=3600,
                 signIn=1, queue=[dict(id="2", title="Anden bog")], queueVersion=1,
                 timelineId="story", sleepUntil=time.time()+900)
    page, frame, errors = start(browser, 320, states, SOURCE, "light" if playing else "dark", playback=state)
    actions = []

    def logout(route):
        body = route.request.post_data_json
        actions.append(body)
        assert body == {"action":"logout"}
        state.update(loaded=False, playing=False, book=None, queue=[], queueVersion=2,
                     sleepUntil=None, guest=True, signIn=2, timelineId="out")
        route.fulfill(json=dict(state="signed-out", stopped=True, saveError=not playing))

    page.route("**/remote/login", logout)
    page.route("**/remote/account", lambda route: route.fulfill(json={"name":"Anne-Lise d’Øster"}))
    frame.wait_for_function("!fetching && books.length === 1")
    account = frame.locator(".account")
    dialog = frame.locator("#account")
    account.tap()
    button = dialog.get_by_role("button", name="Log ud")
    button.wait_for()
    dialog.locator("#branch strong").wait_for()
    assert "Anne-Lise d’Øster. Når du logger ud, stopper afspilningen" in dialog.inner_text()
    assert not dialog.locator("input").first.is_visible()
    if capture:
        page.screenshot(path=capture)
    dialog.get_by_role("button", name="Luk").tap()
    assert not actions and not page.evaluate("calls.length")
    assert frame.evaluate("lastState.playing") == playing
    assert frame.evaluate("lastState.queue.length === 1 && !!lastState.sleepUntil")
    account.tap()
    button.tap()
    dialog.wait_for(state="hidden")
    frame.get_by_text("Log ind på biblioteket").wait_for()
    if not playing:
        frame.locator("#notice").get_by_text("Din plads i bogen blev ikke gemt.").wait_for()
    page.wait_for_function("calls.length")
    assert page.evaluate("calls") == [["media_player", "media_stop", {"entity_id":MA}]]
    assert actions == [{"action":"logout"}]
    assert not errors and frame.url.endswith("/remote/")
    page.close()


def account_identity(browser, capture=None):
    state = dict(loaded=False, playing=False, source=SOURCE, signIn=1)
    page, frame, errors = start(browser, 320, {}, SOURCE, "dark", playback=state)
    frame.wait_for_function("hasAccount && !fetching")
    page.evaluate("hass.user.is_admin = true")
    frame.evaluate("updateAddAccount()")
    dialog = frame.locator("#account")
    label = dialog.locator("#branch")
    pending = []
    page.route("**/remote/account", pending.append)
    def open_account():
        with page.expect_request("**/remote/account"):
            frame.locator(".account").tap()
        return pending.pop()
    old = open_account()
    dialog.get_by_role("button", name="Luk").tap()
    frame.wait_for_function("!accountView")
    current = open_account()
    current.fulfill(json={"name":"Liv Søndergaard"})
    label.locator("strong").wait_for()
    old.fulfill(json={"name":"Tidligere bruger"})
    assert label.inner_text() == "Du er logget ind som Liv Søndergaard."
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight")
    if capture:
        dialog.screenshot(path=capture)
    frame.evaluate("update", dict(state, signIn=2, guest=True))
    frame.wait_for_function("!accountView && !account.open")
    assert "Liv" not in label.text_content()
    assert not errors and not page.evaluate("calls.length")
    page.close()


def refused_logout(browser):
    page, frame, errors = start(browser, 320, speakers(), SOURCE)
    frame.wait_for_function("!fetching && hasAccount")
    frame.locator(".account").tap()
    replies = iter(["busy", "unknown", None])

    def logout(route):
        state = next(replies)
        if state is None:
            return route.abort()
        return route.fulfill(json={"state":state})

    page.route("**/remote/login", logout)
    for reason in ("Et andet login er i gang", "Kunne ikke bekræfte", "Ingen forbindelse"):
        frame.locator("#logout").tap()
        frame.locator("#account").get_by_text(reason).wait_for()
        assert frame.evaluate("hasAccount && lastState.playing")
    assert not errors and not page.evaluate("calls.length")
    page.close()


def other_phone(browser):
    state = dict(loaded=False, playing=False, source=SOURCE, signIn=1)
    page, frame, errors = start(browser, 320, speakers(), SOURCE, "light", playback=state)
    frame.wait_for_function("!fetching && books.length === 1")
    late = []
    page.route("**/remote/books?refresh=1", late.append)
    with page.expect_request("**/remote/books?refresh=1"):
        frame.evaluate("window.oldRead = library(true); void 0")
    frame.locator(".account").tap()
    frame.locator("#logout").wait_for()
    state.update(guest=True, signIn=2)
    frame.evaluate("update", state)
    frame.locator("#account").wait_for(state="hidden")
    frame.get_by_text("Log ind på biblioteket").wait_for()
    late[0].fulfill(json=dict(books=[BOOK], points={}, speakers=DISPLAY, source=SOURCE))
    frame.evaluate("oldRead")
    assert frame.evaluate("!hasAccount && !books.length && !fetching")
    # After signing in on another phone the first status may still reflect the prior guest.
    # A slow but successful loan read must win over that earlier observation.
    page.route("**/remote/books", late.append)
    page.reload()
    frame = page.frame(name="shelf")
    frame.wait_for_function("lastState?.guest")
    late[1].fulfill(json=dict(books=[BOOK], points={}, speakers=DISPLAY, source=SOURCE))
    frame.wait_for_function("hasAccount && books.length === 1 && !fetching")
    state.update(guest=False)
    frame.evaluate("update", state)
    assert frame.evaluate("!libraryError && books.length === 1")
    assert not errors and not page.evaluate("calls.length")
    page.close()


if __name__=="__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        exercise(browser,320,"light")
        exercise(browser,390,"dark")
        exercise(browser,320,"light","http://192.0.2.1:8123",admin=True)
        account_setup_waits_for_login(browser)
        native_retries(browser)
        during_story(browser, True)
        during_story(browser, False)
        account_identity(browser)
        refused_logout(browser)
        other_phone(browser)
        browser.close()

        browser = pw.firefox.launch()
        exercise(browser,390,"light")
        exercise(browser,390,"dark","http://ha.invalid")
        browser.close()
