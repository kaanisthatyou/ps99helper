"""The public player plane: /v1/players/* — no auth, no token, no OAuth app.

This is the single largest correction to SPEC.md section 3. The spec treated
`/v1/account/*` (OAuth) as the only way to reach inventory, profile, trades,
booth, mail and itemIndex, and marked five features blocked on registering a
developer app. They are not blocked. The same seven views are served
unauthenticated at `/v1/players/:slug` for any player who has toggled them on
from the in-game dashboard -- including us.

Two facts make this strictly better than OAuth for a personal tool:

- **A public read refreshes itself.** Since 2026-07-27, a read of a view whose
  snapshot is older than the player's cooldown (30 min standard / 15 min VIP)
  pulls fresh data from Roblox inline. We do not need to hold a token, and we
  never see a 401 -- an exhausted quota silently serves the last snapshot
  instead of erroring.
- **It reaches other players.** OAuth only ever sees our own account. This sees
  every opted-in player, which is what makes the price tape in `tape.py` and the
  scarcity work in `market.py` possible at all.

What OAuth still buys: quota *visibility* (`refresh` object + `X-RateLimit-*`
headers, which public reads omit) and reading our own views without making them
public. Neither is worth blocking five features on.

Budget: 100 requests/minute per IP across every public endpoint, shared with
`market.py` and `tape.py`. `_throttle` enforces it process-wide.
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, db

BASE = "https://ps99.biggamesapi.io/v1"

VIEWS = ["profile", "inventory", "extendedProfile", "itemIndex", "trades", "booth", "mail"]

# overview.md: "Stay under 100 requests per minute per IP." We aim at 75 to
# leave room for the collections poller, which shares the same IP budget.
RATE_PER_MIN = 75

# players.md: the snapshot behind a public view only re-pulls on the player's
# cooldown, so asking again inside it returns byte-identical data. Caching to
# this window costs us nothing and keeps us far under the rate limit.
COOLDOWN_S = 30 * 60

_lock = threading.Lock()
_calls = []
_last_error = None


def _throttle():
    """Process-wide sliding window. Blocks rather than dropping the call."""
    while True:
        with _lock:
            now = time.time()
            _calls[:] = [t for t in _calls if now - t < 60]
            if len(_calls) < RATE_PER_MIN:
                _calls.append(now)
                return
            wait = 60 - (now - _calls[0]) + 0.05
        time.sleep(max(wait, 0.05))


def _get(path, params=None, timeout=60):
    global _last_error
    url = f"{BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT,
        "Accept": "application/json",
    })
    _throttle()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        _last_error = None
    except urllib.error.HTTPError as exc:
        # 404 is a real answer here ("no such player, or all views private"),
        # not a failure -- players.md is explicit that the two are
        # indistinguishable by design.
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            body = {"status": "error", "error": {"code": f"http_{exc.code}"}}
        if exc.code >= 500 or exc.code == 429:
            _last_error = f"HTTP {exc.code} on {path}"
        return body
    except (urllib.error.URLError, OSError, ValueError) as exc:
        _last_error = str(exc)[:200]
        return {"status": "error", "error": {"code": "transport", "message": _last_error}}
    return body


def _unwrap(body):
    if body.get("status") == "ok":
        return body.get("data")
    return None


# --- identity ---------------------------------------------------------------

def self_slug():
    """Our own slug. Explicit setting wins; otherwise the log knows.

    The client log carries `userid:<id>` on the join report and
    `Players.<name>.` on every UI path, so the account identifies itself
    without the user typing anything.
    """
    s = config.settings().get("public_slug") or ""
    if s:
        return s
    cached = db.kv_get("self_slug")
    if cached:
        return cached
    found = _slug_from_logs()
    if found:
        db.kv_set("self_slug", found)
    return found


def _slug_from_logs():
    import re
    logs = config.ROBLOX_LOGS
    if not logs.exists():
        return None
    files = sorted(logs.glob("*_last.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    uid = re.compile(r"userid:(\d+)")
    for f in files[:6]:
        try:
            text = f.read_text("utf-8", errors="replace")
        except OSError:
            continue
        m = uid.search(text)
        if m:
            return m.group(1)
    return None


# --- reads ------------------------------------------------------------------

def account(slug):
    """Account summary + the sparse publicViews map. One cheap call."""
    d = _unwrap(_get(f"/players/{urllib.parse.quote(str(slug))}"))
    return (d or {}).get("account")


def views(slug, include=("profile",), max_age=COOLDOWN_S, force=False):
    """Fetch views for a slug, disk-cached to the refresh cooldown.

    Returns `{view: envelope}` where an envelope is
    `{available, data, isStale, fetchedAt}` or `{available: false, reason}`.
    """
    slug = str(slug)
    keys = ",".join(include) if not isinstance(include, str) else include
    config.ensure_dirs()
    safe = "".join(c if c.isalnum() else "_" for c in slug)[:48]
    tag = "all" if keys == "*" else "_".join(sorted(keys.split(",")))[:60]
    path = Path(config.CACHE) / f"player_{safe}_{tag}.json"
    if not force and path.exists() and time.time() - path.stat().st_mtime < max_age:
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            pass
    d = _unwrap(_get(f"/players/{urllib.parse.quote(slug)}", {"include": keys}))
    if d is None:
        return {}
    out = {"account": d.get("account", {}), "views": d.get("views", {})}
    try:
        path.write_text(json.dumps(out), "utf-8")
    except OSError:
        pass
    return out


def view(slug, name, **kw):
    """One view's `data`, or None when it is private / absent."""
    env = views(slug, [name], **kw).get("views", {}).get(name) or {}
    return env.get("data") if env.get("available") else None


