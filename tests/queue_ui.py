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


def touch_drag(page, source, destination, *, cancel=False, before_release=None):
    # Native Chromium touch input exercises pointer capture and touch-action.
    session = page.context.new_cdp_session(page)
    x, start_y = center(source)
    _, end_y = center(destination)
    try:
        for i in range(7):
            point = dict(x=x, y=start_y + (end_y - start_y) * i / 6)
            session.send("Input.dispatchTouchEvent",
                         dict(type="touchMove" if i else "touchStart", touchPoints=[point]))
        if before_release:
            before_release()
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
    page.route("**/remote/1/queue", edit)
    frame.wait_for_function("!fetching")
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
        page.mouse.move(*center(grips.last))
        page.mouse.down()
        page.mouse.move(*center(grips.first), steps=6)
        page.mouse.up()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 3")
    assert edits[-1] == dict(action="move", id="3", target=0, version=2, timelineId="original")
    assert queue.locator("li strong").first.inner_text() == THIRD["title"]
    if width == 768:
        assert grips.first.evaluate("e => e === document.activeElement")
    frame.locator("#mine").tap()
    queue.wait_for(state="hidden")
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
    # Keep raw CDP touch injection after Playwright's taps. On Linux the
    # first tap after a synthetic swipe can be consumed by Chromium.
    touch_drag(page, grips.nth(1), grips.first)
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 8")
    assert edits[-1] == dict(action="move", id="11", target=0, version=7, timelineId="changed")
    assert queue.locator("li strong").first.inner_text() == "Bog 11"
    assert frame.evaluate("window.history.length") == history
    assert not errors
    page.close()


def drag_queue(browser):
    queue = BookQueue()
    for i in range(12):
        title = " – ".join([THIRD["title"]] * 3) if i == 1 else "Bog " + str(i)
        loan = dict(BOOK, id=str(10 + i), title=title, edition=str(i))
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
    page.route("**/remote/1/queue", edit)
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
    assert not frame.locator("#queue .lifted, #queue .dragging").count()
    assert titles.evaluate_all("nodes => nodes.every(node => !node.parentNode.style.transform)")
    # Leave platform shortcuts alone. Use a synthetic event to avoid triggering
    # the browser's own animated scroll while exercising the next gesture.
    assert grips.first.evaluate("""el => el.dispatchEvent(new KeyboardEvent('keydown', {
        key:'ArrowDown', metaKey:true, bubbles:true, cancelable:true
    }))""")
    grips.first.press("ArrowUp")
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
    assert titles.all_inner_texts() == initial and frame.evaluate("scrollY") == 0

    # A phone can change the order just before the drop reaches the server.
    start_drag()
    assert queue.edit("move", "12", target=0)
    state.update(queue.status())
    page.mouse.up()
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 15")
    assert titles.first.inner_text() == initial[2]
    assert len(edits) == 3 and queue.version == 15
    frame.get_by_role("button", name="Luk besked").click()
    frame.locator("#notice").wait_for(state="hidden")

    # Dragging past the player scrolls the queue and keeps the lifted book visible.
    def wait_for_bottom():
        frame.wait_for_function("scrollY >= 100")
        lifted = frame.locator("#queue .lifted").bounding_box()
        assert lifted["y"] + lifted["height"] <= footer["y"]
        frame.wait_for_function("scrollY + innerHeight >= document.body.scrollHeight - 1")
        assert len(edits) == 3

    touch_drag(page, grips.first, frame.locator("footer"), before_release=wait_for_bottom)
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
    # Keep the whole wrapped title above the player after a keyboard move.
    grips.nth(2).press("End")
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 18")
    assert titles.last.inner_text() == initial[1]
    last = frame.locator("#queue li").last.bounding_box()
    assert last["y"] + last["height"] <= footer["y"]
    grips.last.press("ArrowDown")
    grips.last.press("Home")
    frame.wait_for_function("!editingQueue && lastState.queueVersion === 19")
    # Swiping anywhere but the grip still scrolls the page.
    before = frame.evaluate("scrollY")
    touch_drag(page, titles.nth(3), titles.first)
    frame.wait_for_function("before => scrollY > before", arg=before)
    assert len(edits) == 7
    assert not calls and not page.evaluate("calls.length") and not errors
    page.close()


