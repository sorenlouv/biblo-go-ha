"""Two concurrent, synthetic HA pairs. No real loans or device commands."""
import json
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect
from volume_ui import APP, AUDIO, BOOK, MA, MINI, OPTIONS, ORIGIN, PANEL, PARENT, ROOM, SOURCE, speakers

SECOND = "vban_receiver--Second://audio_source/main"


class ProfilesUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.errors, self.actions, self.rooms = [], [], []
        a, b = speakers(), speakers(ROOM)
        b[MA]["attributes"].update(source="Biblo GO! 2", media_content_id=SECOND)
        b[AUDIO]["attributes"].update(media_title="Vitello - Biblo GO!", media_album_name="Biblo GO! 2")
        states = {**a, ROOM:b[MA], MINI:b[AUDIO], "timer.example":dict(state="idle")}
        registry = {}
        for i, pair in enumerate(OPTIONS["speakers"]):
            states[pair["cast"]]["attributes"]["supported_features"] = 16389
            for key, platform, uid in (("player","music_assistant","ma_id"), ("cast","cast","cast_uuid")):
                entity = pair[key]
                registry[entity] = dict(entity_id=entity, platform=platform, unique_id=pair[uid])
            book = dict(BOOK, id=str(i+1), title=["Villads i Valby","Vitello"][i])
            display = dict(origin=OPTIONS["ma_origin"], outputs=[dict(pair, label=["Nest Audio","Nest Mini"][i])],
                           listener=["Alma","Max"][i], second=bool(i))
            self.rooms.append(dict(source=[SOURCE,SECOND][i], speakers=display, output=pair["player"],
                                   held=False, loading=False, playout="ready", book=book, timelineId="track"+str(i),
                                   sleepUntil=time.time()+900 if i else None))
        self.loans = [r["book"] for r in self.rooms]
        self.parent = PARENT.replace("</script>", f"""hass.user.is_admin = true;
            window.registry = {json.dumps(registry)};
            hass.states = {json.dumps(states)};
            hass.callService = async (...args) => {{
              calls.push(args);
              if (args[1] === 'play_media' && args[2].entity_id === '{ROOM}') {{
                hass.states['{ROOM}'].state = hass.states['{MINI}'].state = "playing";
              }} else if (args[1].startsWith('media_')) {{
                const cast = args[2].entity_id;
                const player = cast === '{MINI}' ? '{ROOM}' : '{MA}';
                hass.states[cast].state = hass.states[player].state =
                  args[1] === "media_pause" ? "paused" : "playing";
              }}
            }};
            </script>""")
        self.page = self.browser.new_page(viewport={"width":390,"height":740}, is_mobile=True, has_touch=True)
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(4000)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/*", self.serve)
        self.page.goto(ORIGIN + PANEL)
        self.ui = self.page.frame_locator("iframe")
        expect(self.ui.locator("#mine")).to_have_text("Almas lån")
        expect(self.ui.locator("#now strong")).to_have_text("Villads i Valby")

    def serve(self, route):
        url = urlsplit(route.request.url)
        if url.netloc != "local.invalid" or url.path == "/favicon.ico":
            return route.abort()
        if url.path == PANEL:
            return route.fulfill(content_type="text/html", body=self.parent)
        path = url.path.removeprefix("/remote/")
        second = path.startswith("second/")
        path = path.removeprefix("second/")
        room = self.rooms[second]
        if path in ("", "shelf.css", "speakers.js", "rooms.js", "volume.js", "queue.js", "shelf.js"):
            return route.fulfill(path=APP / (path or "index.html"))
        if path == "rooms" and not second:
            return route.fulfill(json={"rooms":self.rooms})
        if path == "books":
            return route.fulfill(json=dict(room, books=[self.loans[second]], points={}))
        if path == "status":
            return route.fulfill(json=dict(room, loaded=bool(room["book"]), playing=bool(room["book"]) and not room["held"],
                                           position=95, duration=3600, listenPosition=90, queue=[]))
        if path == "speaker":
            pair = OPTIONS["speakers"][second]
            return route.fulfill(json={"matched":route.request.post_data_json ==
                {k:pair[k] for k in ("player", "cast", "ma_id", "cast_uuid")}})
        self.actions.append((url.path, route.request.post_data_json))
        if path == "play":
            if route.request.post_data_json["action"] == "prepare":
                return route.fulfill(json={"ticket":"prepared"})
            room.update(book=self.loans[second], output=ROOM, timelineId="new")
            return route.fulfill(json=dict(room, loaded=True, playing=True, queue=[]))
        if path == "login":
            return route.fulfill(json={"state":"signed-out"})
        return route.abort()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def picker(self):
        self.ui.locator("#output").tap()
        expect(self.ui.locator("#outputs .select-room")).to_have_count(2)

    def test_select_does_not_move_or_stop_a_book(self):
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        self.picker()
        expect(self.ui.locator("#outputs")).to_contain_text("Vitello")
        self.ui.locator("#outputs .select-room", has_text="Nest Mini").tap()
        expect(self.ui.locator("#mine")).to_have_text("Max’ lån")
        expect(self.ui.locator("#now strong")).to_have_text("Vitello")
        expect(self.ui.locator("#cards")).not_to_contain_text("Villads")
        expect(self.ui.locator("#timer small")).to_have_text("15 min")
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)
        self.ui.get_by_role("button", name="Skru op").tap()
        self.page.wait_for_function("calls.length === 1")
        self.assertEqual(self.page.evaluate("calls[0][2].entity_id"), MINI)
        self.picker()
        self.ui.locator("#outputs .select-room", has_text="Nest Audio").tap()
        expect(self.ui.locator("#mine")).to_have_text("Almas lån")
        expect(self.ui.locator("#timer small")).to_have_text("")
        self.assertEqual(self.page.evaluate("calls.length"), 1)

    def test_start_a_second_story_without_replacing_the_first(self):
        self.rooms[1].update(book=None, output=None, timelineId=None, sleepUntil=None)
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'idle')", [ROOM, MINI])
        self.picker()
        choice = self.ui.locator("#outputs .select-room", has_text="Nest Mini")
        expect(choice).to_contain_text("Max · Ledig")
        choice.tap()
        expect(self.ui.locator("#mine")).to_have_text("Max’ lån")
        self.ui.locator(".listen", has_text="Vitello").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "play_media",
            dict(entity_id=ROOM, media_content_type="music", media_content_id=SECOND)]])
        self.assertEqual([(path, data["action"], data["output"]) for path, data in self.actions], [
            ("/remote/second/play", "prepare", ROOM), ("/remote/second/play", "loan", ROOM)])
        self.picker()
        expect(self.ui.locator("#outputs .room-action")).to_have_count(2)
        expect(self.ui.locator("#outputs")).to_contain_text("Villads i Valby")

    def test_pause_resume_the_other_room(self):
        self.picker()
        self.ui.get_by_role("button", name="Pause · Nest Mini").tap()
        expect(self.ui.locator("#picker")).not_to_be_visible()
        self.rooms[1]["held"] = True
        self.picker()
        self.ui.get_by_role("button", name="Afspil · Nest Mini").tap()
        expect(self.ui.locator("#picker")).not_to_be_visible()
        self.assertEqual(self.page.evaluate("calls"), [
            ["media_player", verb, {"entity_id":MINI}] for verb in ("media_pause","media_play")])
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        self.assertFalse(self.actions)

    def test_stale_book_and_replaced_stream(self):
        for change in ("timeline", "stream"):
            self.picker()
            if change == "timeline":
                self.rooms[1]["timelineId"] = "new-book"
            else:
                self.page.evaluate("""id => { const a = hass.states[id].attributes;
                    a.media_content_id = a.media_content_id.replace('a'.repeat(32), 'b'.repeat(32)); }""", MINI)
            self.ui.get_by_role("button", name="Pause · Nest Mini").tap()
            expect(self.ui.locator("#picker")).not_to_be_visible()
            expect(self.ui.locator("#notice")).to_contain_text("Nest Mini")
            self.assertFalse(self.page.evaluate("calls.length"))

    def test_accounts_stay_behind_person_icon(self):
        self.page.set_viewport_size({"width":320,"height":568})
        self.ui.locator(".account").tap()
        expect(self.ui.locator("#manage")).to_have_attribute("href", "profiles")
        expect(self.ui.locator("#listeners")).to_contain_text("Alma")
        self.ui.locator("#listeners button", has_text="Max").tap()
        expect(self.ui.locator("#account-title")).to_contain_text("Max")
        self.ui.get_by_role("button", name="Log ud").tap()
        expect(self.ui.locator("#account")).not_to_be_visible()
        self.assertEqual(self.actions, [("/remote/second/login", {"action":"logout"})])
        self.assertFalse(self.page.evaluate("calls.length"))


if __name__ == "__main__":
    unittest.main()
