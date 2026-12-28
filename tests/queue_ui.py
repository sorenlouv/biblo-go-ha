"""Touch the real shelf in a fake Companion frame. No network or audio."""
import sys
from playwright.sync_api import sync_playwright
from volume_ui import APP, BOOK, SOURCE, MA, speakers, start

sys.path.insert(0, str(APP))
from book_queue import BookQueue

SECOND = dict(BOOK, id="2", title="Rævens hemmelighed")
THIRD = dict(BOOK, id="3", title="En meget lang titel på den tredje bog")
PREVIEW = dict(BOOK, id="4", title="En prøve", sample=True)


def center(locator):
    box = locator.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def touch_drag(page, source, destination, *, cancel=False):
    # Native Chromium touch input exercises pointer capture and touch-action.
    session = page.context.new_cdp_session(page)
    x, start_y = center(source)
    _, end_y = center(destination)
    try:
        for i in range(7):
            point = dict(x=x, y=start_y + (end_y - start_y) * i / 6)
            session.send("Input.dispatchTouchEvent",
                         dict(type="touchMove" if i else "touchStart", touchPoints=[point]))
        session.send("Input.dispatchTouchEvent",
                     dict(type="touchCancel" if cancel else "touchEnd", touchPoints=[]))
    finally:
        session.detach()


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
            assert data["action"] == "move"
            items.remove(book)
            items.insert(data["target"], book)
        state["queueVersion"] += 1
        route.fulfill(json=dict(queue=items, queueVersion=state["queueVersion"]))

    page, frame, errors = start(browser, width, speakers(), SOURCE, theme, playback=state, on_play=play)
    page.route("**/remote/queue", edit)
    frame.evaluate("items => {books=items; render()}", loans)
    history = frame.evaluate("window.history.length")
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
    grips = queue.get_by_role("button", name="Flyt ·")
    assert grips.count() == 2 and queue.locator("li button").count() == 4
    assert grips.first.bounding_box()["width"] >= 44 and grips.first.bounding_box()["height"] >= 44
    if width == 768:
        grips.last.press("ArrowUp")
    else:
        touch_drag(page, grips.last, grips.first)
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 3")
    assert edits[-1] == dict(action="move", id="3", target=0, version=2, timelineId="original")
    assert queue.locator("li strong").first.inner_text() == THIRD["title"]
    if width == 768:
        assert grips.first.evaluate("e => e === document.activeElement")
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
    assert grips.first.is_disabled()
    queue.get_by_role("button", name="Fjern fra kø").tap()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 5")
    assert "Køen er tom" in queue.inner_text()
    assert [e["action"] for e in edits] == ["add", "add", "move", "remove"]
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
    frame.evaluate("scrollTo(0,0)")
    frame.wait_for_function("!document.querySelector('#queue ol').style.minHeight")
    assert frame.evaluate("window.history.length") == history
    assert not errors
    page.close()


