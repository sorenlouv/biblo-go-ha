"""The library account one profile is signed in to, also after a restart."""
import json
import time

from policy import HOME

KEEP = 30 * 86400


class Account:
    def __init__(self, home):
        self.path = home / "account.json"

    def load(self):
        """Name and end of the latest confirmed login, either of them unknown. None for a guest."""
        try:
            login = json.loads(self.path.read_text())
            if login["expires"] is None or login["expires"] > time.time():
                return login
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def save(self, login):
        """Keep the known name when the library confirms a login without telling whose it is."""
        login = login or self.load() or {"name": None, "expires": None}
        try:
            fresh = self.path.with_suffix(".tmp")
            fresh.write_text(json.dumps(login))
            fresh.replace(self.path)
        except OSError:
            print("GO! account name could not be saved.")

    def clear(self):
        self.path.unlink(missing_ok=True)


async def lasting_cookies(context):
    """The library's login cookie ends with the browser. Leave the end to the library's own session instead."""
    return [{**cookie, "expires": time.time() + KEEP} for cookie in await context.cookies(HOME)
            if cookie["name"].startswith("SSESS")]
