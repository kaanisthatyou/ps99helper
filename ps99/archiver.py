"""2.1 - archiving.

Roblox keeps ~2 days / 10 files and deletes the rest. Anything not copied out
is gone, so this runs quietly alongside the tailer. Archives are redacted on
write (7.3) -- there is no reason to keep a live accessCode on disk.
"""
import gzip
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import config, db
from .logsrc import player_logs
from .redact import redact_text


def archive_all(redact_output=None, skip_active=True):
    config.ensure_dirs()
    if redact_output is None:
        redact_output = config.settings()["redact_exports"]
    logs = player_logs()
    done = db.kv_get("archived", {})
    copied, skipped = [], 0
    for i, meta in enumerate(logs):
        if skip_active and i == 0:
            skipped += 1                # still being written to
            continue
        key = meta["name"]
        if done.get(key) == meta["size"]:
            skipped += 1
            continue
        dest = Path(config.ARCHIVE) / (key + ".gz")
        src = Path(meta["path"])
        try:
            if redact_output:
                text = redact_text(src.read_text("utf-8", errors="replace"))
                with gzip.open(dest, "wt", encoding="utf-8") as fh:
                    fh.write(text)
            else:
                with open(src, "rb") as fin, gzip.open(dest, "wb") as fout:
                    shutil.copyfileobj(fin, fout)
        except OSError as exc:
            continue
        done[key] = meta["size"]
        copied.append({"name": key, "bytes": dest.stat().st_size})
    db.kv_set("archived", done)
    db.kv_set("archived_at", datetime.now(timezone.utc).isoformat())
    return {"copied": copied, "skipped": skipped, "total_logs": len(logs),
            "redacted": redact_output}


def archive_status():
    arc = Path(config.ARCHIVE)
    files = sorted(arc.glob("*.log.gz")) if arc.exists() else []
    return {
        "archived_files": len(files),
        "archived_bytes": sum(f.stat().st_size for f in files),
        "last_run": db.kv_get("archived_at"),
        "live_logs": len(player_logs()),
        "dir": str(arc),
    }
