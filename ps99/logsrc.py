"""Locating and tailing the Roblox client log.

2.1: retention is ~2 days / 10 files and Roblox deletes the rest, so the
archiver runs alongside the tailer or history is simply gone.
"""
import os
import time
from pathlib import Path

from . import config
from .parse import parse_filename


def log_dir() -> Path:
    return config.ROBLOX_LOGS


def player_logs():
    """Newest first. Studio logs and installer logs are ignored."""
    d = log_dir()
    if not d.exists():
        return []
    out = []
    for p in d.glob("*_last.log"):
        meta = parse_filename(p.name)
        if not meta or meta["type"] != "Player":
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({
            "path": str(p),
            "name": p.name,
            "version": meta["version"],
            "started": meta["started"].isoformat() if meta["started"] else None,
            "mtime": st.st_mtime,
            "size": st.st_size,
        })
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def active_log():
    """The log the running client is currently writing to (most recent mtime)."""
    logs = player_logs()
    return logs[0] if logs else None


class Tailer:
    """Follow one file, surviving rotation to a new session log.

    Roblox opens a fresh file per client launch, so 'the active log' changes
    under us; we re-resolve whenever a newer Player log appears.
    """

    def __init__(self, path=None, from_start=False):
        self.path = path
        self.fh = None
        self.inode = None
        self.pos = 0
        self.from_start = from_start
        self.session_id = None

    def _open(self, path):
        self.close()
        self.fh = open(path, "r", encoding="utf-8", errors="replace")
        self.path = path
        st = os.stat(path)
        self.inode = (st.st_dev, st.st_ino)
        self.pos = 0 if self.from_start else st.st_size
        self.fh.seek(self.pos)
        self.session_id = Path(path).name

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None

    def _rotate_check(self):
        newest = active_log()
        if not newest:
            return
        if self.path != newest["path"]:
            self.from_start = True     # a fresh session: read it whole
            self._open(newest["path"])

    def read(self):
        """Return whatever lines are available right now. Never blocks."""
        if self.fh is None:
            newest = active_log()
            if not newest:
                return []
            self._open(newest["path"])
        else:
            self._rotate_check()
        lines = []
        while True:
            chunk = self.fh.readline()
            if not chunk:
                break
            if chunk.endswith("\n"):
                lines.append(chunk.rstrip("\n"))
            else:
                # partial write: rewind and pick it up next pass
                self.fh.seek(self.fh.tell() - len(chunk.encode("utf-8", "replace")))
                break
        return lines


def read_all(path):
    return Path(path).read_text("utf-8", errors="replace").splitlines()


def wait_for_log(timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        a = active_log()
        if a:
            return a
        time.sleep(0.25)
    return None
