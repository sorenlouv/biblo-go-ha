"""Offline checks for the dedicated browser's externally reachable interface."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
import policy


class PolicyTest(unittest.TestCase):
    def test_only_supervisor_may_assert_identity(self):
        for peer, user in [("127.0.0.1", "owner"), ("172.30.32.2", ""),
                           ("172.30.32.2", "other"), ("172.30.32.1", "owner")]:
            self.assertFalse(policy.authorized(peer, user, ["owner"]))
        self.assertTrue(policy.authorized("172.30.32.2", "owner", ["owner"]))

    def test_go_and_library_login(self):
        for url in [*policy.LINKS.values(), "https://login.bib.dk/", "https://www.example.dk/login"]:
            self.assertTrue(policy.allowed(url, True))
        for url in ["https://login.bib.dk.bad.org/", "https://login.bib.dk@other.net",
                    "https://example.net/", "https://www.go.example.dk:8094/"]:
            self.assertFalse(policy.allowed(url, True))
        self.assertTrue(policy.allowed("https://cdn.example.net/audio", False))

    def test_no_local_or_insecure_requests(self):
        for url in ["file:///etc/passwd", "data:text/html,test", "https://localhost/",
                    "https://192.0.2.10/", "https://[::1]/", "https://supervisor/core/api/",
                    "http://www.example.dk/", "https://homeassistant.local/", "https://[bad"]:
            for top in (True, False):
                self.assertFalse(policy.allowed(url, top))

    def test_controls(self):
        for data in [None, [], {"action": []}, {"action": "url"}, {"action": "eval"},
                     {"action": "click", "x": -1, "y": 2}, {"action": "scroll", "x": 1, "y": 2},
                     {"action": "text", "text": "a\n"}, {"action": "text", "text": "x"*257},
                     {"action": "key", "key": "Control+L"}, {"action": "key", "key": "F12"}]:
            self.assertFalse(policy.valid(data))
        for data in [{"action": "pause"}, {"action": "text", "text": "Bibliotek"},
                     {"action": "click", "x": 411, "y": 739}, {"action": "key", "key": "Enter"},
                     {"action": "scroll", "x": 200, "y": 20, "dy": -142}]:
            self.assertTrue(policy.valid(data))
