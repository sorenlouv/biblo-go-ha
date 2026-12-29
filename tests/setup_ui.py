"""First run in a simulated HA panel. All HTTP and WS requests stay in Playwright."""
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect

APP = Path(__file__).parents[1] / "biblo_player"
sys.path.insert(0, str(APP))
import onboarding
import settings

SLUG = "42a19fa3_biblo_player"
PANEL = "/app/" + SLUG
INGRESS = "/api/hassio_ingress/player/"
MA = "/api/hassio_ingress/music/ws"
EXAMPLE = json.loads(Path(__file__).with_name("options.json").read_text())
PAIR = EXAMPLE["speakers"][0]
INSTANCE = "vban_receiver--Example"
SECOND = "vban_receiver--Second"
SECOND_SOURCE = SECOND + "://audio_source/main"
PARENT = """<!doctype html><meta name="viewport" content="width=device-width">
<body style="margin:0"><home-assistant></home-assistant>
<script>
document.querySelector('home-assistant').hass =
  {user:{id:"user",is_admin:true},callWS:message => window.ha(message)};
</script><iframe title="Biblo" style="border:0;width:100vw;height:100vh"
src="/api/hassio_ingress/player/"></iframe>"""
RECEIVER = dict(bind_ip="127.0.0.1", sender_host="127.0.0.1", bind_port=6980,
                vban_stream_name="Biblo", audio_format="S16LE", sample_rate=44100, audio_channels=2)


class SetupUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.options = {"users": [], "speakers": [], "setup": False}
        self.writes = []
        self.requests = []
        self.errors = []
        self.receivers = []
        self.version = "2.11.3"
        self.transport = RECEIVER
        self.defaults = {}
        self.disconnect = self.replace = False
        self.cast_available = True
        self.player_type = "player"
        self.progress = self.dual_setup = False
        self.stale_rooms = None
        self.room_reads = 0
        self.completion_event = False
        self.fields = list(RECEIVER)
        self.cast = PAIR["cast_uuid"]
        self.started = self.profiles = False
        self.idle = True
        self.states = {s[key]: {"state":"idle"} for s in EXAMPLE["speakers"] for key in ("cast", "player")}

    def ha(self, msg):
        if msg["type"] == "config/entity_registry/list":
            return [{"entity_id": pair[key], "platform": platform, "unique_id": pair[uid]}
                    for pair in EXAMPLE["speakers"]
                    for key, platform, uid in (("cast", "cast", "cast_uuid"), ("player", "music_assistant", "ma_id"))]
        if msg["type"] == "supervisor/ingress/info":
            assert msg["slug"] == "d5369777_music_assistant"
            return {"ingress_url": MA[:-3], "state": "started"}
        assert msg["type"] == "supervisor/api" and msg["endpoint"].startswith("/addons/" + SLUG + "/")
        if msg["method"] == "get":
            return {"ingress_url": INGRESS[:-1], "options": self.options, "slug": SLUG}
        action = msg["endpoint"].split("/")[-1]
        self.writes.append(action)
        if action == "options":
            self.options = msg["data"]["options"]
        else:
            assert action == "restart"
            self.started = True
        return {}

    def on_socket(self, ws):
        assert ws.url == "wss://local.invalid" + MA
        ws.send(json.dumps(dict(homeassistant_addon=True, server_version=self.version)))
        def respond(message):
            msg = json.loads(message)
            command, args = msg["command"], msg["args"]
            self.requests.append((command, args))
            if command in ("config/providers/setup", "config/flows/submit", "config/providers/save", "config/flows/abort"):
                self.writes.append(command)
            if command == "config/flows/submit" and self.disconnect:
                self.disconnect = False
                self.receivers = [{"name":None, "instance_id":INSTANCE}]
                ws.close(code=1011)
                return
            if command == "config/providers/save" and self.replace:
                self.cast = EXAMPLE["speakers"][1]["cast_uuid"]
            if command == "config/providers/reconfigure" and args["instance_id"] == "vban_receiver--Broken":
                ws.send(json.dumps({"message_id":msg["message_id"], "result":{"type":"abort"}}))
                return
            done = {"type":"finish", "flow_id":"test", "result":{"instance_id":INSTANCE}}
            working = {"type":"progress", "step_id":"working", "flow_id":"test"}
            responses = {
                "auth/me":{"role":"admin"},
                "players/all":[{"player_id":PAIR["ma_id"], "name":"Højttaler", "type":self.player_type,
                                "protocols":[{"domain":"chromecast", "protocol_id":self.cast,
                                              "available":self.cast_available}]}],
                "streams/info":{"base_url":EXAMPLE["ma_origin"]},
                "config/providers":self.receivers,
                "config/providers/reconfigure":{"type":"form", "flow_id":"inspect",
                    "entries":[{"key":k, "value":v, "default_value":self.defaults.get(k)}
                               for k,v in self.transport.items()]},
                "config/providers/setup":{"type":"form", "step_id":"user", "flow_id":"test",
                                          "entries":[{"key": k} for k in self.fields]},
                "config/flows/submit":working if self.progress else done,
                "config/flows/get":done,
                "config/flows/abort":None,
                "config/providers/save":None,
                "config/providers/get":{"status":"loaded", "name":"Biblo GO!",
                                        "values":{"allow_audio_analysis":{"value":False}}},
                "music/live_sources":[{"name":"Biblo GO!", "id":EXAMPLE["source"]}],
            }
            if self.profiles or self.dual_setup:
                second = EXAMPLE["speakers"][1]
                responses["players/all"].append(dict(player_id=second["ma_id"], type="player",
                    protocols=[dict(domain="chromecast", protocol_id=second["cast_uuid"])]))
                responses["music/live_sources"].append(dict(name="Biblo GO! 2", id=SECOND_SOURCE))
                if self.profiles or self.writes.count("config/providers/setup") == 2:
                    responses["config/providers/setup"]["flow_id"] = "test2"
                    done.update(flow_id="test2", result={"instance_id":SECOND})
                    working["flow_id"] = "test2"
                if args.get("instance_id") == SECOND:
                    responses["config/providers/get"]["name"] = "Biblo GO! 2"
            ws.send(json.dumps({"event":"notification"}))
            ws.send(json.dumps({"message_id":msg["message_id"], "result":responses[command]}))
            if self.progress and command == "config/flows/submit":
                ws.send(json.dumps({"event":"setup_flow_updated", "object_id":"other", "data":{"type":"abort"}}))
                if self.completion_event:
                    ws.send(json.dumps({"event":"setup_flow_updated", "object_id":"test", "data":done}))
        ws.on_message(respond)

    def serve(self, route):
        url = urlsplit(route.request.url)
        assert url.netloc == "local.invalid"
        if url.path == self.panel:
            parent = PARENT.replace("is_admin:true},", "is_admin:true},states:" + json.dumps(self.states) + ",")
            if self.profiles:
                parent = parent.replace(INGRESS, INGRESS + "profiles")
            return route.fulfill(content_type="text/html", body=parent)
        if url.path == "/favicon.ico":
            return route.abort()
        assert url.path.startswith(INGRESS)
        name = url.path[len(INGRESS):]
        if name == "identity":
            return route.fulfill(json={"username":"demo", "id":"user", "profiles":self.profiles})
        if name == "profiles":
            name = ""
        if name == "idle":
            return route.fulfill(json={"idle":self.idle})
        if name == "validate":
            try:
                settings.validate(route.request.post_data_json)
            except ValueError:
                return route.fulfill(status=400)
            return route.fulfill(json={"valid": True})
        if name == "rooms" and self.started:
            self.room_reads += 1
            options = self.stale_rooms or self.options
            self.stale_rooms = None
            return route.fulfill(json={"rooms":[
                dict(source=p.source, speakers=dict(p.display(options["ma_origin"]), listener=p.name))
                for p in settings.profiles(options)]})
        if name == "status" and self.started:
            return route.fulfill(json={"ready": True, "speakers":{"listener":self.options.get("first_name")}})
        if self.started and name == "second/":
            return route.fulfill(content_type="text/html", body="<h1>Login</h1>")
        if self.started and name == "":
            return route.fulfill(content_type="text/html; charset=utf-8", body="<h1>Mine lån</h1>")
        assert name in ("", "setup.js", "setup.css")
        return route.fulfill(path=APP / (name or "setup.html"), headers=onboarding.HEADERS)

    def open(self, width=320, panel=PANEL):
        self.panel = panel
        self.page = self.browser.new_page(viewport={"width":width,"height":740})
        self.addCleanup(self.page.close)
        self.page.on("pageerror", lambda err: self.errors.append(str(err)))
        self.page.set_default_timeout(4000)
        self.page.expose_function("ha", self.ha)
        self.page.route("**/*", self.serve)
        self.page.route_web_socket("**/*", self.on_socket)
        self.page.goto("https://local.invalid" + panel)
        self.ui = self.page.frame_locator("iframe")

    def fill(self):
        self.ui.locator("#library").fill("https://www.go.example.dk/side")
        self.ui.get_by_role("checkbox").check()

    def submit(self):
        self.ui.locator("#save").click()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def accounts(self, **fields):
        self.profiles = True
        self.options = dict(EXAMPLE, **fields)
        self.receivers = [dict(name="Biblo GO!", instance_id=INSTANCE)]
        self.open()
        self.ui.locator("#first").fill("Alma")
        self.ui.locator("#second").fill("Max")

    def test_add_account_and_open_its_login(self):
        self.accounts()
        expect(self.ui.locator("#first-rooms")).to_have_text("Speaker A")
        self.submit()
        expect(self.ui.get_by_text("Login")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/providers/setup", "config/flows/submit",
                                       "config/providers/save", "options", "restart"])
        self.assertEqual(dict(self.requests)["config/flows/submit"]["values"],
                         dict(RECEIVER, bind_port=6981, vban_stream_name="Biblo2"))
        self.assertEqual(self.options, dict(EXAMPLE, first_name="Alma", second_name="Max",
            second_player=EXAMPLE["speakers"][1]["player"], second_source=SECOND_SOURCE))

    def test_invalid_names_before_writes(self):
        self.accounts()
        self.ui.locator("#second").fill("ALMA")
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("forskellige navne")
        self.assertFalse(self.writes)

    def test_busy_browser_blocks_profiles(self):
        self.idle = False
        self.accounts()
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Stop først")
        self.assertFalse(self.writes)

    def test_active_second_cast_blocks_profiles(self):
        self.states[EXAMPLE["speakers"][1]["cast"]]["state"] = "paused"
        self.accounts()
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Stop først")
        self.assertFalse(self.writes)

    def test_swap_speakers_reuses_second_receiver(self):
        self.accounts(first_name="Alma", second_name="Max", second_source=SECOND_SOURCE,
                      second_player=EXAMPLE["speakers"][1]["player"])
        self.receivers.append(dict(name="Biblo GO! 2", instance_id=SECOND))
        self.transport = dict(RECEIVER, bind_port=6981, vban_stream_name="Biblo2")
        self.stale_rooms = self.options.copy()
        self.ui.locator("#room").select_option(PAIR["player"])
        expect(self.ui.locator("#first-rooms")).to_have_text("Speaker B")
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/flows/abort", "options", "restart"])
        self.assertEqual(self.room_reads, 2)
        self.assertEqual(self.options["second_player"], PAIR["player"])
        self.assertEqual(self.options["source"], EXAMPLE["source"])

    def test_back_to_one_without_modifying_sources(self):
        self.accounts(first_name="Alma", second_name="Max", second_source=SECOND_SOURCE,
                      second_player=EXAMPLE["speakers"][1]["player"])
        self.ui.locator("#one").check()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["options", "restart"])
        self.assertEqual(settings.profiles(self.options), settings.profiles(EXAMPLE))

    def test_reconfigure_both_sources_with_independent_completion_events(self):
        # The first flow finishes by event. The second requires a poll.
        self.options = dict(EXAMPLE, setup=True, first_name="Alma", second_name="Max",
                            second_player=EXAMPLE["speakers"][1]["player"], second_source="")
        self.dual_setup = self.progress = self.completion_event = True
        self.open()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=7000)
        self.assertIn(("config/flows/get", {"flow_id":"test2"}), self.requests)
        self.assertEqual([(a["instance_id"], a["values"]["name"]) for cmd, a in self.requests
                          if cmd == "config/providers/save"], [(INSTANCE, "Biblo GO!"), (SECOND, "Biblo GO! 2")])
        self.assertEqual(self.options["second_source"], SECOND_SOURCE)
        self.assertEqual(self.options["source"], EXAMPLE["source"])

    def test_reconfigure_missing_second_speaker_requires_confirmation(self):
        self.options = dict(EXAMPLE, setup=True, first_name="Alma", second_name="Max",
                            second_player=EXAMPLE["speakers"][1]["player"], second_source=SECOND_SOURCE)
        self.receivers = [dict(name="Biblo GO!", instance_id=INSTANCE)]
        self.open()
        self.ui.locator("#remove").check()
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("afbrudt")
        self.assertFalse(self.writes)
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.options["speakers"], [PAIR])
        self.assertTrue(all(self.options[key] == "" for key in settings.PROFILE_FIELDS))
        self.assertEqual(self.writes, ["config/flows/abort", "options", "restart"])

    def test_from_empty_to_player(self):
        self.open()
        chooser = self.ui.get_by_role("link", name="biblogo.dk")
        expect(chooser).to_have_attribute("href", "https://biblogo.dk/")
        expect(chooser).to_have_attribute("target", "_blank")
        self.fill()
        self.assertFalse(self.writes)
        self.assertTrue(self.ui.locator("body").evaluate("el => el.scrollWidth <= innerWidth"))
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/providers/setup","config/flows/submit",
                                       "config/providers/save","options","restart"])
        calls = dict(self.requests)
        self.assertEqual(calls["config/flows/submit"]["values"], RECEIVER)
        self.assertEqual(calls["config/providers/save"]["values"], {"name":"Biblo GO!", "allow_audio_analysis":False})
        settings.validate(self.options)
        self.assertEqual(self.options, {**EXAMPLE, "setup":False, "speakers":[
            {**{k:v for k,v in PAIR.items() if k != "fast"}, "label":"Højttaler"}]})

    def test_existing_receiver_and_options(self):
        self.receivers = [{"name":"Biblo GO!", "instance_id":INSTANCE}]
        self.options = {**EXAMPLE, "setup":True, "users":["demo","second"], "speakers":[PAIR]}
        self.open(850)
        expect(self.ui.get_by_role("checkbox")).to_be_checked()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/flows/abort","options","restart"])
        self.assertIn(("config/flows/abort", {"flow_id":"inspect"}), self.requests)
        self.assertEqual(self.options["users"], ["demo","second"])
        self.assertEqual(self.options["speakers"], [PAIR])

    def test_sidebar_waits_for_slow_receiver_without_resubmitting(self):
        self.progress = True
        self.open(panel="/" + SLUG)
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=7000)
        self.assertIn(("config/flows/get", {"flow_id":"test"}), self.requests)
        self.assertEqual(self.writes, ["config/providers/setup","config/flows/submit",
                                       "config/providers/save","options","restart"])

    def test_completion_event_can_precede_poll(self):
        self.progress = self.completion_event = True
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=7000)
        self.assertNotIn("config/flows/get", dict(self.requests))
        self.assertEqual(self.writes.count("config/flows/submit"), 1)

    def test_reconfigure_requires_explicit_removal_of_unavailable_speaker(self):
        self.options = {**EXAMPLE, "setup":True}
        self.receivers = [{"name":"Biblo GO!", "instance_id":INSTANCE}]
        self.open()
        remove = self.ui.get_by_role("checkbox", name="Fjern utilgængelige")
        expect(remove).not_to_be_checked()
        expect(self.ui.locator("#list")).to_contain_text(EXAMPLE["speakers"][1]["label"])
        self.submit()
        self.assertTrue(remove.evaluate("e => e.validity.valueMissing"))
        self.assertFalse(self.writes)
        remove.check()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.options["speakers"], [PAIR])
        self.assertEqual(self.writes, ["config/flows/abort","options","restart"])

    def test_cancel_even_when_discovery_failed(self):
        self.options = {**EXAMPLE, "setup":True}
        self.cast = None
        self.open()
        expect(self.ui.locator("#status")).to_contain_text("Ingen fælles")
        self.ui.locator("#cancel").click()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.options, {**EXAMPLE, "setup":False})
        self.assertEqual(self.writes, ["options","restart"])

    def test_cancel_cannot_overwrite_concurrent_edits(self):
        self.options = {**EXAMPLE, "setup":True}
        self.open()
        expect(self.ui.locator("#save")).to_be_visible()
        self.options["users"] = ["demo", "second"]
        self.ui.locator("#cancel").click()
        expect(self.ui.locator("#status")).to_contain_text("ændret")
        self.assertFalse(self.writes)

    def test_speaker_missing(self):
        self.cast = "00000000-0000-4000-8000-000000000003"
        self.open()
        expect(self.ui.locator("#status")).to_contain_text("Ingen fælles")
        self.assertFalse(self.writes)

    def test_stale_selection_prevents_changes(self):
        self.open()
        self.fill()
        self.cast = EXAMPLE["speakers"][1]["cast_uuid"]
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Højttalerne er ændret")
        self.assertFalse(self.writes)

    def test_other_receiver_untouched(self):
        self.receivers = [{"name":"Other", "instance_id":"vban_receiver--Other"}]
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertNotIn("config/providers/reconfigure", dict(self.requests))
        self.assertEqual(dict(self.requests)["config/providers/save"]["instance_id"], INSTANCE)

    def test_unavailable_or_broken_unnamed_receiver_does_not_block_setup(self):
        self.receivers = [{"name":None, "instance_id":"vban_receiver--Unknown", "status":"unavailable"},
                          {"name":None, "instance_id":"vban_receiver--Broken"}]
        self.open()
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(dict(self.requests)["config/providers/save"]["instance_id"], INSTANCE)
        self.assertNotIn(("config/providers/reconfigure", {"instance_id":"vban_receiver--Unknown"}), self.requests)

    def test_receiver_form_can_omit_values_equal_to_the_default(self):
        self.receivers = [{"name":"Biblo GO!", "instance_id":INSTANCE}]
        self.defaults = {**RECEIVER, "bind_ip":"0.0.0.0", "vban_stream_name":"Network AUX"}
        self.transport = {k: v if v != self.defaults[k] else None for k, v in RECEIVER.items()}
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/flows/abort","options","restart"])

    def test_cannot_cancel_back_to_incomplete_settings(self):
        self.options = {**EXAMPLE, "setup":True, "users":[]}
        self.open()
        expect(self.ui.locator("#save")).to_be_visible()
        expect(self.ui.locator("#cancel")).to_be_hidden()

    def test_interrupted_setup_can_finish_without_creating_a_second_receiver(self):
        self.disconnect = True
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Åbn Music Assistant")
        self.page.reload()
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.fill()
        self.submit()
        expect(self.ui.get_by_text("Mine lån")).to_be_visible(timeout=6000)
        self.assertEqual(self.writes, ["config/providers/setup", "config/flows/submit",
                         "config/flows/abort", "config/providers/save", "options", "restart"])

    def test_refuse_wrong_port_and_do_not_rename_without_confirmation(self):
        self.transport = {**RECEIVER, "bind_port":6999}
        self.receivers = [{"name":"Biblo GO!", "instance_id":INSTANCE}]
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Kontrollér indstillingerne")
        self.transport = RECEIVER
        self.receivers[0]["name"] = None
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("afbrudt")
        self.assertEqual(self.writes, ["config/flows/abort"])
        self.assertEqual([cmd for cmd, _ in self.requests].count("config/providers/reconfigure"), 1)

    def test_old_music_assistant_reports_version_before_speaker_discovery(self):
        self.version = "2.10.16"
        self.open()
        expect(self.ui.locator("#status")).to_contain_text("2.11")
        self.assertFalse(self.requests)

    def test_stereo_pair_remains_selected_but_groups_are_excluded(self):
        self.player_type = "multi_channel"
        self.options = {**EXAMPLE, "setup":True, "speakers":[PAIR]}
        self.open()
        expect(self.ui.get_by_role("checkbox")).to_be_checked()
        self.player_type = "group"
        self.page.reload()
        expect(self.ui.locator("#status")).to_contain_text("Ingen fælles")
        self.assertFalse(self.writes)

    def test_detached_cast_protocol_is_not_selectable(self):
        self.cast_available = False
        self.open()
        expect(self.ui.locator("#status")).to_contain_text("Ingen fælles")
        self.assertFalse(self.writes)

    def test_speaker_replaced_during_setup(self):
        self.replace = True
        self.open()
        self.fill()
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Højttalerne er ændret")
        self.assertNotIn("options", self.writes)

    def test_no_wildcard_defaults_or_untrusted_url(self):
        self.open()
        self.fill()
        self.ui.locator("#library").fill("https://www.go.example.dk@other.net/")
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("Kontrollér bibliotekets")
        self.assertFalse(self.writes)
        self.fields.remove("bind_ip")
        self.ui.locator("#library").fill("go.example.dk")
        self.submit()
        expect(self.ui.locator("#status")).to_contain_text("understøttes ikke")
        self.assertEqual(self.writes, ["config/providers/setup", "config/flows/abort"])


if __name__ == "__main__":
    unittest.main()
