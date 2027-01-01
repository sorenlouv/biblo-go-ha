"""The library account one profile is signed in to, also after a restart."""
import json
import time


def _replace(path, data):
    """Never leave half a file, nor one that another user can read."""
    fresh = path.with_suffix(".tmp")
    try:
        fresh.touch(mode=0o600)
        fresh.write_text(json.dumps(data))
        fresh.replace(path)
    finally:
        fresh.unlink(missing_ok=True)


class Account:
    def __init__(self, home):
        self.path = home / "account.json"

    def load(self):
        """Name and end of the latest confirmed login, either of them unknown. None for a guest."""
        try:
            login = json.loads(self.path.read_text())
            name, expires = login["name"], login["expires"]
            if expires is None or expires > time.time():
                return {"name": name, "expires": expires}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def save(self, login):
        """Keep the known name when the library confirms a login without telling whose it is."""
        login = login or self.load() or {"name": None, "expires": None}
        try:
            _replace(self.path, login)
        except OSError:
            print("GO! account name could not be saved.")

    def clear(self):
        self.path.unlink(missing_ok=True)


class Credentials:
    """What the listener last signed in with. The app signs in again with it until they sign out.

    The library needs the ID and the PIN themselves, so they lie here as plain text.
    """

    def __init__(self, home):
        self.path = home / "credentials.json"

    def load(self):
        """Also the number of the library, when they last worked, and when it has refused them since. Or None."""
        try:
            saved = json.loads(self.path.read_text())
            user, pin, agency = (str(saved[name]) for name in ("user", "pin", "agency"))
            return dict(user=user, pin=pin, agency=agency, worked=float(saved["worked"]),
                        refused=float(saved["refused"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self, saved):
        """Replace what was remembered. Never go on with an older one, also if nothing follows it."""
        try:
            self.clear()
            if saved:
                _replace(self.path, saved)
        except OSError:
            print("GO! login could not be remembered.")

    def clear(self):
        for path in (self.path, self.path.with_suffix(".tmp")):
            path.unlink(missing_ok=True)
