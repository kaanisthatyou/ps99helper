"""7.4 - Discord webhooks, batched.

~30 requests/min per webhook. With 68 stuck events in one session, per-event
posting hits the limit immediately -- so everything except a hang or a rare drop
goes into a periodic digest. Everything is redacted on the way out (7.3).
"""
import json
import time
import urllib.error
import urllib.request

from . import config
from .redact import redact

IMMEDIATE = {"hang", "disconnect", "rare_drop"}
_queue = []
_last_flush = 0.0
_last_error = None


def enabled():
    return bool(config.settings()["discord_webhook"])


def post(content):
    global _last_error
    url = config.settings()["discord_webhook"]
    if not url:
        return {"skipped": "no webhook configured"}
    body = json.dumps({"content": redact(content)[:1900]}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "User-Agent": config.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            _last_error = None
            return {"ok": True, "status": r.status}
    except (urllib.error.URLError, OSError) as exc:
        _last_error = str(exc)[:200]
        return {"error": _last_error}


def queue_alert(alert):
    """Immediate for hangs and disconnects; everything else batches."""
    if alert["kind"] in IMMEDIATE:
        return post(f"**[{alert['level']}] {alert['kind']}** {alert['text']}")
    _queue.append(alert)
    return {"queued": len(_queue)}


def maybe_flush(force=False):
    global _last_flush
    if not enabled():
        return None
    period = config.settings()["discord_digest_minutes"] * 60
    if not force and (time.time() - _last_flush < period or not _queue):
        return None
    if not _queue:
        _last_flush = time.time()
        return None
    counts = {}
    for a in _queue:
        counts[a["kind"]] = counts.get(a["kind"], 0) + 1
    lines = [f"**PS99 digest** ({len(_queue)} events)"]
    lines += [f"- {k}: {n}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    _queue.clear()
    _last_flush = time.time()
    return post("\n".join(lines))


def status():
    return {"enabled": enabled(), "queued": len(_queue),
            "digest_minutes": config.settings()["discord_digest_minutes"],
            "last_error": _last_error}
