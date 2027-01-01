"""Exercise the mobile shelf against simulated GO! and HA. No live speakers."""
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright
from volume_ui import AUDIO, BOOK, MA, MINI, ROOM, SOURCE, idle_speakers, speakers, start

TICKET = "c" * 24
STAGE = "d" * 24
NATIVE = {"native": True, "sleepUntil": None}
PLAY = ["media_player", "media_play", {"entity_id": AUDIO}]
STOP = ["media_player", "media_stop", {"entity_id": MA}]
LOAD = ["media_player", "play_media", dict(entity_id=MA, media_content_type="music", media_content_id=SOURCE)]
HELD = [*LOAD[:2], dict(LOAD[2], extra=dict(biblo_start=STAGE))]


def paused(browser, *, native=True, reuse=False):
    states = speakers()
    for player in states.values():
        player.update(state="paused", last_changed=datetime.now(timezone.utc).isoformat())
    states[AUDIO]["attributes"]["supported_features"] |= 16384
    playback = dict(loaded=True, playing=False, book=BOOK, source=SOURCE, timelineId="a" * 24,
                    position=123, duration=3600, sleepUntil=None)
    requests = []

    def handle(body):
        requests.append(body)
        if body["action"] == "prepare":
            if reuse:
                return {"reuse": True, "ticket": TICKET, "sleepUntil": None}
            assert body["stage"] is True
            return NATIVE if native else {"ticket": TICKET, "stage": STAGE, "sleepUntil": None}
        if body["action"] == "loan":
            playback.update(book=BOOK, timelineId="b" * 24)
        playback["playing"] = body["action"] != "stop"
        return playback

    page, frame, errors = start(browser, 412, states, SOURCE, playback=playback, on_play=handle)
    frame.locator(".current .listen").wait_for()
    assert not page.evaluate("calls.length")
    return page, frame, errors, requests, playback


def resume(browser, button, *, native=True):
    page, frame, errors, requests, playback = paused(browser, native=native)
    footer = frame.locator("footer").bounding_box()
    frame.locator(button).tap()
    page.wait_for_function("calls.length > 0")
    assert frame.locator("footer").bounding_box() == footer
    assert frame.locator("#level").is_disabled()
    assert frame.locator("#volume output").inner_text() == "4 %"
    assert frame.locator("#clock time").first.inner_text() == "2:03"
    assert [r["action"] for r in requests] == ["prepare"]
    assert requests[0]["output"] == MA
    if native:
        assert page.evaluate("calls") == [PLAY]
        # The speaker relay advances the book independently of the phone.
        playback["playing"] = True
    else:
        # The load ends the old stream by itself. The monitor holds the new one for a moment.
        assert page.evaluate("calls") == [HELD]
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'playing')")
    frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
    assert frame.locator("#level").is_enabled()
    assert frame.locator("footer").bounding_box() == footer
    if native:
        assert len(requests) == 1  # GO! must not get a second Play.
    else:
        assert [r["action"] for r in requests] == ["prepare", "resume"]
        assert requests[1]["ticket"] == TICKET
    assert not errors and not frame.locator("#notice").is_visible()
    assert page.evaluate("calls.length") == 1
    page.close()


def slow_resume(browser, *, plays):
    """Firefox is busy just as the speaker goes on. The phone waits for it, but not for ever."""
    page, frame, errors, requests, playback = paused(browser)
    asked = []
    page.route("**/remote/1/status", asked.append)
    frame.locator("#toggle").tap()
    page.wait_for_function("calls.length > 0")
    asked.clear()
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'playing')")
    for _ in range(250):
        if asked:
            break
        page.wait_for_timeout(20)
    page.wait_for_timeout(3200)
    assert not frame.locator("#notice").is_visible()
    page.unroute("**/remote/1/status")
    asked[-1].fulfill(json=dict(playback))  # It has not pressed Play yet.
    if plays:
        page.wait_for_timeout(300)
        playback["playing"] = True
        frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
        assert not frame.locator("#notice").is_visible()
    else:
        frame.get_by_text("Kunne ikke bekræfte afspilningen.").wait_for(timeout=6000)
        frame.locator("#toggle[aria-label=Afspil]:enabled").wait_for()
    assert [r["action"] for r in requests] == ["prepare"] and page.evaluate("calls") == [PLAY]
    assert not errors
    page.close()


def warm_start(browser, switch):
    page, frame, errors, requests, playback = paused(browser, reuse=True)
    if switch:
        playback["book"] = dict(BOOK, id="2", title="Anden bog")
        frame.evaluate("update", playback)
    frame.locator(".listen" if switch else "#toggle").tap()
    page.wait_for_function("calls.length === 1")
    assert page.evaluate("calls") == [PLAY]
    assert len(requests) == 1
    assert requests[0]["pausedId"] == "a" * 24
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'playing')")
    frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
    assert [r["action"] for r in requests] == ["prepare", "loan" if switch else "resume"]
    assert requests[1]["ticket"] == TICKET and requests[1]["output"] == MA
    if switch:
        assert requests[1]["id"] == BOOK["id"]
    assert page.evaluate("calls") == [PLAY]
    assert not errors and not frame.locator("#notice").is_visible()
    page.close()


