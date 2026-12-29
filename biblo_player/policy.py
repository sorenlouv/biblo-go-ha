"""Navigation and ingress boundaries for the Biblo player."""

from urllib.parse import urlsplit

from settings import GO_HOST, LIBRARY_HOST

HOME = "https://" + GO_HOST + "/"
PROFILE_URL = HOME + "user/profile"
SITES = {GO_HOST, LIBRARY_HOST, "login.bib.dk", "adgangsplatformen.bib.dk"}
WIDTH, HEIGHT = 412, 740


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
