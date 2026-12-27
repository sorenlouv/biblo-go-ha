"""Exercise the actual mobile shelf with simulated /status, /play and HA."""
from playwright.sync_api import sync_playwright
from volume_ui import BOOK, SOURCE, MA, speakers, start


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
        browser.close()
