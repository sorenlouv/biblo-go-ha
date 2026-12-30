"""Private bookmarks for one GO! profile, keyed by catalogue work and edition, and by ISBN."""

from contextlib import closing
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time

from catalogue import unlisted

RETENTION = 90 * 86400


def _keys(book):
    """Two names for the same recording. The catalogue can lose or move an edition, but never its ISBN."""
    names = [(book["id"], book["edition"])]
    if isbn := book.get("isbn"):
        names.append(unlisted(isbn))
    if not all(isinstance(part, str) and part.strip() for name in names for part in name):
        raise ValueError
    # The file contains neither literal catalogue identifiers nor account details.
    return list(dict.fromkeys(sha256(json.dumps(name).encode()).digest() for name in names))


def _valid(position, duration):
    return (type(position) in (int, float) and type(duration) in (int, float)
            and 0 <= position <= duration < math.inf and duration > 0)


class Bookmarks:
    """One short transaction per operation. A failed write keeps the last good point."""

    def __init__(self, path: Path):
        self.path = path

    def _query(self, sql, *params):
        # The app's private data directory already exists. Set the mode before
        # SQLite creates its journal, including when the process umask is lax.
        # Do not open and close a second descriptor on an existing SQLite
        # file. That can release another connection's process-wide locks.
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Invalid bookmark store")
            if stat.S_IMODE(info.st_mode) != 0o600:
                self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("""CREATE TABLE IF NOT EXISTS bookmarks (
                key BLOB PRIMARY KEY, position REAL NOT NULL, duration REAL NOT NULL,
                saved REAL NOT NULL) WITHOUT ROWID""")
            db.execute("DELETE FROM bookmarks WHERE saved <= ?", (time.time() - RETENTION,))
            return db.execute(sql, params).fetchall()

    def load(self, book, *, strict=False):
        try:
            if self.path.exists():
                keys = _keys(book)
                rows = self._query("SELECT position, duration, saved FROM bookmarks WHERE key IN "
                                   f"({', '.join('?' * len(keys))}) ORDER BY saved DESC LIMIT 1", *keys)
                for position, duration, saved in rows:
                    if not (_valid(position, duration) and type(saved) in (int, float) and math.isfinite(saved)):
                        raise ValueError
                    return {"position": position, "duration": duration} if position < duration else None
        except (OSError, sqlite3.Error, ValueError):
            if strict:
                # Playback must distinguish a locked store from a first listen.
                raise OSError("Bookmark unavailable") from None
        return None

    def save(self, book, point):
        if not isinstance(point, dict) or not _valid(point.get("position"), point.get("duration")):
            return False
        try:
            keys, place = _keys(book), (point["position"], point["duration"], time.time())
            self._query("INSERT OR REPLACE INTO bookmarks (key, position, duration, saved) "
                        f"VALUES {', '.join(['(?, ?, ?, ?)'] * len(keys))}", *(x for key in keys for x in (key, *place)))
            return True
        except (OSError, sqlite3.Error, ValueError, OverflowError):
            return False

    def clear(self, book):
        """Mark a recording as finished. An older place can have a name that the catalogue no longer gives."""
        try:
            *names, recording = _keys(book)
            if self.path.exists():
                self._query("INSERT OR REPLACE INTO bookmarks (key, position, duration, saved) VALUES (?, 1, 1, ?)",
                            recording, time.time())
                # Version 2.0 only looks for the first name, and does not know the mark.
                for name in names:
                    self._query("DELETE FROM bookmarks WHERE key = ?", name)
            return True
        except (OSError, sqlite3.Error, ValueError):
            return False