def me(include=("profile", "inventory"), **kw):
    slug = self_slug()
    if not slug:
        return {}
    return views(slug, include, **kw)


def search(qtext, limit=12):
    d = _unwrap(_get("/players/search", {"q": qtext, "limit": limit})) or {}
    return d.get("results", [])


def featured(limit=25):
    d = _unwrap(_get("/players/featured", {"limit": limit})) or {}
    return d.get("results", [])


def directory(page=1, page_size=200, sort="recent", order="desc"):
    """The full opted-in player list. All four params are mandatory upstream."""
    return _unwrap(_get("/players", {
        "page": page, "pageSize": page_size, "sort": sort, "sortOrder": order})) or []


def total_players():
    return _unwrap(_get("/players/total")) or 0


# --- leagues and clans: the competitive plane ------------------------------

def leagues(page=1, page_size=25, sort="Points", order="desc", search_name=None):
    p = {"page": page, "pageSize": page_size, "sort": sort, "sortOrder": order}
    if search_name:
        p["search"] = search_name
    return _unwrap(_get("/leagues", p)) or {}


def league(name):
    return _unwrap(_get(f"/leagues/{urllib.parse.quote(str(name))}"))


def league_player(uid):
    return _unwrap(_get(f"/leagues/players/{urllib.parse.quote(str(uid))}"))


def clan_player(uid):
    return _unwrap(_get(f"/clans/players/{urllib.parse.quote(str(uid))}"))


def status():
    return {
        "slug": self_slug(),
        "base": BASE,
        "rate_per_min": RATE_PER_MIN,
        "calls_last_min": len([t for t in _calls if time.time() - t < 60]),
        "last_error": _last_error,
    }


def self_report():
    """What our own account currently exposes, and what that unlocks.

    The dashboard needs to tell the user which toggle to flip, in plain terms:
    every public view is one whole feature turned on with no OAuth app.
    """
    slug = self_slug()
    if not slug:
        return {"slug": None, "error": "no account id found in the client logs yet"}
    acct = account(slug) or {}
    have = acct.get("publicViews") or {}
    unlocks = {
        "profile": "event points, currencies, Statistics, Mastery, the egg ledger",
        "inventory": "gain tracker, net worth, loadout, damage inputs",
        "itemIndex": "per-variant encounter counts",
        "trades": "your own trade history, valued",
        "booth": "booth analytics — what sells, how fast",
        "mail": "gift/mail log",
        "extendedProfile": "gamepasses, products, Robux spent",
    }
    return {
        "slug": slug,
        "username": acct.get("username"),
        "public": {k: bool(have.get(k)) for k in VIEWS},
        "missing": [k for k in VIEWS if not have.get(k)],
        "unlocks": unlocks,
    }
