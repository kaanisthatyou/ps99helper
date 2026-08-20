"""5.2 - the log recorder.

Not start/stop. You cannot press record before a 1-in-2,000,000 drop, so the
buffer is always on and the hotkey saves the window that already happened.

Explicit start/stop still exists for deliberate experiments.
"""
import json
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from . import config, db
from .redact import redact_lines


_ISO_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _now():
    return datetime.now(timezone.utc)


class RingBuffer:
    """~10 minutes of raw lines, held in memory only."""

    def __init__(self, minutes=None):
        self.minutes = minutes or config.settings()["ring_minutes"]
        # 6,977 lines over 6.8h is ~17 lines/min; 20k slots is a wide margin
        self.buf = deque(maxlen=20000)
        self.explicit = None      # explicit start/stop capture
        self._last_iso = None

    def push(self, raw, iso=None):
        # Stamp from the line's own clock, not ours: a backfilled session would
        # otherwise look like it all arrived in the last second, and every mark
        # would save the whole file instead of a window.
        if iso is None:
            head = raw[:24]
            if len(head) == 24 and head[4] == "-" and head[10] == "T" and head.endswith("Z"):
                iso = head
                self._last_iso = head
            else:
                # Untimestamped lines (banners, continuations) inherit the
                # previous line's clock, so a window cannot drag them in.
                iso = self._last_iso or _now().strftime(_ISO_FMT)
        item = (iso, raw)
        self.buf.append(item)
        if self.explicit is not None:
            self.explicit.append(item)

    def window(self, minutes=None):
        """The trailing N minutes, by the log's own wall clock where possible."""
        mins = minutes or self.minutes
        cutoff = _now().timestamp() - mins * 60
        out = []
        for iso, raw in self.buf:
            try:
                ts = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S.%fZ") \
                    .replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                ts = None
            if ts is None or ts >= cutoff:
                out.append(raw)
        return out

    def start_explicit(self):
        self.explicit = []

    def stop_explicit(self):
        lines = [r for _, r in (self.explicit or [])]
        self.explicit = None
        return lines


def save_mark(ring: RingBuffer, note="", minutes=None, redact_output=None,
              quota_used=0, extra=None):
    """Retroactively save the window around the marker.

    Stream 1 (log window) is free. Stream 3 (inventory before/after) costs a
    quota slot each and is opt-in per recording -- that accounting is passed in
    by the caller so this stays pure.
    """
    config.ensure_dirs()
    lines = ring.window(minutes)
    if redact_output is None:
        redact_output = config.settings()["redact_exports"]
    if redact_output:
        lines = redact_lines(lines)
    stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    slug = "".join(c for c in note if c.isalnum() or c in "-_ ")[:40].strip().replace(" ", "-")
    name = f"mark_{stamp}{('_' + slug) if slug else ''}.log"
    path = Path(config.RECORDINGS) / name
    header = [
        f"# ps99helper mark {stamp}",
        f"# note: {note}",
        f"# window: {minutes or ring.minutes} min, {len(lines)} lines",
        f"# redacted: {redact_output}",
    ]
    if extra:
        header.append("# extra: " + json.dumps(extra))
    path.write_text("\n".join(header + lines), "utf-8")
    db.ex("INSERT INTO marks(created,note,path,lines,quota_used) VALUES(?,?,?,?,?)",
          (_now().isoformat(), note, str(path), len(lines), quota_used))
    return {"path": str(path), "lines": len(lines), "note": note,
            "redacted": redact_output, "quota_used": quota_used}


def save_explicit(ring: RingBuffer, note="", redact_output=None):
    lines = ring.stop_explicit()
    if redact_output is None:
        redact_output = config.settings()["redact_exports"]
    if redact_output:
        lines = redact_lines(lines)
    stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    path = Path(config.RECORDINGS) / f"capture_{stamp}.log"
    config.ensure_dirs()
    path.write_text("\n".join([f"# ps99helper capture {stamp}", f"# note: {note}"] + lines), "utf-8")
    db.ex("INSERT INTO marks(created,note,path,lines,quota_used) VALUES(?,?,?,?,?)",
          (_now().isoformat(), note or "explicit capture", str(path), len(lines), 0))
    return {"path": str(path), "lines": len(lines)}


def marks(limit=50):
    return db.q("SELECT * FROM marks ORDER BY id DESC LIMIT ?", (limit,))


def wipe_session():
    """The session buffer wipes freely. The shape catalog does not (5.2)."""
    db.ex("DELETE FROM events")
    db.ex("DELETE FROM runs")
    return True
