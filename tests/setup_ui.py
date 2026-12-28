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
        self.fields = list(RECEIVER)
        self.cast = PAIR["cast_uuid"]
        self.started = False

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
        ws.send(json.dumps(dict(homeassistant_addon=True)))
        def respond(message):
            msg = json.loads(message)
            command, args = msg["command"], msg["args"]
            self.requests.append((command, args))
            if command in ("config/providers/setup", "config/flows/submit", "config/providers/save", "config/flows/abort"):
                self.writes.append(command)
            responses = {
                "auth/me":{"role":"admin"},
                "players/all":[{"player_id":PAIR["ma_id"], "name":"Højttaler",
                                "protocols":[{"domain":"chromecast", "protocol_id":self.cast}]}],
                "streams/info":{"base_url":EXAMPLE["ma_origin"]},
                "config/providers":self.receivers,
                "config/providers/setup":{"type":"form", "step_id":"user", "flow_id":"test",
                                          "entries":[{"key": k} for k in self.fields]},
                "config/flows/submit":{"type":"finish", "result":{"instance_id":INSTANCE}},
                "config/flows/abort":None,
                "config/providers/save":None,
                "config/providers/get":{"status":"loaded", "name":"Biblo GO!",
                                        "values":{"allow_audio_analysis":{"value":False}}},
                "music/live_sources":[{"name":"Biblo GO!", "id":EXAMPLE["source"]}],
            }
            ws.send(json.dumps({"event":"notification"}))
            ws.send(json.dumps({"message_id":msg["message_id"], "result":responses[command]}))
        ws.on_message(respond)

    def serve(self, route):
        url = urlsplit(route.request.url)
        assert url.netloc == "local.invalid"
        if url.path == PANEL:
            return route.fulfill(content_type="text/html", body=PARENT)
        if url.path == "/favicon.ico":
            return route.abort()
        assert url.path.startswith(INGRESS)
        name = url.path[len(INGRESS):]
        if name == "identity":
            return route.fulfill(json={"username":"demo", "id":"user"})
        if name == "validate":
            settings.validate(route.request.post_data_json)
            return route.fulfill(json={"valid": True})
        if name == "status" and self.started:
            return route.fulfill(json={"ready": True})
        if self.started and name == "":
            return route.fulfill(content_type="text/html; charset=utf-8", body="<h1>Mine lån</h1>")
        assert name in ("", "setup.js", "setup.css")
        return route.fulfill(path=APP / (name or "setup.html"), headers=onboarding.HEADERS)

    def open(self, width=320):
        self.page = self.browser.new_page(viewport={"width":width,"height":740})
        self.addCleanup(self.page.close)
        self.page.on("pageerror", lambda err: self.errors.append(str(err)))
        self.page.set_default_timeout(4000)
        self.page.expose_function("ha", self.ha)
        self.page.route("**/*", self.serve)
        self.page.route_web_socket("**/*", self.on_socket)
        self.page.goto("https://local.invalid" + PANEL)
        self.ui = self.page.frame_locator("iframe")

    def fill(self):
        self.ui.locator("#library").fill("https://www.go.example.dk/side")
        self.ui.get_by_role("checkbox").check()

    def submit(self):
        self.ui.locator("#save").click()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def test_from_empty_to_player(self):
        self.open()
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
        self.assertEqual(self.writes, ["options","restart"])
        self.assertEqual(self.options["users"], ["demo","second"])
        self.assertEqual(self.options["speakers"], [PAIR])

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
        self.receivers = [{"name":"Other"}]
        self.open()
        expect(self.ui.locator("#status")).to_contain_text("allerede")
        self.assertFalse(self.writes)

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
