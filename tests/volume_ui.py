"""A mobile Companion-shaped parent and the actual shelf. All requests stay in Playwright."""
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

APP = Path(__file__).resolve().parents[1] / "biblo_player"
sys.path.insert(0, str(APP))
from main import ASSETS, rendered

OPTIONS = json.loads(Path(__file__).with_name("options.json").read_text())
PROFILE = dict(speakers=dict(origin=OPTIONS["ma_origin"], outputs=OPTIONS["speakers"]),
               profile=1, profiles=[dict(id=1, name="Alma")])
ORIGIN = "https://local.invalid"
PANEL = "/app/42a19fa3_biblo_player"
AUDIO = "media_player.cast_a"
MA = "media_player.music_a"
MINI = "media_player.cast_b"
ROOM = "media_player.music_b"
SOURCE = "vban_receiver--Example://audio_source/main"
BOOK = dict(id="1", title="En godnathistorie", author="Forfatter", sample=False, url="#")
PARENT = """<!doctype html><meta name="viewport" content="width=device-width">
<body style="margin:0;overflow:hidden"><home-assistant></home-assistant>
<script>
window.calls = [];
window.signals = [];
window.hass = document.querySelector("home-assistant").hass = {
  user:{id:"owner"}, connected:true, states:{},
  connection:{connected:true,subscribeEvents:async fn => {
    window.requestVolume = fn;
    return () => {window.requestVolume = null;};
  }},
  callWS:async message => message.entity_id ? registry[message.entity_id] : signals.push(message),
  callService:async (...args) => {calls.push(args);}
};
</script><iframe name="shelf" style="border:0;width:100vw;height:100vh" src="/remote/1/"></iframe>
</body>"""


def serve_page(route, **known):
    """The page exactly as the app builds it, with what the app knows already."""
    route.fulfill(content_type="text/html; charset=utf-8", body=rendered(known))


def serve_asset(route):
    """One of the page's own files, in the version that the page asked for. False for any other address."""
    url = urlsplit(route.request.url)
    name = url.path.removeprefix("/remote/")
    if name not in ASSETS or url.query != "v=" + ASSETS[name]:
        return False
    route.fulfill(path=APP / name)
    return True


def start(browser, width, states, source, theme="light", *, playback=None, on_play=None, warm=True):
    """warm: the app was already running, and the page brings the shelf along."""
    if playback is not None:
        playback.update(PROFILE)
    page = browser.new_page(viewport={"width": width, "height": 700}, is_mobile=True, has_touch=True,
                            user_agent="Android Home Assistant/2026.12", color_scheme=theme)
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))

    def local(route):
        path = urlsplit(route.request.url).path
        if not route.request.url.startswith(ORIGIN + "/"):
            return route.abort()
        if path == PANEL:
            return route.fulfill(body=PARENT, content_type="text/html")
        if path == "/remote/rooms":
            return route.fulfill(json={"rooms":[dict(PROFILE, source=source, output=None, loading=False)]})
        shelf = dict(PROFILE, books=[BOOK], points={}, source=source)
        status = playback or dict(PROFILE, loaded=True, playing=True, source=source,
                                  position=100, duration=3600, book=BOOK)
        if path == "/remote/1/":
            accounts = [dict(id=1, name="Alma", signedIn=True, account="Liv Test")]
            return serve_page(route, accounts=accounts, **(dict(shelf=shelf, status=status) if warm else {}))
        if path == "/remote/1/books":
            return route.fulfill(json=shelf)
        if path == "/remote/1/speaker":
            keys = ("player", "cast", "ma_id", "cast_uuid")
            return route.fulfill(json={"matched": any(route.request.post_data_json == {k: s[k] for k in keys}
                                                      for s in OPTIONS["speakers"])})
        if path == "/remote/1/play" and on_play:
            return route.fulfill(json=on_play(route.request.post_data_json))
        if path == "/remote/1/status":
            return route.fulfill(json=status)
        return serve_asset(route) or route.abort()

    page.route("**/*", local)
    page.goto(ORIGIN + PANEL)
    registry = {}
    for s in OPTIONS["speakers"]:
        for field, platform, uid in (("player", "music_assistant", "ma_id"), ("cast", "cast", "cast_uuid")):
            registry[s[field]] = dict(entity_id=s[field], platform=platform, unique_id=s[uid])
    page.evaluate("rows => window.registry = rows", registry)
    page.evaluate("states => hass.states = states", states)
    frame = page.frame(name="shelf")
    frame.wait_for_function("!!lastState")
    frame.evaluate("showPlayer()")
    if frame.locator("footer").is_visible():
        page.wait_for_function("signals[0]?.event_data.active")
    return page, frame, errors


