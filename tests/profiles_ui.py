"""Several profiles and two concurrent, synthetic HA pairs. No real loans or device commands."""
import json
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect
from volume_ui import (AUDIO, BOOK, MA, MINI, OPTIONS, ORIGIN, PANEL, PARENT, ROOM, SOURCE, serve_asset, serve_page,
                       speakers)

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
        self.warm = True  # The app was running, and the page brings the shelf along.
        self.handoff = "move"
        a, b = speakers(), speakers(ROOM)
        b[MA]["attributes"].update(source="Biblo GO! 2", media_content_id=SECOND)
        b[AUDIO]["attributes"].update(media_title="Vitello - Biblo GO!", media_album_name="Biblo GO! 2")
        states = {**a, ROOM:b[MA], MINI:b[AUDIO], "timer.example":dict(state="idle")}
        self.profiles = [dict(id=1, name="Alma"), dict(id=2, name="Max")]
        self.names = {1:"Liv Test", 2:"Bo Test"}
        registry = {}
        outputs = [dict(pair, label=name) for pair, name in zip(OPTIONS["speakers"], ("Nest Audio", "Nest Mini"))]
        for i, pair in enumerate(OPTIONS["speakers"]):
            states[pair["cast"]]["attributes"]["supported_features"] = 16389
            for key, platform, uid in (("player","music_assistant","ma_id"), ("cast","cast","cast_uuid")):
                entity = pair[key]
                registry[entity] = dict(entity_id=entity, platform=platform, unique_id=pair[uid])
            book = dict(BOOK, id=str(i+1), title=["Villads i Valby","Vitello"][i])
            self.rooms.append(dict(profile=i+1, profiles=self.profiles, source=[SOURCE,SECOND][i],
                                   speakers=dict(origin=OPTIONS["ma_origin"], outputs=outputs), output=pair["player"],
                                   held=False, loading=False, playout="ready", book=book, timelineId="track"+str(i),
                                   sleepUntil=time.time()+900 if i else None))
        self.loans = [r["book"] for r in self.rooms]
        self.parent = PARENT.replace("</script>", f"""hass.user.is_admin = true;
            window.registry = {json.dumps(registry)};
            hass.states = {json.dumps(states)};
            hass.callService = async (...args) => {{
              calls.push(args);
              if (args[1] === 'play_media') {{
                const {{entity_id, media_content_id}} = args[2];
                const player = hass.states[entity_id];
                const cast = hass.states[entity_id === '{ROOM}' ? '{MINI}' : '{AUDIO}'];
                const source = media_content_id === '{SECOND}' ? 'Biblo GO! 2' : 'Biblo GO!';
                Object.assign(player.attributes, {{source, media_content_id}});
                Object.assign(cast.attributes, {{media_title:source, media_album_name:source}});
                player.state = cast.state = 'playing';
              }} else if (args[1] === 'media_stop') {{
                const player = args[2].entity_id;
                hass.states[player].state = 'idle';
                hass.states[player === '{ROOM}' ? '{MINI}' : '{AUDIO}'].state = 'off';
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
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_have_text("Alma")
        expect(self.ui.locator("#now strong")).to_have_text("Villads i Valby")

    def serve(self, route):
        url = urlsplit(route.request.url)
        if url.netloc != "local.invalid" or url.path == "/favicon.ico":
            return route.abort()
        if url.path == PANEL:
            return route.fulfill(content_type="text/html", body=self.parent)
        path = url.path.removeprefix("/remote/")
        if path == "rooms":
            return route.fulfill(json={"rooms":self.rooms})
        accounts = [dict(p, signedIn=p["id"] in self.names, account=self.names.get(p["id"])) for p in self.profiles]
        if path == "accounts":
            return route.fulfill(json={"accounts":accounts})
        if serve_asset(route):
            return
        if "/" not in path:
            # Playwright cannot answer with the redirect that the app uses here.
            return route.fulfill(content_type="text/html", body="<script>location.replace('1/')</script>")
        number, path = path.split("/")
        second = number == "2"
        room = self.rooms[second] if number in "12" else dict(
            self.rooms[1], profile=int(number), book=None, output=None, timelineId=None, sleepUntil=None)
        shelf = dict(room, books=[self.loans[second]], points={})
        status = dict(room, loaded=bool(room["book"]), playing=bool(room["book"]) and not room["held"],
                      position=95, duration=3600, listenPosition=90, queue=[])
        if path == "":
            return serve_page(route, accounts=accounts, **(dict(shelf=shelf, status=status) if self.warm else {}))
        if path == "books":
            return route.fulfill(json=shelf)
        if path == "status":
            return route.fulfill(json=status)
        if path == "speaker":
            return route.fulfill(json={"matched":any(route.request.post_data_json ==
                {k:pair[k] for k in ("player", "cast", "ma_id", "cast_uuid")} for pair in OPTIONS["speakers"])})
        self.actions.append((url.path, route.request.post_data_json))
        if path == "play":
            if route.request.post_data_json["action"] == "prepare":
                return route.fulfill(json={"ticket":"prepared"})
            if route.request.post_data_json["action"] == "release":
                room.update(output=None, held=True)
                return route.fulfill(json=dict(room, loaded=True, playing=False, queue=[], handoff=self.handoff))
            output = route.request.post_data_json["output"]
            if self.rooms[not second]["output"] == output:
                self.rooms[not second].update(output=None, held=True)
            room.update(book=self.loans[second], output=output, timelineId="new", held=False)
            return route.fulfill(json=dict(room, loaded=True, playing=True, queue=[]))
        if path == "login":
            self.assertEqual(route.request.post_data_json, {"action":"logout"})
            self.names.pop(int(number))
            room.update(book=None, output=None, timelineId=None)
            return route.fulfill(json={"state":"signed-out", "stopped":True})
        return route.abort()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def picker(self):
        self.ui.locator("#output").tap()
        expect(self.ui.locator("#outputs .select-room")).to_have_count(2)

    def profile(self, name):
        self.ui.locator("#profiles button", has_text=name).tap()
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_have_text(name)

    def test_select_does_not_move_or_stop_a_book(self):
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        self.picker()
        expect(self.ui.locator("#outputs")).to_contain_text("Vitello")
        self.ui.locator("#picker").get_by_role("button", name="Luk").tap()
        self.profile("Max")
        expect(self.ui.locator("#now strong")).to_have_text("Vitello")
        expect(self.ui.locator("#cards")).not_to_contain_text("Villads")
        expect(self.ui.locator("#timer small")).to_have_text("15 min")
        self.ui.get_by_role("button", name="Lydstyrke · Nest Mini").tap()
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)
        self.ui.get_by_role("button", name="Skru op").tap()
        self.page.wait_for_function("calls.length === 1")
        self.assertEqual(self.page.evaluate("calls[0][2].entity_id"), MINI)
        self.profile("Alma")
        expect(self.ui.get_by_role("button", name="Lydstyrke · Nest Audio")).to_be_visible()
        expect(self.ui.locator("#level")).to_be_hidden()
        expect(self.ui.locator("#timer small")).to_have_text("")
        self.assertEqual(self.page.evaluate("calls.length"), 1)

    def test_jump_only_moves_the_selected_story(self):
        self.profile("Max")
        expect(self.ui.locator("#now strong")).to_have_text("Vitello")
        with self.page.expect_response("**/2/play"):
            self.ui.get_by_role("button", name="15 sekunder frem").tap()
        self.assertEqual(self.actions, [("/remote/2/play", dict(
            action="seek", sample=False, timelineId="track1", output=ROOM, position=105))])
        self.assertFalse(self.page.evaluate("calls.length"))

    def test_start_a_second_story_without_replacing_the_first(self):
        self.idle(1)
        self.profile("Max")
        self.picker()
        choice = self.ui.locator("#outputs .select-room", has_text="Nest Mini")
        expect(choice).to_contain_text("Ledig")
        expect(choice).not_to_contain_text("Max")
        choice.tap()
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_have_text("Max")
        self.ui.locator(".listen", has_text="Vitello").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "play_media",
            dict(entity_id=ROOM, media_content_type="music", media_content_id=SECOND)]])
        self.assertEqual([(path, data["action"], data["output"]) for path, data in self.actions], [
            ("/remote/2/play", "prepare", ROOM), ("/remote/2/play", "loan", ROOM)])
        self.picker()
        expect(self.ui.locator("#outputs .room-action")).to_have_count(2)
        expect(self.ui.locator("#outputs")).to_contain_text("Villads i Valby")

    def test_picker_shows_the_live_source_during_a_takeover(self):
        self.rooms[0]["output"] = ROOM
        self.picker()
        mini = self.ui.locator("#outputs .select-room", has_text="Nest Mini")
        expect(mini).to_contain_text("Max · Afspiller")
        expect(mini).to_contain_text("Vitello")
        expect(self.ui.get_by_role("button", name="Pause · Nest Mini")).to_be_visible()

    def test_pause_resume_the_other_room(self):
        self.picker()
        self.ui.get_by_role("button", name="Pause · Nest Mini").tap()
        expect(self.ui.locator("#picker")).not_to_be_visible()
        self.rooms[1].update(held=True, canResume=True)
        self.picker()
        self.ui.get_by_role("button", name="Afspil · Nest Mini").tap()
        expect(self.ui.locator("#picker")).not_to_be_visible()
        self.assertEqual(self.page.evaluate("calls"), [
            ["media_player", verb, {"entity_id":MINI}] for verb in ("media_pause","media_play")])
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        self.assertFalse(self.actions)

    def pause_second(self):
        self.rooms[1].update(held=True, canResume=True)
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'paused')", [ROOM, MINI])

    def test_pressed_room_buttons_keep_their_text_colour(self):
        self.picker()
        for selector in (".select-room", ".room-action"):
            button = self.ui.locator("#outputs " + selector).first
            normal = button.evaluate("b => getComputedStyle(b).color")
            button.hover()
            self.page.mouse.down()
            self.assertTrue(button.evaluate("b => b.matches(':active')"))
            self.assertEqual(button.evaluate("b => getComputedStyle(b).color"), normal)
            self.page.mouse.move(0, 0)
            self.page.mouse.up()
        self.assertFalse(self.page.evaluate("calls.length"))

    def test_external_timer_expires_before_tap(self):
        self.pause_second()
        self.page.evaluate("""hass.states['timer.example'] = {state:'active', last_updated:'before',
            attributes:{finishes_at:new Date(Date.now()+60000).toISOString()}}""")
        self.picker()
        self.page.evaluate("hass.states['timer.example'] = {state:'idle', last_updated:'after'}")
        self.ui.get_by_role("button", name="Afspil · Nest Mini").tap()
        expect(self.ui.locator("#notice")).to_contain_text("Nest Mini")
        self.assertFalse(self.page.evaluate("calls.length"))

    def test_resume_permission_lost_before_and_after_opening(self):
        self.pause_second()
        self.picker()
        self.rooms[1]["canResume"] = False
        self.ui.get_by_role("button", name="Afspil · Nest Mini").tap()
        expect(self.ui.locator("#notice")).to_contain_text("Nest Mini")
        self.picker()
        expect(self.ui.locator("#outputs")).to_contain_text("Tjek højttaler")
        expect(self.ui.get_by_role("button", name="Afspil · Nest Mini")).to_have_count(0)
        self.assertFalse(self.page.evaluate("calls.length"))

    def idle(self, index):
        self.rooms[index].update(book=None, output=None, timelineId=None, sleepUntil=None)
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'idle')",
                           [ROOM, MINI] if index else [MA, AUDIO])

    def test_one_speaker_is_selected_for_both_profiles(self):
        for i, room in enumerate(self.rooms):
            self.idle(i)
            room["speakers"]["outputs"] = room["speakers"]["outputs"][1:]
        for name in ("Max", "Alma"):
            self.profile(name)
            expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
            self.ui.locator("#output").tap()
            expect(self.ui.locator("#outputs .select-room")).to_have_count(1)
            self.ui.locator("#picker").get_by_role("button", name="Luk").tap()
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)

    def test_speaker_choice_is_shared_and_never_switches_profile(self):
        self.idle(0)
        self.idle(1)
        self.profile("Max")
        self.picker()
        self.ui.locator("#outputs .select-room", has_text="Nest Mini").tap()
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        self.profile("Alma")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        self.picker()
        self.ui.locator("#outputs .select-room", has_text="Nest Audio").tap()
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        expect(self.ui.locator("#cards")).to_contain_text("Villads")
        self.profile("Max")
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        expect(self.ui.locator("#cards")).to_contain_text("Vitello")
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)

    def test_both_profiles_can_take_turns_on_the_same_mini(self):
        self.idle(0)
        self.idle(1)
        self.profile("Max")
        self.profile("Alma")
        self.ui.locator(".listen", has_text="Villads").tap()
        expect(self.ui.locator("#picker h2")).to_have_text("Afspil på")
        self.ui.locator("#outputs .select-room", has_text="Nest Mini").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.profile("Max")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        expect(self.ui.locator("#level")).to_be_disabled()
        self.picker()
        expect(self.ui.locator("#outputs .select-room", has_text="Nest Mini")).to_contain_text("Alma · Afspiller")
        self.ui.locator("#outputs .select-room", has_text="Nest Mini").tap()
        self.assertEqual(self.page.evaluate("calls.length"), 1)
        self.page.once("dialog", lambda d: d.dismiss())
        self.ui.locator(".listen", has_text="Vitello").tap()
        expect(self.ui.locator("#output")).to_be_enabled()
        self.assertEqual(len(self.actions), 2)
        self.assertEqual(self.page.evaluate("calls.length"), 1)
        self.page.once("dialog", lambda d: d.accept())
        self.ui.locator(".listen", has_text="Vitello").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "play_media",
            dict(entity_id=ROOM, media_content_type="music", media_content_id=source)]
            for source in (SOURCE, SECOND)])
        self.assertEqual([(path, data["action"], data["output"]) for path, data in self.actions], [
            (prefix + "play", action, ROOM) for prefix in ("/remote/1/", "/remote/2/")
            for action in ("prepare", "loan")])

    def choose(self, name):
        self.picker()
        self.ui.locator("#outputs .select-room", has_text=name).tap()

    def commands(self):
        return [(data["action"], data["output"]) for _, data in self.actions]

    def test_a_playing_book_moves_to_the_chosen_speaker(self):
        self.idle(1)
        self.picker()
        expect(self.ui.locator("#room-help")).to_contain_text("flytter med")
        self.ui.locator("#outputs .select-room", has_text="Nest Mini").tap()
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.page.evaluate("calls"), [
            ["media_player", "media_stop", dict(entity_id=MA)],
            ["media_player", "play_media", dict(entity_id=ROOM, media_content_type="music",
                                                media_content_id=SOURCE)]])
        self.assertEqual(self.commands(), [("release", MA), ("prepare", ROOM), ("resume", ROOM)])
        self.profile("Max")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")

    def test_a_paused_book_waits_on_the_new_speaker_even_over_a_paused_one(self):
        self.pause_second()
        self.rooms[0].update(held=True)
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'paused')", [MA, AUDIO])
        self.page.frame(name="shelf").evaluate("sync()")
        expect(self.ui.locator("#toggle[aria-label=Afspil]")).to_be_enabled()
        self.choose("Nest Mini")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        expect(self.ui.locator("#playback")).to_have_text("På pause")
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "media_stop", dict(entity_id=MA)]])
        self.assertEqual(self.commands(), [("release", MA)])
        # Max is only paused there. Taking turns needs no warning.
        self.ui.locator("#toggle").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.commands()[1:], [("prepare", ROOM), ("resume", ROOM)])
        self.assertEqual(self.page.evaluate("calls[1][2]"), dict(
            entity_id=ROOM, media_content_type="music", media_content_id=SOURCE))

    def test_moving_to_a_playing_speaker_asks_once_and_can_be_declined(self):
        asked = []

        def answer(accept):
            self.page.once("dialog", lambda d: (asked.append(d.message), d.accept() if accept else d.dismiss()))

        answer(False)
        self.choose("Nest Mini")
        expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
        expect(self.ui.locator("#playback")).to_have_text("Afspiller")
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)
        answer(True)
        self.choose("Nest Mini")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(asked, ["Erstat afspilningen på Nest Mini?"] * 2)
        self.assertEqual(self.commands(), [("release", MA), ("prepare", ROOM), ("resume", ROOM)])

    def test_a_story_started_there_during_the_move_is_not_replaced_unasked(self):
        self.idle(1)
        held, asked = [], []
        self.page.route("**/play", held.append, times=1)
        self.choose("Nest Mini")
        expect(self.ui.locator("#playback")).to_have_text("Skifter højttaler…")
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'playing')", [ROOM, MINI])
        self.page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        self.serve(held[0])
        expect(self.ui.locator("#toggle[aria-label=Afspil]")).to_be_enabled()
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        self.assertEqual(asked, ["Erstat afspilningen på Nest Mini?"])
        self.assertEqual(self.commands(), [("release", MA)])
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "media_stop", dict(entity_id=MA)]])

    def test_a_move_names_the_book_and_timer_it_saw(self):
        self.idle(1)
        self.rooms[0]["sleepUntil"] = deadline = time.time() + 900
        self.page.frame(name="shelf").evaluate("sync()")
        self.choose("Nest Mini")
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        release, prepare = (data for _, data in self.actions[:2])
        self.assertEqual((release["timelineId"], release["sleepUntil"], release["playing"]), ("track0", deadline, True))
        self.assertEqual((prepare["sleepUntil"], prepare["handoff"]), (deadline, "move"))

    def test_nothing_follows_when_someone_else_acted_during_the_move(self):
        # The server revoked the move, or another phone already plays this source there.
        for handoff in (None, "move"):
            with self.subTest(handoff=handoff):
                self.idle(1)
                self.handoff = handoff
                held = []
                self.page.route("**/play", held.append, times=1)
                self.choose("Nest Mini")
                expect(self.ui.locator("#playback")).to_have_text("Skifter højttaler…")
                if handoff:
                    # Stopping the old speaker is when the other phone's stream shows.
                    self.page.evaluate("""([from, to]) => {
                        const call = hass.callService;
                        hass.callService = async (...args) => {
                            await call(...args);
                            if (args[1] === 'media_stop') for (let i = 0; i < 2; i++) {
                                const old = hass.states[from[i]], next = hass.states[to[i]];
                                next.state = 'playing';
                                next.attributes = {...old.attributes, media_content_id:i ? window.stream : old.attributes.media_content_id};
                            }
                        };
                        window.stream = hass.states[to[1]].attributes.media_content_id;
                    }""", [[MA, AUDIO], [ROOM, MINI]])
                self.serve(held[0])
                expect(self.ui.locator("#notice")).to_contain_text("har ændret sig")
                self.assertEqual(self.commands(), [("release", MA)] * (2 if handoff else 1))
                self.assertNotIn("play_media", [c[1] for c in self.page.evaluate("calls")])
                if not handoff:
                    self.rooms[0].update(output=MA, held=False)
                    self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'playing')", [MA, AUDIO])
                    self.page.frame(name="shelf").evaluate("sync()")
                    expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
                    expect(self.ui.locator("#playback")).to_have_text("Afspiller")

    def test_a_pause_on_the_old_speaker_during_the_move_wins(self):
        self.idle(1)
        held = []
        self.page.route("**/play", held.append, times=1)
        self.choose("Nest Mini")
        expect(self.ui.locator("#playback")).to_have_text("Skifter højttaler…")
        self.page.evaluate("ids => ids.forEach(id => hass.states[id].state = 'paused')", [MA, AUDIO])
        self.serve(held[0])
        expect(self.ui.locator("#notice")).to_contain_text("har ændret sig")
        expect(self.ui.locator("#output")).to_contain_text("Nest Mini")
        expect(self.ui.locator("#toggle[aria-label=Afspil]")).to_be_enabled()
        self.assertEqual(self.commands(), [("release", MA)])
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "media_stop", dict(entity_id=MA)]])

    def test_an_unavailable_speaker_never_interrupts_the_book(self):
        for entity in (ROOM, MINI):
            before = self.page.evaluate("id => hass.states[id].state", entity)
            self.page.evaluate("id => hass.states[id].state = 'unavailable'", entity)
            self.choose("Nest Mini")
            expect(self.ui.locator("#notice")).to_contain_text("ikke tilgængelig")
            expect(self.ui.locator("#output")).to_contain_text("Nest Audio")
            self.ui.locator("#notice-close").tap()
            self.page.evaluate("([id, state]) => hass.states[id].state = state", [entity, before])
        self.assertFalse(self.page.evaluate("calls.length"))
        self.assertFalse(self.actions)

    def test_profiles_wait_for_a_move_to_finish(self):
        self.idle(1)
        held = []
        self.page.route("**/play", held.append, times=1)
        self.choose("Nest Mini")
        expect(self.ui.locator("#playback")).to_have_text("Skifter højttaler…")
        for button in self.ui.locator("#profiles button").all():
            expect(button).to_be_disabled()
        self.serve(held[0])
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.profile("Max")

    def test_picker_tells_other_sound_from_a_missing_speaker(self):
        self.idle(1)
        for state, label in (("playing", "I brug"), ("paused", "I brug"), ("unavailable", "Tjek højttaler")):
            self.page.evaluate("""([ids, state]) => { for (const id of ids) hass.states[id] = {state,
                attributes:{app_name:"Radio", media_title:"Nyheder"}}; }""", [[ROOM, MINI], state])
            self.picker()
            expect(self.ui.locator("#outputs .select-room", has_text="Nest Mini")).to_contain_text(label)
            self.ui.locator("#picker").get_by_role("button", name="Luk").tap()

    def test_second_listener_can_play_on_the_other_speaker(self):
        self.idle(0)
        self.idle(1)
        self.profile("Max")
        self.picker()
        self.ui.locator("#outputs .select-room", has_text="Nest Audio").tap()
        self.ui.locator(".listen", has_text="Vitello").tap()
        expect(self.ui.locator("#toggle[aria-label=Pause]")).to_be_enabled()
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "play_media",
            dict(entity_id=MA, media_content_type="music", media_content_id=SECOND)]])

    def people(self):
        self.ui.get_by_role("button", name="Profiler").tap()
        return self.ui.locator("#logins .room")

    def test_each_profile_shows_who_is_signed_in(self):
        self.page.set_viewport_size({"width":320,"height":568})
        expect(self.people()).to_have_text(["AlmaLiv TestLog ud", "MaxBo TestLog ud"])
        expect(self.ui.locator("#manage")).to_have_attribute("href", "../profiles")
        self.assertFalse(self.actions)
        self.assertFalse(self.page.evaluate("calls.length"))

    def test_signing_another_profile_in_does_not_touch_this_one(self):
        self.idle(1)
        del self.names[2]
        steps = []

        def login(route):
            data = route.request.post_data_json
            steps.append(data["action"])
            if data == {"action":"prepare"}:
                return route.fulfill(json=dict(state="ready", ticket="fixture", library="Testby"))
            self.assertEqual(data, dict(action="submit", ticket="fixture", user="test-id", pin="test-code", remember=True))
            self.names[2] = "Bo Test"
            return route.fulfill(json=dict(state="signed-in"))

        self.page.route("**/2/login", login)
        expect(self.people()).to_have_text(["AlmaLiv TestLog ud", "MaxIkke logget indLog ind"])
        self.ui.get_by_role("button", name="Log ind · Max").tap()
        expect(self.ui.locator("#account-title")).to_have_text("Log ind · Max")
        expect(self.ui.locator("#branch")).to_have_text("Testby")
        self.ui.locator("#borrower").fill("test-id")
        self.ui.locator("#pin").fill("test-code")
        self.ui.locator("#signin [type=submit]").tap()
        expect(self.ui.locator("#logins .room")).to_have_text(["AlmaLiv TestLog ud", "MaxBo TestLog ud"])
        expect(self.ui.locator("#account")).not_to_be_visible()
        expect(self.ui.locator("#pin")).to_have_value("")
        self.ui.locator("#accounts").get_by_role("button", name="Luk").tap()
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_have_text("Alma")
        expect(self.ui.locator("#now strong")).to_have_text("Villads i Valby")
        expect(self.ui.locator("#cards")).to_contain_text("Villads")
        self.assertEqual(steps, ["prepare", "submit"])
        self.assertFalse(self.actions)
        self.assertFalse(self.page.evaluate("calls.length"))

    def test_signing_another_profile_out_only_stops_its_own_speaker(self):
        rows = self.people()
        self.ui.get_by_role("button", name="Log ud · Max").tap()
        expect(rows).to_have_text(["AlmaLiv TestLog ud", "MaxIkke logget indLog ind"])
        self.page.wait_for_function("calls.length")
        self.assertEqual(self.page.evaluate("calls"), [["media_player", "media_stop", {"entity_id":ROOM}]])
        self.assertEqual(self.actions, [("/remote/2/login", {"action":"logout"})])
        self.ui.locator("#accounts").get_by_role("button", name="Luk").tap()
        expect(self.ui.locator("#playback")).to_have_text("Afspiller")
        expect(self.ui.locator("#cards")).to_contain_text("Villads")

    def test_ten_profiles_fit_a_small_phone(self):
        self.page.set_viewport_size({"width":320,"height":568})
        self.profiles += [dict(id=n, name="Profil nummer " + str(n)) for n in range(3, 11)]
        self.page.frame(name="shelf").evaluate("void sync()")
        expect(self.ui.locator("#profiles button")).to_have_count(10)
        frame = self.page.frame(name="shelf")
        self.assertTrue(frame.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.assertEqual(frame.evaluate("""[...document.querySelectorAll('#output, .account')].filter(e => {
            const box = e.getBoundingClientRect(); return box.left < 0 || box.right > innerWidth || box.width < 40; }).length"""), 0)
        expect(self.people()).to_have_count(10)
        self.ui.get_by_role("button", name="Log ind · Profil nummer 10").scroll_into_view_if_needed()
        expect(self.ui.get_by_role("button", name="Log ind · Profil nummer 10")).to_be_in_viewport()
        self.assertTrue(self.ui.locator("#accounts").evaluate("e => e.scrollWidth <= e.clientWidth"))
        self.ui.locator("#accounts").get_by_role("button", name="Luk").tap()
        self.profile("Profil nummer 10")
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_be_in_viewport()
        self.assertTrue(self.page.frame(name="shelf").url.endswith("/remote/10/"))

    def test_an_opened_profile_waits_for_its_loans(self):
        room = self.rooms[1]
        room.update(book=None, output=None, timelineId=None, sleepUntil=None)
        delayed, self.warm = [], False
        self.page.route("**/2/books", delayed.append)
        with self.page.expect_request("**/2/books"):
            self.profile("Max")
        expect(self.ui.locator("#feedback")).to_have_text("Henter dine lån…")
        delayed[0].fulfill(json=dict(room, books=[self.loans[1]], points={}))
        expect(self.ui.locator("#cards")).to_contain_text("Vitello")
        self.assertFalse(self.actions)

    def test_the_others_are_within_reach_when_a_profile_cannot_start(self):
        self.warm = False
        self.page.route("**/1/status", lambda route: route.fulfill(status=503, json={"ok":False}))
        self.page.route("**/1/books", lambda route: route.fulfill(status=503, json={"ok":False}))
        self.page.reload()
        expect(self.ui.locator("#empty h2")).to_have_text("Dine lån kunne ikke hentes")
        expect(self.ui.locator("#profiles [aria-pressed=true]")).to_have_text("Alma")
        self.profile("Max")
        expect(self.ui.locator("#cards")).to_contain_text("Vitello")
        self.assertFalse(self.actions)

    def test_a_removed_profile_returns_to_the_first(self):
        self.profile("Max")
        self.page.route("**/2/status", lambda route: route.fulfill(status=410, json={"error":"retired"}))
        self.profiles.pop()
        self.page.frame(name="shelf").evaluate("void sync()")
        expect(self.ui.locator("#profiles")).to_be_hidden()
        expect(self.ui.locator("#now strong")).to_have_text("Villads i Valby")
        self.assertTrue(self.page.frame(name="shelf").url.endswith("/remote/1/"))
        self.assertFalse(self.actions)
        self.assertFalse(self.page.evaluate("calls.length"))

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


if __name__ == "__main__":
    unittest.main()
