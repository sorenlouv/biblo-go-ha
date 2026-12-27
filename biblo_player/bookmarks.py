"""Private bookmarks for one GO! profile, keyed by catalogue work and edition."""

from contextlib import closing
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time

RETENTION = 90 * 86400


def _key(work_id, edition):
    if not isinstance(work_id, str) or not work_id.strip():
        raise ValueError
    if edition is not None and (not isinstance(edition, str) or not edition.strip()):
        raise ValueError
    # The file contains neither literal catalogue identifiers nor account details.
    return sha256(json.dumps([work_id, edition]).encode()).digest()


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
            return db.execute(sql, params).fetchone()

    def _read(self, work_id, edition, *, strict=False):
        try:
            if self.path.exists():
                row = self._query("SELECT position, duration, saved FROM bookmarks WHERE key = ?",
                                  _key(work_id, edition))
                if row and not (_valid(row[0], row[1]) and type(row[2]) in (int, float)
                                and math.isfinite(row[2])):
                    raise ValueError
                return row
        except (OSError, sqlite3.Error, ValueError):
            if strict:
                # Playback must distinguish a locked store from a first listen.
                raise OSError("Bookmark unavailable") from None
        return None

    def load(self, work_id, edition, *, strict=False):
        row = self._read(work_id, edition, strict=strict)
        return {"position": row[0], "duration": row[1]} if row else None

    def age(self, work_id, edition):
        row = self._read(work_id, edition)
        return max(0, time.time() - row[2]) if row else None

    def save(self, work_id, edition, point):
        if not isinstance(point, dict) or not _valid(point.get("position"), point.get("duration")):
            return False
        try:
            self._query("INSERT OR REPLACE INTO bookmarks (key, position, duration, saved) "
                        "VALUES (?, ?, ?, ?)",
                        _key(work_id, edition), point["position"], point["duration"], time.time())
            return True
        except (OSError, sqlite3.Error, ValueError, OverflowError):
            return False

    def clear(self, work_id, edition):
        try:
            key = _key(work_id, edition)
            if self.path.exists():
                self._query("DELETE FROM bookmarks WHERE key = ?", key)
            return True
        except (OSError, sqlite3.Error, ValueError):
            return False