def speakers(player=MA):
    pair = next(s for s in OPTIONS["speakers"] if s["player"] == player)
    url = f"{OPTIONS['ma_origin']}/source/{'a'*32}/{pair['ma_id']}/{pair['cast_uuid']}.wav"
    return {
        AUDIO: dict(state="playing", attributes=dict(app_name="Music Assistant", app_id="C35B0678",
                    media_title="Biblo GO!", media_content_id=url, supported_features=4,
                    volume_level=0.04283, is_volume_muted=False)),
        MA: dict(state="playing", attributes=dict(source="Biblo GO!", media_content_id=SOURCE)),
    }


def idle_speakers():
    # HA hides Cast volume when off. MA can still list the last source while idle.
    return {
        AUDIO: dict(state="off", attributes=dict(supported_features=152461)),
        MA: dict(state="idle", attributes=dict(source="Biblo GO!", media_content_id=SOURCE,
                 group_members=[], volume_level=.22, is_volume_muted=False)),
        MINI: dict(state="idle", attributes=dict(supported_features=152511,
                   volume_level=.349999994, is_volume_muted=False)),
        ROOM: dict(state="idle", attributes=dict(source="Music Assistant Queue", group_members=[])),
    }


def before_play(browser, width, theme, warm):
    playback = dict(loaded=False, source=SOURCE)
    requests = []
    page, frame, errors = start(browser, width, idle_speakers(), SOURCE, theme, playback=playback,
                                on_play=lambda body: requests.append(body), warm=warm)
    slider = frame.locator("#level")
    level = frame.locator("#volume output")
    assert frame.locator("footer").is_hidden()

    def pick(name):
        frame.locator("#output").tap()
        frame.locator("#outputs button", has_text=name).tap()
        if frame.locator("#sound").is_visible():
            frame.locator("#sound").tap()
        assert slider.is_visible() and slider.is_enabled()
        assert name in frame.locator("#volume").get_attribute("aria-label")

    pick("Speaker A")
    assert level.inner_text() == "22 %"
    assert frame.locator("#clock, #now, .controls").evaluate_all("els => els.every(e => !e.offsetHeight)")
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert frame.locator("#sound").is_hidden()
    assert not page.evaluate("calls.length || signals.length || window.requestVolume")
    frame.get_by_role("button", name="Skru ned").tap()
    page.wait_for_function("calls.length === 1")
    assert level.inner_text() == "21 %"
    page.evaluate("id => hass.states[id].attributes.volume_level = .21", MA)
    pick("Speaker B")
    assert level.inner_text() == "35 %"
    frame.get_by_role("button", name="Skru op").tap()
    page.wait_for_function("calls.length === 2")
    assert level.inner_text() == "36 %"
    slider.tap(position={"x": slider.bounding_box()["width"] / 2, "y": 20})
    page.wait_for_function("calls.length === 3")
    assert level.inner_text() == "50 %"
    assert page.evaluate("calls") == [
        ["media_player", "volume_set", dict(entity_id=entity, volume_level=value)]
        for entity, value in [(AUDIO, .21), (MINI, .36), (MINI, .50)]]
    assert not page.evaluate("signals.length || window.requestVolume")
    assert not requests

    # A stopped book restores the transport controls and folds the slider away.
    playback.update(loaded=True, playing=False, book=BOOK, position=5, duration=60, timelineId="loan")
    frame.evaluate("update", playback)
    assert frame.locator("#toggle").is_visible()
    assert slider.is_hidden() and frame.locator("#sound").inner_text() == "50 %"
    pick("Speaker A")
    assert level.inner_text() == "21 %"
    page.evaluate("id => hass.states[id].attributes.volume_level = .17", MA)
    frame.locator("#volume").get_by_text("17 %", exact=True).wait_for()
    slider.press("ArrowRight")
    page.wait_for_function("calls.length === 4")
    assert page.evaluate("calls[3]") == ["media_player", "volume_set", dict(entity_id=AUDIO, volume_level=.18)]
    assert not requests and not errors
    page.close()
    print(f"Pre-play volume, switching and stopped book passed at {width}px ({theme})")


def missing_speaker_access(browser):
    requests = []
    page, frame, errors = start(browser, 412, idle_speakers(), SOURCE,
                                playback=dict(loaded=False, source=SOURCE), on_play=requests.append)
    page.evaluate("hass.callWS = undefined")
    frame.locator(".listen").tap()
    frame.locator("#notice").wait_for()
    assert "Ingen adgang til højttalere" in frame.locator("#notice").inner_text()
    assert frame.locator("#picker").is_hidden()
    assert not (errors or requests or page.evaluate("calls.length"))
    page.close()