def drag_queue(browser):
    queue = BookQueue()
    for i in range(12):
        loan = dict(BOOK, id=str(10 + i), title=THIRD["title"] if i == 1 else "Bog " + str(i), edition=str(i))
        assert queue.edit("add", loan["id"], loan)
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=3600, output=MA,
                 timelineId="original", position=370, canQueue=True, **queue.status())
    edits, calls = [], []

    def edit(route):
        data = route.request.post_data_json
        edits.append(data)
        if data["version"] != queue.version:
            return route.fulfill(status=409, json=dict(error="changed"))
        assert queue.edit(data["action"], data["id"], target=data["target"])
        state.update(queue.status())
        route.fulfill(json=queue.status())

    page, frame, errors = start(browser, 390, speakers(), SOURCE, playback=state, on_play=calls.append)
    page.route("**/remote/queue", edit)
    frame.wait_for_function("!fetching")
    frame.locator("#show-queue").tap()
    grips = frame.locator('#queue [data-action="move"]')
    titles = frame.locator("#queue li strong")
    initial = titles.all_inner_texts()
    footer = frame.locator("footer").bounding_box()

    def start_drag():
        page.mouse.move(*center(grips.first))
        page.mouse.down()
        page.mouse.move(*center(grips.nth(3)), steps=5)
        assert frame.locator("#queue .lifted").count() == 1

    grips.first.tap()
    touch_drag(page, grips.first, grips.nth(2), cancel=True)
    start_drag()
    page.keyboard.press("Escape")
    page.mouse.up()
    assert titles.all_inner_texts() == initial and not edits
    for change in (dict(timelineId="replaced"), dict(queueVersion=queue.version + 1)):
        start_drag()
        frame.evaluate("update", {**state, **change})
        page.mouse.up()
        assert not frame.locator("#queue .lifted").count()
        assert not edits
        frame.evaluate("update", state)

    start_drag()
    frame.evaluate("update({...lastState, position: 371})")
    assert not edits
    page.mouse.up()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 13")
    assert edits == [dict(action="move", id="10", target=3, version=12, timelineId="original")]
    assert titles.all_inner_texts() == initial[1:4] + initial[:1] + initial[4:]
    touch_drag(page, grips.nth(3), grips.first)
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 14")
    assert titles.all_inner_texts() == initial

    # A phone can change the order just before the drop reaches the server.
    start_drag()
    assert queue.edit("move", "12", target=0)
    state.update(queue.status())
    page.mouse.up()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 15")
    assert titles.first.inner_text() == initial[2]
    assert len(edits) == 3 and queue.version == 15
    frame.locator("#notice button").tap()

    # Dragging past the player scrolls the queue and keeps the lifted book visible.
    page.mouse.move(*center(grips.first))
    page.mouse.down()
    page.mouse.move(center(grips.first)[0], footer["y"] + 50, steps=6)
    frame.wait_for_function("scrollY >= 100")
    lifted = frame.locator("#queue .lifted").bounding_box()
    assert lifted["y"] + lifted["height"] <= footer["y"]
    frame.wait_for_function("scrollY + innerHeight >= document.body.scrollHeight - 1")
    assert len(edits) == 3
    page.mouse.up()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 16")
    assert edits[-1]["target"] == 11 and titles.last.inner_text() == initial[2]
    assert frame.locator("footer").bounding_box() == footer
    page.mouse.move(*center(grips.last))
    page.mouse.down()
    page.mouse.move(center(grips.last)[0], 24, steps=6)
    frame.wait_for_function("scrollY < 150")
    assert frame.locator("#queue .lifted").bounding_box()["y"] >= frame.locator("nav").bounding_box()["height"]
    page.keyboard.press("Escape")
    page.mouse.up()
    assert len(edits) == 4
    frame.evaluate("scrollTo(0, document.body.scrollHeight)")
    grips.last.press("Home")
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 17")
    assert grips.first.evaluate("el => el === document.activeElement")
    assert center(grips.first)[1] > frame.locator("nav").bounding_box()["height"]
    assert titles.first.inner_text() == initial[2]
    # Swiping anywhere but the grip still scrolls the page.
    before = frame.evaluate("scrollY")
    touch_drag(page, titles.nth(3), titles.first)
    frame.wait_for_function("before => scrollY > before", arg=before)
    assert len(edits) == 5
    assert not calls and not page.evaluate("calls.length") and not errors
    page.close()


def missed_handoff(browser):
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=3600, output=MA,
                 timelineId="original", position=3598, point=dict(position=3598, duration=3600),
                 queue=[SECOND, THIRD], queueVersion=2, canQueue=True)
    calls = []

    def play(body):
        calls.append(body)
        state.update(book=THIRD, playing=True, finished=False, canQueue=True, queueError=False,
                     queue=[], queueVersion=4, timelineId="last")
        return state

    page, frame, errors = start(browser, 390, speakers(), SOURCE, playback=state, on_play=play)
    frame.wait_for_function("!fetching")
    frame.evaluate("update", state)
    frame.evaluate("items => {books=items; render()}", [BOOK, SECOND, THIRD])
    assert frame.evaluate("points['1'].position") == 3598
    state.update(book=SECOND, timelineId="next", queue=[THIRD], queueVersion=3, point=None)
    frame.evaluate("update", state)
    frame.wait_for_function("!points['1']")
    assert frame.locator("article[data-id='1'] .saved").is_hidden()
    state.update(playing=False, finished=True, canQueue=False, queueError=True)
    frame.evaluate("update", state)
    frame.locator("#show-queue").tap()
    retry = frame.locator("#retry-queue")
    assert retry.inner_text() == "Afspil næste bog"
    assert not calls and not page.evaluate("calls.length")
    retry.tap()
    frame.wait_for_function("!command && lastState.timelineId === 'last'")
    assert retry.is_hidden()
    assert calls == [dict(action="loan", id="3", sample=False, output=MA, fromTimeline="next")]
    assert not page.evaluate("calls.length")
    assert not errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for size, theme in [(320, "light"), (390, "dark"), (768, "light")]:
            exercise(browser, size, theme)
            print(f"Queue controls passed at {size}px ({theme})")
        drag_queue(browser)
        missed_handoff(browser)
        browser.close()
