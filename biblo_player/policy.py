"""Input, navigation and ingress boundaries for the Biblo remote."""

from urllib.parse import urlsplit

from settings import GO_HOST, LIBRARY_HOST

HOME = "https://" + GO_HOST + "/"
LINKS = {"home": HOME, "loans": HOME + "user/profile"}
SITES = {GO_HOST, LIBRARY_HOST, "login.bib.dk", "adgangsplatformen.bib.dk"}
WIDTH, HEIGHT = 412, 740
KEYS = {"Enter", "Backspace", "Tab", "ArrowLeft", "ArrowRight", "ArrowDown", "ArrowUp",
        "Escape", "Delete"}


def allowed(url, top_level):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https" or parts.username is not None or parts.port not in (443, None):
            return False
    except ValueError:
        return False
    if top_level:
        return host in SITES
    # The library uses multiple CDNs and audiobook hosts. No local addresses,
    # IP literals, Supervisor or single-label names such as Docker services.
    return ("." in host and host.rsplit(".", 1)[1].isalpha()
            and not host.endswith((".internal", ".local", ".localhost", ".lan", ".home", ".arpa")))


def authorized(peer, user, users):
    # Supervisor strips other clients' X-Remote-User-* headers. Check peer before trusting them.
    return peer == "172.30.32.2" and bool(user) and user in users


def valid(data):
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        return False
    action = data["action"]
    if action in ("click", "scroll"):
        for key, limit in [("x", WIDTH), ("y", HEIGHT)]:
            if type(data.get(key)) not in (float, int) or not 0 <= data[key] < limit:
                return False
        return action == "click" or (type(data.get("dy")) in (float, int)
                                     and 0 < abs(data["dy"]) <= 2000)
    if action == "text":
        text = data.get("text")
        return isinstance(text, str) and 0 < len(text) <= 256 and text.isprintable()
    if action == "key":
        return isinstance(data.get("key"), str) and data["key"] in KEYS
    return action in LINKS or action in ("back", "reload", "pause")
