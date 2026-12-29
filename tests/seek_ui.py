"""Exercise the actual mobile shelf with simulated /status, /play and HA."""
from playwright.sync_api import sync_playwright
from volume_ui import BOOK, SOURCE, MA, speakers, start


def jumps(browser, width, theme):
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=100.25,
                 timelineId="original", position=63, output=MA, playout="ready", listenPosition=42.75)
    calls = []

    def handle(body):
        calls.append(body)
        target = body["position"]
        state.update(position=target, listenPosition=target, finished=target == state["duration"],
                     timelineId=str(len(calls)))
        return state

    page, frame, errors = start(browser, width, speakers(), SOURCE, theme, playback=state, on_play=handle)
    back = frame.get_by_role("button", name="15 sekunder tilbage")
    forward = frame.get_by_role("button", name="15 sekunder frem")
    play = frame.locator("#toggle").bounding_box()
    left, right = back.bounding_box(), forward.bounding_box()
    assert left["x"] + left["width"] <= play["x"] < play["x"] + play["width"] <= right["x"]
    assert all(min(rect["width"], rect["height"]) >= 44 for rect in (left, play, right))
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")

    def jump(button, target, *, keyboard=False):
        timeline = state["timelineId"]
        if keyboard:
            button.press("Enter")
        else:
            button.tap()
        frame.wait_for_function("id => !command && lastState.timelineId !== id", arg=timeline)
        assert calls[-1] == dict(action="seek", sample=False, output=MA, timelineId=timeline, position=target)
        assert frame.locator("#toggle").bounding_box() == play

    jump(back, 27.75)  # Relative to the speaker, not the upstream or rounded slider time.
    jump(forward, 42.75)
    state.update(playout="waiting", startPosition=3, position=60)
    frame.evaluate("update", state)
    jump(back, 45)
    state.update(playing=False, position=8)
    frame.evaluate("update", state)
    jump(back, 0)
    assert back.is_disabled()
    jump(forward, 15, keyboard=True)
    assert frame.locator("#toggle").get_attribute("aria-label") == "Afspil"
    state.update(position=97)
    frame.evaluate("update", state)
    jump(forward, 100.25)
    assert forward.is_disabled()
    state.update(position=0)  # GO! can reset the clock after reaching the end.
    frame.evaluate("update", state)
    jump(back, 85.25)

    # A finger down on one book must not move its replacement.
    page.mouse.move(left["x"] + 20, left["y"] + 20)
    page.mouse.down()
    state.update(timelineId="new")
    frame.evaluate("update", state)
    page.mouse.up()
    assert frame.evaluate("!command") and len(calls) == 7
    for invalid in [dict(restoreError=True), dict(loading=True), dict(timelineId=None), dict(duration=0)]:
        frame.evaluate("update", {**state, **invalid})
        assert back.is_disabled() and forward.is_disabled()
    assert not errors and not page.evaluate("calls.length")
    print(f"15-second jumps passed at {width}px ({theme})")
    page.close()


def smoke(browser, width, theme):
    state = dict(loaded=True, playing=True, source=SOURCE, book=BOOK, duration=27000.4,
                 timelineId="original", position=3700, point={"position":3700})
    calls = []

    def handle(body):
        calls.append(body)
        state.update(position=body.get("position", 0), finished=False,
                     playing=True, timelineId=str(len(calls)))
        state["point"] = {"position":state["position"]}
        return state

    page, frame, errors = start(browser, width, speakers(), SOURCE, theme, playback=state, on_play=handle)
    slider = frame.get_by_role("slider", name="Tid i bogen")
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    rect = slider.bounding_box()
    assert rect["width"] > 110 and rect["height"] >= 40
    frame.locator(".restart").tap()
    frame.get_by_role("button", name="Annuller").tap()
    assert not calls and not page.evaluate("calls.length")
    frame.locator("#restart").tap()
    dialog = frame.locator("#confirm-restart")
    assert "1:01:40" in dialog.inner_text()
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    dialog.get_by_role("button", name="Start forfra").tap()
    frame.wait_for_function("!command && lastState.timelineId === '1'")
    assert calls == [dict(action="restart", id="1", sample=False, output=MA)]
    assert not frame.locator(".saved").is_visible()
    # Pause the pointer during a regular status update. Only release should send.
    x, y = rect["x"], rect["y"] + 20
    page.mouse.move(x+10, y)
    page.mouse.down()
    page.mouse.move(x + rect["width"]*.65, y, steps=6)
    target = int(slider.input_value())
    assert 12000 < target < 22000
    frame.evaluate("update({...lastState,position:30})")
    assert int(slider.input_value()) == target and len(calls) == 1
    page.mouse.up()
    frame.wait_for_function("!command && lastState.timelineId === '2'")
    assert calls[-1]["action"] == "seek" and calls[-1]["position"] == target
    assert calls[-1]["timelineId"] == "1"
    slider.press("ArrowRight")
    frame.wait_for_function("!command && lastState.timelineId === '3'")
    assert calls[-1]["position"] == target+1
    slider.tap(position={"x":rect["width"]/2, "y":20})
    frame.wait_for_function("!command && lastState.timelineId === '4'")
    assert 12500 < calls[-1]["position"] < 14500
    # A switched book invalidates the drag, even if its length is identical.
    page.mouse.move(x+20,y)
    page.mouse.down()
    page.mouse.move(x+50,y)
    state["timelineId"] = "replacement"
    frame.evaluate("update",state)
    page.mouse.up()
    frame.wait_for_function("!scrub && !command")
    assert len(calls) == 4
    for where in ("#toggle", ".listen"):
        state.update(playing=False, position=0, finished=True, point=None)
        frame.evaluate("update", state)
        assert frame.locator("#toggle").get_attribute("aria-label") == "Afspil igen"
        assert frame.locator(".badge use").get_attribute("href") == "#i-replay"
        assert slider.input_value() == "27001"
        frame.locator(where).tap()
        frame.wait_for_function("!command && lastState.playing")
        assert calls[-1]["action"] == "restart"
    assert len(calls) == 6 and not errors
    assert not page.evaluate("calls.length")  # no new cast or volume commands
    print(f"Mobile shelf: replay, seek, stale drag and confirmation passed at {width}px ({theme})")
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for size, theme in [(320, "light"), (412, "dark")]:
            smoke(browser, size, theme)
            jumps(browser, size, theme)
        jumps(browser, 980, "light")
        browser.close()