def waiting_for_audio(browser, width, theme):
    states = speakers()
    playback = dict(loaded=True, playing=True, book=BOOK, source=SOURCE, timelineId="a" * 24,
                    position=301, duration=3600, sleepUntil=None, output=MA,
                    playout="waiting", startPosition=300, point={"position": 301})
    requests = []

    def handle(body):
        requests.append(body)
        playback.update(playing=False)
        return playback

    page, frame, errors = start(browser, width, states, SOURCE, theme, playback=playback, on_play=handle)
    label = frame.locator("#playback")
    slider = frame.locator("#position")
    clock = frame.locator("#clock time").first
    pause = frame.get_by_role("button", name="Pause", exact=True)
    assert label.inner_text() == "Venter på lyd…"
    assert pause.is_enabled() and frame.locator("#stop").is_enabled()
    assert frame.locator(".current .saved").is_hidden()
    assert frame.locator("#level").is_enabled()
    assert frame.locator("body.waiting").count()
    assert label.evaluate("e => e.scrollWidth <= e.clientWidth")
    footer = frame.locator("footer").bounding_box()
    for tick in range(2, 25):
        playback.update(position=300+tick, point={"position":300+tick})
        frame.evaluate("update", playback)
        assert clock.inner_text() == "–:––" and slider.input_value() == "300"
        assert not frame.locator(".saved").is_visible()
    playback.update(playout="ready", listenPosition=301)
    frame.evaluate("update", playback)
    assert label.inner_text() == "Afspiller"
    assert clock.inner_text() == "5:01" and slider.input_value() == "301"
    assert not frame.locator("body.waiting").count()
    assert frame.locator("footer").bounding_box() == footer
    for state, level, mode in (("buffering", .08, "Venter på lyd…"),
                               ("playing", 0, "Lyd slået fra"), ("off", .08, "Lyd ikke bekræftet")):
        page.evaluate("""([id,state,level]) => {
            hass.states[id].state=state;
            hass.states[id].attributes.volume_level=level;
        }""", [AUDIO, state, level])
        frame.evaluate("update", playback)
        assert label.inner_text() == mode and clock.inner_text() == "–:––"
        assert label.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.evaluate("id => hass.states[id].state='playing'", AUDIO)
    playback.update(playout="unknown", listenPosition=None)
    frame.evaluate("update", playback)
    assert label.inner_text() == "Lyd ikke bekræftet"
    playback.update(playout="waiting")
    frame.evaluate("update", playback)
    assert not page.evaluate("calls.length")
    pause.tap()
    page.wait_for_function("calls.length === 1")
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'paused')")
    frame.wait_for_function("!command")
    assert label.inner_text() == "På pause" and frame.locator(".current .saved").is_visible()
    assert page.evaluate("calls") == [["media_player", "media_pause", {"entity_id": AUDIO}]]
    assert [r["action"] for r in requests] == ["pause"]
    assert not errors
    page.close()


def interrupted(browser, *, stop):
    page, frame, errors, requests, _ = paused(browser)
    # Hold the reply until the user presses Stop or a different Cast stream
    # takes over with exactly the same title, app and playback state.
    frame.evaluate("""() => {
        const request = api;
        api = async (...args) => {
            const result = await request(...args);
            if (args[1]?.action === 'prepare')
                await new Promise(resolve => window.release = resolve);
            return result;
        };
        window.firstPlay = run('resume');
    }""")
    frame.wait_for_function("!!window.release")
    if stop:
        frame.locator("#stop").tap()
        frame.wait_for_function("!command")
    else:
        page.evaluate("id => hass.states[id].attributes.media_content_id = 'replacement'", AUDIO)
    frame.evaluate("() => { release(); return firstPlay; }")
    assert page.evaluate("calls") == ([STOP] if stop else [])
    assert [r["action"] for r in requests] == (["prepare", "stop"] if stop else ["prepare"])
    assert not errors
    page.close()


