"""Outgoing addresses and ingress boundaries for the Biblo player."""

from urllib.parse import quote, urlsplit

from settings import GO_HOST, LIBRARY_HOST

HOME = "https://" + GO_HOST + "/"
WIDTH, HEIGHT = 412, 740
SITES = {GO_HOST, LIBRARY_HOST, "login.bib.dk", "adgangsplatformen.bib.dk"}
LOCAL = ("internal", "local", "localhost", "lan", "home", "arpa")
# Firefox asks this before every connection, also for a WebSocket. An address
# that allowed() refuses gets a proxy that isn't there. Unlike a filter in
# Playwright, it costs no round trip and leaves Firefox its cache.
WALL = "data:application/x-ns-proxy-autoconfig," + quote("""function FindProxyForURL(url, host) {
  return /^(https|wss):\\/\\/[^\\/:@]+(:443)?(\\/|$)/.test(url) && /\\.[a-z]+$/i.test(host)
    && !/\\.(%s)$/i.test(host) ? "DIRECT" : "PROXY 127.0.0.1:9";
}""" % "|".join(LOCAL))


def allowed(url, signing_in):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https" or parts.username is not None or parts.port not in (443, None):
            return False
    except ValueError:
        return False
    if signing_in:
        return host in SITES
    # The library uses multiple CDNs and audiobook hosts. No local addresses,
    # IP literals, Supervisor or single-label names such as Docker services.
    return "." in host and host.rsplit(".", 1)[1].isalpha() and not host.endswith(tuple("." + name for name in LOCAL))


def authorized(peer, user, users):
    # Supervisor strips other clients' X-Remote-User-* headers. Check peer before trusting them.
    return peer == "172.30.32.2" and bool(user) and user in users
