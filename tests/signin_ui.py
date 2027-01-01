"""Sign-in, sign-out and who is signed in. All requests are handled by local fixtures."""
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from volume_ui import (AUDIO, BOOK, MA, ORIGIN, PARENT, PANEL, PROFILE, SOURCE, serve_asset, serve_page, speakers,
                       start)

LIV = dict(id=1, name="Alma", signedIn=True, account="Liv Søndergaard")
GUEST = dict(LIV, signedIn=False, account=None)


def exercise(browser, width, theme, origin=ORIGIN, capture=None, *, admin=False):
    page = browser.new_page(viewport={"width":width, "height":690}, has_touch=True, is_mobile=browser.browser_type.name == "chromium",
                            color_scheme=theme)
    page.set_default_timeout(4000)
    errors, actions = [], []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    signed = False
    shelf = dict(PROFILE, source=SOURCE)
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
        if path == "/remote/accounts":
            assert req.method == "GET"
            return route.fulfill(json={"accounts":[LIV if signed else GUEST]})
        if path == "/remote/1/books":
            if signed:
                return route.fulfill(json=dict(shelf, books=[], points={}))
            return route.fulfill(status=409,json={"error":"login"})
        if path == "/remote/1/status":
            return route.fulfill(json=dict(shelf, loaded=False, playing=False))
        if path == "/remote/1/login":
            assert req.method == "POST" and req.headers.get("x-biblo") == "1"
            assert req.headers.get("origin") == origin
            assert req.headers.get("referer", origin + "/") == origin + "/"
            data = req.post_data_json
            actions.append(data["action"])
            if data["action"] == "prepare":
                assert data == {"action":"prepare"}
                return route.fulfill(json=dict(state="ready",ticket="fixture",library="Testby Bibliotekerne"))
            if data["action"] == "submit":
                assert data == dict(action="submit", ticket="fixture", user="test-id", pin="test-code", remember=True)
                signed = actions.count("submit") > 1
                return route.fulfill(json=dict(state="signed-in" if signed else "unknown"))
            if data == {"action":"logout"}:
                assert signed
                signed = False
                return route.fulfill(json=dict(state="signed-out", stopped=True))
            assert data == dict(action="cancel", ticket="fixture")
            return route.fulfill(json=dict(state="cancelled"))
        if path == "/remote/1/":
            return serve_page(route, accounts=[LIV if signed else GUEST],
                              status=dict(shelf, loaded=False, playing=False))
        if not serve_asset(route):
            errors.append(path)
            route.abort()
    page.route("**/*",handler)
    page.goto(origin+PANEL)
    frame=page.frame(name="shelf")
    frame.wait_for_function("!!lastState")
    assert not frame.locator("#empty a, #notice a, #account a").count()
    assert frame.locator("#profiles").is_hidden()
    frame.locator("#empty").get_by_role("button", name="Log ind").tap()
    dialog=frame.locator("#account")
    expect(dialog.locator("h2")).to_have_text("Log ind · Alma")
    privacy = dialog.locator("#privacy").inner_text()
    assert all(part in privacy for part in ("Bibliotekslogin", "gemmer dem på Home Assistant", "sletter dem, når du logger ud"))
    assert ("ukrypteret" in privacy) == origin.startswith("http:")
    frame.wait_for_function("!loginButton.disabled")
    assert frame.url.endswith("/remote/1/") and "Testby" in dialog.inner_text()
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

    frame.get_by_role("button", name="Profiler").tap()
    people = frame.locator("#accounts")
    expect(people.locator(".room")).to_have_text(["AlmaIkke logget indLog ind"])
    assert people.locator("#manage").is_visible() == admin
    people.get_by_role("button", name="Log ind · Alma").tap()
    for index in range(2):
        frame.wait_for_function("!loginButton.disabled")
        user.fill("test-id")
        pin.fill("test-code")
        pin.press("Enter")
        if not index:
            dialog.locator("#retry-login").tap()
            assert pin.input_value()==user.input_value()==""
    dialog.wait_for(state="hidden")
    # The list is still open and names the account that was just signed in.
    expect(people.locator(".room")).to_have_text(["AlmaLiv SøndergaardLog ud"])
    people.get_by_role("button", name="Luk").tap()
    frame.get_by_text("Ingen lånte lydbøger").wait_for()
    assert not frame.locator("#library-action").is_visible()
    frame.get_by_role("button", name="Find lydbøger").tap()
    frame.locator("#query").wait_for()
    frame.get_by_role("button", name="Mine lån").tap()
    frame.get_by_role("button", name="Profiler").tap()
    people.get_by_role("button", name="Log ud · Alma").tap()
    expect(people.locator(".room")).to_have_text(["AlmaIkke logget indLog ind"])
    expect(people.locator("#accounts-status")).to_be_empty()
    people.get_by_role("button", name="Luk").tap()
    frame.get_by_text("Log ind på biblioteket").wait_for()
    assert actions == ["prepare","cancel","prepare","submit","prepare","submit","logout"]
    assert not errors and not page.evaluate("calls.length")
    page.close()


