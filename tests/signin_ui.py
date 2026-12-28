"""Mobile login exercise with all requests handled by local fixtures."""
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from volume_ui import APP, DISPLAY, ORIGIN, PARENT, PANEL, SOURCE


def exercise(browser, width, theme, origin=ORIGIN, capture=None):
    page = browser.new_page(viewport={"width":width, "height":690}, has_touch=True, is_mobile=browser.browser_type.name == "chromium",
                            color_scheme=theme)
    page.set_default_timeout(4000)
    errors, actions = [], []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    signed = False
    def handler(route):
        nonlocal signed
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(origin + "/"):
            return route.abort()
        assert "test-id" not in req.url and "test-code" not in req.url
        if path == PANEL:
            return route.fulfill(body=PARENT, content_type="text/html")
        if path == "/remote/books":
            if signed:
                return route.fulfill(json=dict(books=[],points={},speakers=DISPLAY,source=SOURCE))
            return route.fulfill(status=409,json={"error":"login"})
        if path == "/remote/status":
            return route.fulfill(json=dict(speakers=DISPLAY,source=SOURCE,loaded=False,playing=False))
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
            assert data == dict(action="cancel", ticket="fixture")
            return route.fulfill(json=dict(state="cancelled"))
        if path in ["/remote/", "/remote/shelf.css", "/remote/shelf.js", "/remote/speakers.js",
                    "/remote/volume.js", "/remote/queue.js"]:
            return route.fulfill(path=APP / (path[8:] or "index.html"), headers={"Referrer-Policy":"no-referrer"})
        errors.append(path)
        route.abort()
    page.route("**/*",handler)
    page.goto(origin+PANEL)
    frame=page.frame(name="shelf")
    frame.locator("#empty a").tap()
    dialog=frame.locator("#account")
    dialog.wait_for()
    privacy = dialog.locator("#privacy").inner_text()
    assert "Bibliotekslogin" in privacy and "gemmer dem ikke" in privacy
    assert ("ukrypteret" in privacy) == origin.startswith("http:")
    frame.wait_for_function("!loginButton.disabled")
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
    assert actions == ["prepare","cancel","prepare","submit","prepare","submit"]
    assert not errors and not page.evaluate("calls.length")
    page.close()


if __name__=="__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        exercise(browser,320,"light")
        exercise(browser,390,"dark")
        exercise(browser,320,"light","http://192.0.2.1:8123")
        browser.close()

        browser = pw.firefox.launch()
        exercise(browser,390,"light")
        exercise(browser,390,"dark","http://ha.invalid")
        browser.close()