def connecting(browser, then):
    # Stop lands after play_media, while the receiver is still launching.
    playback = dict(loaded=False, source=SOURCE)
    requests = []

    def handle(body):
        requests.append(body["action"])
        if body["action"] == "prepare":
            return {"ticket": TICKET, "sleepUntil": None}
        if body["action"] == "loan":
            playback.update(loaded=True, playing=True, book=BOOK, timelineId="a" * 24,
                            position=0, duration=3600, sleepUntil=None)
        return playback

    page, frame, errors = start(browser, 412, idle_speakers(), SOURCE, playback=playback, on_play=handle)
    frame.locator(".listen").tap()
    frame.locator("#outputs button", has_text="Speaker A").tap()
    page.wait_for_function("calls.length === 1")
    frame.locator("#stop").tap()
    frame.wait_for_function("!command")
    assert page.evaluate("calls") == [LOAD] and requests == ["prepare", "stop"]
    appear = "v => Object.assign(hass.states, v)"
    if then == "late":
        page.evaluate(appear, speakers())
        page.wait_for_function("calls.length === 2")
        page.evaluate(appear, idle_speakers())
        page.wait_for_timeout(400)
        assert page.evaluate("calls") == [LOAD, STOP]
    elif then == "other":
        page.evaluate(appear, {MA: dict(state="playing", attributes=dict(source="Spotify")),
                               AUDIO: dict(state="playing", attributes=dict(app_name="Spotify"))})
        page.wait_for_timeout(500)
        assert page.evaluate("calls") == [LOAD]
    else:
        # A new Play owns whichever stream arrives. The earlier Stop is spent.
        frame.locator(".listen").tap()
        page.wait_for_function("calls.length === 2")
        page.evaluate(appear, speakers())
        frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
        page.wait_for_timeout(400)
        assert page.evaluate("calls") == [LOAD, LOAD]
    assert requests == ["prepare", "stop"] + (["prepare", "loan"] if then == "again" else [])
    assert not errors and not frame.locator("#notice").is_visible()
    page.close()


def staged(browser):
    # On the fast output the monitor holds the new stream until the book is ready.
    # Only MA's play_media carries the key for that.
    playback = dict(loaded=False, source=SOURCE)
    requests = []

    def handle(body):
        requests.append(body)
        if body["action"] == "prepare":
            return {"stage": STAGE, "ticket": TICKET, "sleepUntil": None}
        playback.update(loaded=True, playing=True, book=BOOK, output=MA, timelineId="a" * 24,
                        duration=3600, playout="waiting", position=0)
        return playback

    states = speakers()
    states[MA]["state"], states[AUDIO]["state"] = "idle", "off"
    page, frame, errors = start(browser, 412, states, SOURCE, playback=playback, on_play=handle)
    frame.locator(".listen").tap()
    frame.locator("#outputs button", has_text="Speaker A").tap()
    page.wait_for_function("calls.length === 1")
    assert requests[0]["stage"] is True
    assert page.evaluate("calls") == [HELD]
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'paused')")
    page.wait_for_timeout(150)
    assert len(requests) == 1 and frame.locator("#stop").is_enabled()
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'playing')")
    frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
    assert [r["action"] for r in requests] == ["prepare", "loan"]
    assert requests[1]["ticket"] == TICKET and "stage" not in requests[1]
    assert page.evaluate("calls.length") == 1 and not errors
    page.close()


def change_room(browser):
    mini, native = ROOM, MINI
    states = speakers()
    states[mini] = dict(state="idle", attributes={})
    states[native] = dict(state="off", attributes={})
    playback = dict(loaded=True, playing=True, book=BOOK, source=SOURCE, timelineId="a"*24,
                    position=123, duration=3600, sleepUntil=None)
    requests = []

    def handle(body):
        requests.append((body["action"], body["output"]))
        if body["action"] == "prepare":
            return {"ticket": TICKET, "sleepUntil": None}
        playback.update(playing=body["action"] == "resume", handoff="move" if body["action"] == "release" else None)
        return playback

    page, frame, errors = start(browser, 412, states, SOURCE, playback=playback, on_play=handle)
    for old, new, pick in ((MA, mini, "Speaker B"), (mini, MA, "Speaker A")):
        page.evaluate("calls.length=0")
        requests.clear()
        frame.locator("#output").tap()
        frame.locator("#outputs button", has_text=pick).tap()
        page.wait_for_function("calls.length === 1")
        assert page.evaluate("calls[0]") == ["media_player", "media_stop", {"entity_id": old}]
        # The old speaker still reports the stream. Never start or group a second one.
        page.wait_for_timeout(300)
        assert requests == [("release", old)] and page.evaluate("calls.length") == 1
        page.evaluate("Object.values(hass.states).forEach(s => s.state='idle')")
        page.wait_for_function("calls.length === 2")
        assert page.evaluate("calls[1]") == ["media_player", "play_media", dict(
            entity_id=new, media_content_type="music", media_content_id=SOURCE)]
        assert requests == [("release", old), ("prepare", new)]
        page.evaluate("v => Object.assign(hass.states, v)",
                      {new:speakers()[MA], (native if new == mini else AUDIO):speakers(new)[AUDIO]})
        frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
        assert requests[-1] == ("resume", new)
        assert not errors and page.evaluate("calls.length") == 2
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        resume(browser, "#toggle")
        resume(browser, ".current .listen")
        resume(browser, "#toggle", native=False)
        slow_resume(browser, plays=True)
        slow_resume(browser, plays=False)
        warm_start(browser, switch=False)
        warm_start(browser, switch=True)
        waiting_for_audio(browser, 320, "light")
        waiting_for_audio(browser, 412, "dark")
        interrupted(browser, stop=True)
        interrupted(browser, stop=False)
        for then in ("late", "other", "again"):
            connecting(browser, then)
        staged(browser)
        change_room(browser)
        browser.close()
        print("Mobile shelf passed native Play, cover tap, book switch, reconnect, Stop, late streams and stream replacement.")