def login_form_retries(browser, capture=None):
    state = dict(loaded=False, playing=False, source=SOURCE)
    page, _, errors = start(browser, 320, {}, SOURCE, playback=state, warm=False)
    responses = iter(["library", "login"])
    page.route("**/remote/1/books*",
               lambda route: route.fulfill(status=409, json={"error":next(responses)}))
    page.route("**/remote/accounts", lambda route: route.fulfill(json={"accounts":[GUEST]}))
    actions = []
    replies = iter(["busy", None, "unknown", "manual"])

    def login(route):
        body = route.request.post_data_json
        actions.append(body["action"])
        assert body == {"action":"prepare"}
        reply = next(replies)
        if reply is None:
            return route.abort()
        return route.fulfill(json={"state":reply})

    page.route("**/remote/1/login", login)
    page.reload()
    frame = page.frame(name="shelf")
    frame.get_by_text("Dine lån kunne ikke hentes").wait_for()
    frame.get_by_role("button", name="Profiler").tap()
    frame.get_by_role("button", name="Log ind · Alma").tap()
    dialog = frame.locator("#account")
    retry = dialog.get_by_role("button", name="Prøv igen")
    for reason in ("Et andet login er i gang", "Ingen forbindelse"):
        dialog.get_by_text(reason).wait_for()
        assert not dialog.locator("input").first.is_visible()
        retry.tap()
    dialog.get_by_text("Kunne ikke hente Bibliotekslogin").wait_for()
    assert retry.is_visible()
    if capture:
        page.screenshot(path=capture)
    dialog.get_by_role("button", name="Luk").tap()
    frame.wait_for_function("!attempt")
    frame.locator("#accounts").get_by_role("button", name="Luk").tap()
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
    assert actions == ["prepare"] * 4
    assert frame.url.endswith("/remote/1/") and not errors and not page.evaluate("calls.length")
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

    page.route("**/remote/1/login", logout)
    page.route("**/remote/accounts",
               lambda route: route.fulfill(json={"accounts":[GUEST if actions else dict(LIV, account="Anne-Lise d’Øster")]}))
    frame.wait_for_function("!fetching && books.length === 1")
    dialog = frame.locator("#accounts")
    frame.get_by_role("button", name="Profiler").tap()
    expect(dialog.locator(".room")).to_have_text(["AlmaAnne-Lise d’ØsterLog ud"])
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight")
    if capture:
        page.screenshot(path=capture)
    dialog.get_by_role("button", name="Luk").tap()
    # Looking at the list changes nothing.
    assert not actions and not page.evaluate("calls.length")
    assert frame.evaluate("lastState.playing") == playing
    assert frame.evaluate("lastState.queue.length === 1 && !!lastState.sleepUntil")
    frame.get_by_role("button", name="Profiler").tap()
    dialog.get_by_role("button", name="Log ud · Alma").tap()
    expect(dialog.locator(".room")).to_have_text(["AlmaIkke logget indLog ind"])
    expect(dialog.locator("#accounts-status")).to_have_text("" if playing else "Pladsen i bogen blev ikke gemt.")
    frame.wait_for_function("libraryError === 'login' && !books.length")
    page.wait_for_function("calls.length")
    assert page.evaluate("calls") == [["media_player", "media_stop", {"entity_id":MA}]]
    assert actions == [{"action":"logout"}]
    assert not errors and frame.url.endswith("/remote/1/")
    page.close()


