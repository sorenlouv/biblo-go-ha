"""Touch the real shelf in a fake Companion frame. No network or audio."""
from playwright.sync_api import sync_playwright
from volume_ui import BOOK, SOURCE, MA, speakers, start

SECOND = dict(BOOK, id="2", title="Rævens hemmelighed")
THIRD = dict(BOOK, id="3", title="En meget lang titel på den tredje bog")
PREVIEW = dict(BOOK, id="4", title="En prøve", sample=True)


def exercise(browser, width, theme):
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=3600, output=MA,
                 timelineId="original", position=370, queue=[], queueVersion=0, canQueue=True)
    calls, edits = [], []
    loans = [BOOK, SECOND, THIRD]

    def play(body):
        calls.append(body)
        state.update(book=SECOND, queue=[THIRD], queueVersion=4, timelineId="new")
        return state

    def edit(route):
        data = route.request.post_data_json
        edits.append(data)
        assert data["timelineId"] == state["timelineId"] and data["version"] == state["queueVersion"]
        book = next(b for b in loans if b["id"] == data["id"])
        items = state["queue"]
        if data["action"] == "add":
            items.append(book)
        elif data["action"] == "remove":
            items.remove(book)
        else:
            items.reverse()
        state["queueVersion"] += 1
        route.fulfill(json=dict(queue=items, queueVersion=state["queueVersion"]))

    page, frame, errors = start(browser, width, speakers(), SOURCE, theme, playback=state, on_play=play)
    page.route("**/remote/queue", edit)
    frame.evaluate("items => {books=items; render()}", loans)
    footer = frame.locator("footer").bounding_box()
    count = frame.locator("#show-queue small")
    first = frame.locator("article[data-id='2'] .listen")
    third = frame.locator("article[data-id='3'] .listen")
    for number, item in enumerate([first, third], 1):
        item.tap()
        assert frame.locator("#book-choice").is_visible()
        assert frame.locator("#book-choice").evaluate("e => e.scrollWidth <= e.clientWidth")
        assert not calls and not page.evaluate("calls.length")
        frame.locator("#enqueue").tap()
        frame.wait_for_function("v => !editingQueue && lastState.queueVersion === v", arg=number)
        assert count.inner_text() == str(number)
        assert item.locator(".queued").inner_text() == "Nr. " + str(number)
    first.tap()
    assert frame.locator("#enqueue").inner_text() == "Allerede tilføjet til kø"
    assert frame.locator("#enqueue").is_disabled()
    assert frame.locator("#play-now").is_enabled()
    assert not frame.locator("#play-now").evaluate("e => e === document.activeElement")
    frame.locator("#book-choice form button").tap()
    frame.locator("#show-queue").tap()
    queue = frame.locator("#queue")
    queue.wait_for()
    assert frame.url.endswith("#ko") and frame.locator("#cards").is_hidden()
    assert not frame.locator("dialog[open]").count()
    assert frame.locator("footer").bounding_box() == footer
    assert queue.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert queue.get_by_role("button", name="Flyt op").first.is_disabled()
    assert queue.get_by_role("button", name="Flyt ned").last.is_disabled()
    queue.get_by_role("button", name="Flyt op").last.tap()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 3")
    assert queue.locator("li strong").first.inner_text() == THIRD["title"]
    frame.locator("#mine").tap()
    assert not calls and not page.evaluate("calls.length")
    assert frame.locator("footer").bounding_box() == footer
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    first.tap()
    frame.locator("#play-now").tap()
    frame.wait_for_function("!command && lastState.timelineId === 'new'")
    assert calls == [dict(action="loan", id="2", sample=False, output=MA, fromTimeline="original")]
    assert not page.evaluate("calls.length")
    frame.locator("#show-queue").tap()
    queue.get_by_role("button", name="Fjern fra kø").tap()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 5")
    assert "Køen er tom" in queue.inner_text()
    assert [e["action"] for e in edits] == ["add", "add", "up", "remove"]
    frame.locator("#mine").tap()
    third.tap()
    state["timelineId"] = "changed"
    frame.evaluate("update", state)
    assert not frame.locator("#book-choice").is_visible()
    frame.evaluate("items => {results=items}", [THIRD, PREVIEW])
    frame.locator("#find").tap()
    frame.locator("#query").wait_for()
    third.tap()
    assert frame.locator("#book-choice").is_visible()
    frame.locator("#book-choice form button").tap()
    assert not frame.locator("article[data-id='4'] .queued").is_visible()
    # The list must not recentre or scroll up on deletion near the bottom.
    loans.extend(dict(THIRD, id=str(i), title="Bog " + str(i)) for i in range(10, 28))
    state.update(queue=loans[3:], queueVersion=6)
    frame.evaluate("update", state)
    frame.locator("#show-queue").tap()
    queue.wait_for()
    frame.evaluate("scrollTo(0, document.body.scrollHeight)")
    y = frame.evaluate("scrollY")
    assert y > 0
    remove = queue.get_by_role("button", name="Fjern fra kø")
    previous = remove.nth(-2).bounding_box()
    remove.last.tap()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 7")
    assert frame.evaluate("scrollY") == y
    assert remove.last.bounding_box() == previous
    assert frame.locator("footer").bounding_box() == footer
    assert not errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for size, theme in [(320, "light"), (390, "dark"), (768, "light")]:
            exercise(browser, size, theme)
            print(f"Queue controls passed at {size}px ({theme})")
        browser.close()