def quick_start(browser, outcome):
    playback = dict(loaded=False, source=SOURCE)
    requests = []

    def handle(body):
        requests.append(body["action"])
        if body["action"] == "prepare":
            return {"ticket": "c" * 24}
        playback.update(book=BOOK, loaded=True, playing=True, timelineId="loan", duration=600)
        return playback

    page, frame, errors = start(browser, 412, idle_speakers(), SOURCE, playback=playback, on_play=handle)
    frame.locator("#output").tap()
    frame.locator("#outputs button", has_text="Speaker A").tap()
    # Hold the first volume call through a drag and an immediate cover tap.
    page.evaluate("""() => {
        hass.callService = async (...args) => {
            calls.push(args);
            if (calls.length === 1) await new Promise((ok, fail) => {
                window.ack = ok;
                window.rejectVolume = fail;
            });
        };
    }""")
    frame.evaluate("volume.set(20)")
    page.wait_for_function("!!window.ack")
    frame.evaluate("""() => {
        const bar = document.querySelector('#level');
        for (const n of [15, 10]) {
            bar.value = n;
            bar.dispatchEvent(new Event('input'));
        }
        document.querySelector('.listen').click();
    }""")
    assert not requests
    if outcome == "ok":
        page.evaluate("ack()")
        page.wait_for_function("calls.some(c => c[1] === 'play_media')")
        assert page.evaluate("calls") == [
            ["media_player", "volume_set", dict(entity_id=AUDIO, volume_level=.20)],
            ["media_player", "volume_set", dict(entity_id=AUDIO, volume_level=.10)],
            ["media_player", "play_media", dict(entity_id=MA, media_content_type="music", media_content_id=SOURCE)],
        ]
        active = speakers()
        active[AUDIO]["attributes"]["volume_level"] = .10
        page.evaluate("v => Object.assign(hass.states, v)", active)
        frame.locator("#toggle[aria-label=Pause]:enabled").wait_for()
        assert requests == ["prepare", "loan"]
        assert frame.locator("#level").is_enabled()
        assert frame.locator("#volume output").inner_text() == "10 %"
        page.wait_for_function("signals[0]?.event_data.active")
    else:
        if outcome == "rejected":
            page.evaluate("rejectVolume()")
        elif outcome == "switch":
            frame.locator("#output").tap()
            frame.locator("#outputs button", has_text="Speaker B").tap()
            page.evaluate("ack()")
        frame.locator("#notice").wait_for()
        if outcome == "timeout":
            page.evaluate("ack()")
        assert not requests and not page.evaluate("signals.length")
        assert page.evaluate("calls") == [["media_player", "volume_set", dict(entity_id=AUDIO, volume_level=.20)]]
    assert not errors, errors
    page.close()
    print(f"Immediate cover tap during slider drag passed ({outcome})")


def opening(browser, width, theme):
    states = speakers()
    for player in states.values():
        player["state"] = "idle"
    states[AUDIO]["attributes"]["volume_level"] = .53
    playback = dict(loaded=False, source=SOURCE)

    def handle(body):
        if body["action"] == "prepare":
            return {"ticket": "c" * 24}
        playback.update(book=BOOK, loaded=True, playing=False, timelineId="loan",
                        position=2736, duration=5753)
        return playback

    page, frame, errors = start(browser, width, states, SOURCE, theme, playback=playback, on_play=handle)
    assert frame.locator("footer").is_hidden()
    frame.locator(".listen").tap()
    frame.get_by_role("button", name="Speaker A").tap()
    page.wait_for_function("calls.length === 1")
    assert frame.locator("#now span").inner_text() == "Åbner…"
    if width <= 600:
        assert frame.locator("#level").is_hidden()
        frame.locator("#sound").tap()

    def layout():
        return [frame.locator(s).bounding_box() for s in
                ("footer", "#back", "#toggle", "#forward", "#position", "#level")]

    initial = layout()
    assert all(initial), initial
    assert frame.locator("#position").is_disabled()
    assert frame.locator(".jump:disabled").count() == 2
    assert frame.locator("#volume output").inner_text() == "53 %"
    assert frame.locator("#volume :disabled").count() == 3
    assert not page.evaluate("signals.length")
    frame.locator("#level").tap(force=True)
    frame.locator("#position").tap(force=True)
    if width <= 600:
        assert frame.locator("#level").is_hidden()
        frame.locator("#sound").tap()

    # MA can report playing before Cast has joined. Keep the controls in place.
    page.evaluate("id => hass.states[id].state = 'playing'", MA)
    page.evaluate("id => hass.states[id].state = 'buffering'", AUDIO)
    assert frame.locator("#position").is_disabled() and layout() == initial
    page.evaluate("id => hass.states[id].state = 'playing'", AUDIO)
    frame.locator("#position:enabled").wait_for()
    assert frame.locator("#now span").inner_text() == "På pause"
    assert frame.locator(".jump:enabled").count() == 2
    assert layout() == initial
    page.evaluate("Object.values(hass.states).forEach(s => s.state = 'paused')")
    frame.locator("#level:enabled").wait_for()
    assert frame.locator("#volume output").inner_text() == "53 %"
    assert layout() == initial
    page.evaluate("id => hass.states[id].state = 'buffering'", AUDIO)
    frame.locator("#level:disabled").wait_for()
    assert frame.locator("#volume output").inner_text() == "—"
    assert layout() == initial
    assert page.evaluate("calls.map(c => c[1])") == ["play_media"]
    assert not errors, errors
    page.close()
    print(f"Player stayed in place through opening and speaker confirmation at {width}px ({theme})")