def names(browser, capture=None):
    state = dict(loaded=False, playing=False, source=SOURCE, signIn=1)
    page, frame, errors = start(browser, 320, {}, SOURCE, "dark", playback=state)
    frame.wait_for_function("!fetching && books.length === 1")
    dialog, rows = frame.locator("#accounts"), frame.locator("#logins .room")
    pending = []
    page.route("**/remote/accounts", pending.append)

    def asked():
        # The browser reports a request before it asks for the answer.
        while not pending:
            page.wait_for_timeout(5)
        return pending.pop()

    def open_list():
        frame.get_by_role("button", name="Profiler").tap()
        return asked()

    old = open_list()
    dialog.get_by_role("button", name="Luk").tap()
    current = open_list()
    current.fulfill(json={"accounts":[LIV, dict(id=2, name="Max", signedIn=True, account=None),
                                      dict(id=3, name="<b>Ida</b>", signedIn=False, account=None)]})
    # A library can withhold the name. A profile's name is text, never markup.
    shown = ["AlmaLiv SøndergaardLog ud", "MaxLogget indLog ud", "<b>Ida</b>Ikke logget indLog ind"]
    expect(rows).to_have_text(shown)
    old.fulfill(json={"accounts":[dict(LIV, account="Tidligere bruger")]})
    frame.evaluate("new Promise(resolve => setTimeout(resolve, 50))")
    expect(rows).to_have_text(shown)
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight")
    if capture:
        dialog.screenshot(path=capture)
    # Another phone signs this profile in as somebody else, then the connection drops.
    for change, reply in (dict(signIn=2), dict(json={"accounts":[dict(LIV, account="Bo Test")]})), (dict(signIn=3), None):
        frame.evaluate("update", dict(state, **change))
        if reply:
            asked().fulfill(**reply)
        else:
            asked().abort()
        expect(rows).to_have_text(["AlmaBo TestLog ud"])
    expect(dialog.locator("#accounts-status")).to_have_text("Ingen forbindelse til Biblo GO! Prøv igen.")
    assert not errors and not page.evaluate("calls.length")
    page.close()


def refused_logout(browser):
    page, frame, errors = start(browser, 320, speakers(), SOURCE)
    frame.wait_for_function("!fetching && books.length === 1")
    page.route("**/remote/accounts", lambda route: route.fulfill(json={"accounts":[LIV]}))
    frame.get_by_role("button", name="Profiler").tap()
    replies = iter(["busy", "unknown", None])

    def logout(route):
        state = next(replies)
        if state is None:
            return route.abort()
        return route.fulfill(json={"state":state})

    page.route("**/remote/1/login", logout)
    for reason in ("Et andet login er i gang", "Kunne ikke logge ud", "Ingen forbindelse"):
        frame.get_by_role("button", name="Log ud · Alma").tap()
        expect(frame.locator("#accounts-status")).to_contain_text(reason)
        expect(frame.locator("#logins .room")).to_have_text(["AlmaLiv SøndergaardLog ud"])
        assert frame.evaluate("!libraryError && books.length === 1 && lastState.playing")
    assert not errors and not page.evaluate("calls.length")
    page.close()


def other_phone(browser):
    state = dict(loaded=False, playing=False, source=SOURCE, signIn=1)
    page, frame, errors = start(browser, 320, speakers(), SOURCE, "light", playback=state, warm=False)
    frame.wait_for_function("!fetching && books.length === 1")
    signed = True
    page.route("**/remote/accounts", lambda route: route.fulfill(json={"accounts":[LIV if signed else GUEST]}))
    late = []
    page.route("**/remote/1/books?refresh=1", late.append)
    with page.expect_request("**/remote/1/books?refresh=1"):
        frame.evaluate("window.oldRead = library(true); void 0")
    frame.get_by_role("button", name="Profiler").tap()
    rows = frame.locator("#logins .room")
    expect(rows).to_have_text(["AlmaLiv SøndergaardLog ud"])
    signed = False
    state.update(guest=True, signIn=2)
    frame.evaluate("update", state)
    expect(rows).to_have_text(["AlmaIkke logget indLog ind"])
    frame.locator("#accounts").get_by_role("button", name="Luk").tap()
    frame.get_by_text("Log ind på biblioteket").wait_for()
    late[0].fulfill(json=dict(PROFILE, books=[BOOK], points={}, source=SOURCE))
    frame.evaluate("oldRead")
    assert frame.evaluate("libraryError === 'login' && !books.length && !fetching")
    # After signing in on another phone the first status may still reflect the prior guest.
    # A slow but successful loan read must win over that earlier observation.
    page.route("**/remote/1/books", late.append)
    page.reload()
    frame = page.frame(name="shelf")
    frame.wait_for_function("lastState?.guest")
    late[1].fulfill(json=dict(PROFILE, books=[BOOK], points={}, source=SOURCE))
    frame.wait_for_function("books.length === 1 && !fetching")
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
        login_form_retries(browser)
        during_story(browser, True)
        during_story(browser, False)
        names(browser)
        refused_logout(browser)
        other_phone(browser)
        browser.close()

        browser = pw.firefox.launch()
        exercise(browser,390,"light")
        exercise(browser,390,"dark","http://ha.invalid")
        browser.close()
