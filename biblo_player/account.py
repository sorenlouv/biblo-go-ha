"""The library account one profile is signed in to, also after a restart."""
import json
import time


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
            fresh = self.path.with_suffix(".tmp")
            fresh.write_text(json.dumps(login))
            fresh.replace(self.path)
        except OSError:
            print("GO! account name could not be saved.")

    def clear(self):
        self.path.unlink(missing_ok=True)

