"""Asset images, cached on disk and served locally.

BIG Games publishes the artwork: every config item carries an `rbxassetid://N`
icon and `https://biggamesapi.io/image/N` renders it as a PNG. Roblox asset ids
are immutable, so a fetched image is cached forever -- the only reason to ever
re-fetch is a failure, and failures are cached briefly so a dead id does not
turn a 3,000-tile grid into 3,000 outbound requests per scroll.

The grid asks for hundreds of icons at once. Three rails keep that civil:
  - a bounded worker pool, so at most FETCHERS requests are ever in flight;
  - one in-flight fetch per asset id, however many tabs ask for it;
  - `loading="lazy"` on the client, so only visible tiles ever ask.
"""
import base64
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config

IMAGE_BASE = "https://biggamesapi.io/image"
FETCHERS = 6                 # concurrent outbound image fetches, hard cap
NEG_TTL = 15 * 60            # remember a failure this long before retrying
TIMEOUT = 20

_ASSET_RE = re.compile(r"(\d{4,})")

_sem = threading.BoundedSemaphore(FETCHERS)
_inflight = {}               # asset id -> Event, so N callers share one fetch
_inflight_lock = threading.Lock()
_negative = {}               # asset id -> unix time of last failure
_stats = {"hit": 0, "miss": 0, "fail": 0, "bytes": 0}

# 1x1 transparent PNG: what a missing icon renders as. Never a broken-image box.
BLANK = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def asset_id(value):
    """`rbxassetid://15201636161`, `15201636161`, or None -> a bare id string."""
    if value is None:
        return None
    m = _ASSET_RE.search(str(value))
    return m.group(1) if m else None


def _dir():
    d = Path(config.CACHE) / "img"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cached_path(aid):
    return _dir() / f"{aid}.png"


def _fetch(aid):
    req = urllib.request.Request(f"{IMAGE_BASE}/{aid}", headers={
        "User-Agent": config.USER_AGENT, "Accept": "image/png,image/*"})
    with _sem:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "")
            body = resp.read()
    if not ctype.startswith("image/") or len(body) < 64:
        raise ValueError(f"not an image ({ctype}, {len(body)}B)")
    return body


def get(aid_or_uri):
    """Bytes for one asset. Returns `(body, content_type, source)`.

    `source` is hit / miss / blank so the UI can show a real cache meter rather
    than claiming a hit rate nobody measured.
    """
    aid = asset_id(aid_or_uri)
    if not aid:
        return BLANK, "image/png", "blank"

    p = cached_path(aid)
    if p.exists() and p.stat().st_size > 0:
        _stats["hit"] += 1
        return p.read_bytes(), "image/png", "hit"

    last_fail = _negative.get(aid)
    if last_fail and time.time() - last_fail < NEG_TTL:
        return BLANK, "image/png", "blank"

    # One fetch per id: the second caller waits on the first rather than
    # duplicating it, which matters when a grid paints 200 tiles at once.
    with _inflight_lock:
        ev = _inflight.get(aid)
        mine = ev is None
        if mine:
            ev = _inflight[aid] = threading.Event()
    if not mine:
        ev.wait(TIMEOUT + 5)
        if p.exists() and p.stat().st_size > 0:
            _stats["hit"] += 1
            return p.read_bytes(), "image/png", "hit"
        return BLANK, "image/png", "blank"

    try:
        body = _fetch(aid)
        tmp = p.with_suffix(".part")
        tmp.write_bytes(body)
        tmp.replace(p)                       # never serve a half-written file
        _stats["miss"] += 1
        _stats["bytes"] += len(body)
        _negative.pop(aid, None)
        return body, "image/png", "miss"
    except (urllib.error.URLError, OSError, ValueError):
        _negative[aid] = time.time()
        _stats["fail"] += 1
        return BLANK, "image/png", "blank"
    finally:
        with _inflight_lock:
            _inflight.pop(aid, None)
        ev.set()


def warm(ids, budget_s=25):
    """Pre-fetch a list of ids until the budget runs out. Best effort."""
    ids = [a for a in (asset_id(i) for i in ids) if a]
    todo = [a for a in dict.fromkeys(ids) if not cached_path(a).exists()]
    end = time.time() + budget_s
    done = 0
    threads = []

    def work(chunk):
        nonlocal done
        for a in chunk:
            if time.time() > end:
                return
            _, _, src = get(a)
            if src == "miss":
                done += 1

    step = max(1, len(todo) // FETCHERS + 1)
    for i in range(0, len(todo), step):
        t = threading.Thread(target=work, args=(todo[i:i + step],), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=max(0.1, end - time.time()))
    return {"requested": len(ids), "missing": len(todo), "fetched": done,
            "cached": cache_state()["files"]}


def cache_state():
    d = _dir()
    files = list(d.glob("*.png"))
    return {"files": len(files),
            "mb": round(sum(f.stat().st_size for f in files) / 1e6, 1),
            **_stats}