def drag_edges(browser):
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=3600, output=MA,
                 timelineId="original", position=370, canQueue=True, queueVersion=0,
                 queue=[dict(id=str(n), title="Bog " + str(n)) for n in range(10, 25)])
    page, frame, errors = start(browser, 390, speakers(), SOURCE, playback=state)
    edits = []

    def acknowledge(route):
        edits.append(route.request.post_data_json)
        state["timelineId"] = "new"
        frame.evaluate("update", state)
        route.fulfill(json=dict(queueVersion=1, queue=state["queue"][::-1]))

    page.route("**/remote/1/queue", acknowledge)
    frame.wait_for_function("!fetching")
    frame.locator("#show-queue").tap()
    grips = frame.locator('#queue [data-action="move"]')
    rows = frame.locator("#queue li")
    lifted = frame.locator("#queue .lifted")

    def cancel():
        page.keyboard.press("Escape")
        page.mouse.up()
        assert not lifted.count() and not edits

    # A wrapped row may start behind the tabs or player. Picking it up must
    # never shift the list in the opposite direction, even for a tiny drag.
    row = rows.nth(7)
    row.evaluate("el => el.style.height = '120px'")
    for direction, edge in [(-1, "nav"), (1, "footer")]:
        bounds = frame.locator(edge).bounding_box()
        boundary = bounds["y"] + bounds["height"] if direction < 0 else bounds["y"]
        row.evaluate("(el,y) => scrollBy(0,el.getBoundingClientRect().top + 60 - y)", boundary)
        x, y = center(grips.nth(7))
        page.mouse.move(x, y - direction * 14)
        page.mouse.down()
        page.mouse.move(x, y - direction * 8)
        assert lifted.count() == 1
        opposite = rows.nth(7 - direction)
        assert not opposite.evaluate("el => el.style.transform")
        cancel()

    # With less than two rows visible the two scroll zones must stay separate.
    page.set_viewport_size(dict(width=667, height=300))
    # Measure after the volume slider has moved back into the player.
    frame.locator("#level").wait_for()
    row.evaluate("el => {el.style.height='';scrollBy(0,el.getBoundingClientRect().top - 45)}")
    x, y = center(grips.nth(7))
    top = frame.locator("nav").bounding_box()["height"]
    bottom = frame.locator("footer").bounding_box()["y"]
    before = frame.evaluate("scrollY")
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, (top + bottom) / 2)
    frame.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    assert lifted.count() and frame.evaluate("scrollY") == before
    page.mouse.move(x, bottom - 4)
    frame.wait_for_function("start => scrollY > start + 75", arg=before)
    cancel()

    page.set_viewport_size(dict(width=390, height=700))
    frame.locator("#sound").wait_for()
    frame.evaluate("scrollTo(0, 0)")
    frame.evaluate("command={action:'pause'};showPlayer()")
    assert grips.first.is_disabled()
    frame.evaluate("command=null;showPlayer()")
    x, y = center(grips.first)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, y+10)
    page.mouse.wheel(0, 220)
    frame.wait_for_function("scrollY >= 200 && document.querySelector('.lifted').getBoundingClientRect().top > 100")
    # A timeline change between drop and acknowledgement invalidates the preview.
    with page.expect_response("**/remote/1/queue"):
        page.mouse.up()
    assert edits[0]["target"] == 3
    frame.wait_for_function("!editingQueue")
    assert rows.first.get_attribute("data-id") == state["queue"][0]["id"]
    assert not page.evaluate("calls.length") and not errors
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
        drag_edges(browser)
        missed_handoff(browser)
        browser.close()
