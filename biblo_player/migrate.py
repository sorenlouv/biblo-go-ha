"""Carry a login over from version 2.0, which kept it in Firefox. Remove in the next version."""
from contextlib import closing
import shutil
import sqlite3

from aiohttp import CookieJar
from yarl import URL

from policy import HOME


def _waiting(home):
    return home / "login-2.0"


def run(home):
    """Keep the library's own cookie. Firefox keeps the number that GO! knows this device by."""
    old, site = _waiting(home) / "cookies.sqlite", URL(HOME)
    try:
        if not old.exists():
            if not (home / "profile/cookies.sqlite").exists():
                return
            # Firefox empties its own file as soon as it starts. Move that file
            # last, so that an interrupted move goes on at the next start.
            old.parent.mkdir(exist_ok=True)
            for file in sorted((home / "profile").glob("cookies.sqlite*"), reverse=True):
                file.replace(old.parent / file.name)
        if not (home / "library.json").exists():
            # Firefox may have been stopped in the middle of a write. Let SQLite finish it.
            with closing(sqlite3.connect(old)) as db:
                rows = db.execute("SELECT name, value, host, path FROM moz_cookies WHERE name LIKE 'SSESS%'").fetchall()
            jar = CookieJar(quote_cookie=False)
            for name, value, host, path in rows:
                # The library shares it with GO! through a common domain. The jar refuses any other domain.
                if host.startswith("."):
                    path += "; Domain=" + host
                elif host != site.host:
                    continue
                jar.update_cookies_from_headers([f"{name}={value}; Secure; HttpOnly; Path={path}"], site)
            if len(jar):
                jar.save(home / "library.tmp")
                (home / "library.tmp").replace(home / "library.json")
                print("GO! login kept from the previous version.")
    except Exception as error:
        print(f"GO! login could not be kept ({type(error).__name__}).")
        if (isinstance(error, OSError) or isinstance(error, sqlite3.OperationalError)
                and error.sqlite_errorcode != sqlite3.SQLITE_ERROR):
            return  # A full disk or a locked file can be a matter of time. Try again on the next start.
    forget(home)


def forget(home):
    """From now on Firefox gets the login only while it runs."""
    shutil.rmtree(_waiting(home), ignore_errors=True)