def smoke(browser, width, theme):
    page, frame, errors = start(browser, width, speakers(), SOURCE, theme)
    assert page.evaluate("calls.length === 0")
    assert frame.evaluate("""() => {
        const prior = lastState;
        update({...prior, playing:false, position:prior.duration, finished:true});
        const done = document.querySelector("#now span").innerText;
        update({...prior, playing:false, finished:false});
        const paused = document.querySelector("#now span").innerText;
        update(prior);
        return done === "Færdig" && paused === "På pause";
    }""")
    assert page.evaluate("calls.length === 0")
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert frame.locator("#volume output").text_content() == "4 %"
    sound = frame.get_by_role("button", name="Lydstyrke · Speaker A, 4 %")
    assert frame.locator("#level").is_hidden()
    footer = frame.locator("footer").bounding_box()
    sound.tap()
    assert frame.locator("footer").bounding_box() == footer
    assert frame.locator("#level").bounding_box()["width"] > 130
    assert frame.locator("#quieter").bounding_box()["height"] >= 44
    box = frame.locator("#volume").bounding_box()
    assert box["y"] + box["height"] <= footer["y"]
    frame.get_by_role("button", name="Skru ned").tap()
    page.wait_for_function("calls.length === 1")
    frame.get_by_role("button", name="Skru op").tap()
    page.wait_for_function("calls.length === 2")
    frame.locator("#level").press("ArrowRight")
    page.wait_for_function("calls.length === 3")
    assert frame.locator("#volume output").inner_text() == "5 %"
    frame.locator("#level").press("Escape")
    assert frame.locator("#level").is_hidden()
    assert frame.locator("#sound small").inner_text() == "5 %"
    assert page.evaluate("calls") == [
        ["media_player", "volume_set", dict(entity_id=AUDIO, volume_level=n/100)] for n in (3, 4, 5)]
    page.evaluate("""() => requestVolume({
        time_fired:new Date().toISOString(), context:{user_id:hass.user.id},
        data:{view:signals[0].event_data.view, change:'down'}})""")
    page.wait_for_function("calls.length === 4")
    assert page.evaluate("calls[3][2].volume_level") == 0.04
    assert sound.is_visible()
    sound.tap()
    page.set_viewport_size({"width": 900, "height": 700})
    frame.locator("#sound").wait_for(state="hidden")
    assert frame.locator("#level").is_visible()
    assert frame.locator("#volume").bounding_box()["y"] > frame.locator("#clock").bounding_box()["y"]
    page.set_viewport_size({"width": width, "height": 700})
    sound.wait_for()
    assert frame.locator("#level").is_hidden()
    page.evaluate("history.pushState({}, '', '/lovelace')")
    page.wait_for_function("!signals.at(-1).event_data.active && !requestVolume")
    assert frame.locator("#volume :disabled").count() == 3
    assert frame.locator("#volume output").inner_text() == "—"
    assert not errors, errors
    page.close()
    print(f"Companion simulation passed at {width}px ({theme})")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for size, theme in [(320, "light"), (412, "dark")]:
            before_play(browser, size, theme, warm=size == 412)
            opening(browser, size, theme)
            smoke(browser, size, theme)
        opening(browser, 980, "dark")
        missing_speaker_access(browser)
        for outcome in ("ok", "rejected", "switch", "timeout"):
            quick_start(browser, outcome)
        browser.close()
