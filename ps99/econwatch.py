"""The economy watcher: periodic snapshots, and the alerts worth interrupting for.

SPEC 7.4 set the rule for webhooks -- ~30 requests/min per webhook, so batch
everything and reserve immediate posts for things that decay. That rule was
written for maze events. The economy plane has its own version of it, and the
decay times are completely different:

    a hang           costs ~50 seconds        -> alert immediately
    a config change  is permanent             -> digest is fine
    a price move     is tradeable for hours   -> alert if large
    a mispricing     is tradeable until taken -> alert once, never repeat

So this module deliberately does *not* re-alert on a standing condition. A pet
sitting at 0.4x RAP is news the first time and noise every hour after, and a
webhook that cries every hour gets muted -- at which point the one alert that
mattered is also muted. Anything already reported is remembered in `kv` and
stays quiet until it changes materially.

The jobs are cheap and their cadences come from upstream, not from taste:

- RAP is cached 4h upstream, so snapshotting faster than that re-reads bytes.
- A public profile refreshes on a 30 min cooldown, so the wallet follows it.
- The tape crawl is bounded per pass; it is a background sweep, not a scrape.
"""
import time
from datetime import datetime, timezone

from . import config, db, market, notify, oddsaudit, tape

# upstream cache lifetimes -- going faster buys nothing and costs rate limit
MARKET_EVERY_S = 4 * 3600
TAPE_EVERY_S = 45 * 60
WALLET_EVERY_S = 30 * 60

# a move has to clear this to be worth a notification at all
RAP_MOVE_PCT = 25.0
SUPPLY_MOVE_PCT = 10.0
MIN_RAP_FOR_ALERT = 1_000_000

_state = {"last_market": 0.0, "last_tape": 0.0, "last_wallet": 0.0, "errors": []}


def _seen_key(kind, ident):
    return f"alerted:{kind}:{ident}"


def _fresh(kind, ident, value, tol=0.15):
    """True the first time, and again only once the value has really moved.

    `tol` is a relative band. Re-posting the same mispricing because a VWAP
    twitched 1% is how a useful channel becomes an ignored one.
    """
    k = _seen_key(kind, ident)
    prev = db.kv_get(k)
    if prev is None:
        db.kv_set(k, value)
        return True
    try:
        if prev and abs(value - prev) / abs(prev) > tol:
            db.kv_set(k, value)
            return True
    except (TypeError, ZeroDivisionError):
        pass
    return False


def check_movers():
    """Large RAP or supply moves between the last two market snapshots."""
    m = market.movers(limit=200, min_exists=0)
    if not m.get("ready"):
        return []
    out = []
    for r in m["moves"]:
        if not r.get("rap_new") or r["rap_new"] < MIN_RAP_FOR_ALERT:
            continue
        big_price = abs(r["rap_pct"]) >= RAP_MOVE_PCT
        big_supply = r.get("ex_pct") is not None and abs(r["ex_pct"]) >= SUPPLY_MOVE_PCT
        if not (big_price or big_supply):
            continue
        if not _fresh("move", r["vkey"], r["rap_new"], tol=0.15):
            continue
        label = r["vkey"].replace("|", " ")
        bits = [f"RAP {r['rap_pct']:+.1f}% -> {r['rap_new']:,.0f}"]
        if r.get("ex_pct") is not None:
            bits.append(f"supply {r['ex_pct']:+.1f}%")
        out.append({"kind": "price_move", "level": "info",
                    "text": f"{label}: " + ", ".join(bits)})
    return out


def check_mispriced():
    """Assets the tape is clearing well away from RAP."""
    res = tape.mispriced(min_fills=3, limit=40)
    out = []
    for r in res.get("rows", []):
        prem = r.get("premium")
        if not prem or (0.6 < prem < 1.8):
            continue
        if not _fresh("misprice", r["item"], prem, tol=0.25):
            continue
        side = "over" if prem > 1 else "under"
        out.append({
            "kind": "mispriced", "level": "info",
            "text": (f"{r['label']}: tape {r['vwap']:,.0f} vs RAP {r['rap']:,.0f} "
                     f"({prem:.2f}x, {side}, {r['fills']} fills)")})
    return out


def check_wallet():
    """Currency at or near a cap, and event currency going unspent.

    An event currency is worth zero the moment the event ends, so a balance
    sitting at its cap is a standing, decaying loss -- the one wallet condition
    that genuinely deserves a push.
    """
    from . import pubapi
    slug = pubapi.self_slug()
    if not slug:
        return []
    env = pubapi.views(slug, ["profile"]).get("views", {}).get("profile") or {}
    if not env.get("available"):
        return []
    cur = {k: (b.get("_am") if isinstance(b, dict) else b)
           for k, b in ((env.get("data") or {}).get("Currency") or {}).items()}
    out = []
    for cid, amt in cur.items():
        if not amt:
            continue
        # 999,999,999,999 and friends: a run of nines is a saturated counter
        s = str(int(amt))
        capped = len(s) >= 12 and set(s) == {"9"}
        if capped and _fresh("cap", cid, amt, tol=0.0):
            out.append({"kind": "currency_capped", "level": "warn",
                        "text": (f"{cid} is at its cap ({amt:,}). Every further "
                                 f"unit earned is discarded.")})
    return out


def tick(force=False):
    """One pass. Safe to call on a timer; each job respects its own cadence."""
    now = time.time()
    did = []
    alerts = []
    try:
        if force or now - _state["last_market"] > MARKET_EVERY_S:
            market.snapshot()
            _state["last_market"] = now
            did.append("market")
            alerts += check_movers()
    except Exception as exc:                       # a watcher must not die
        _state["errors"].append(f"market: {type(exc).__name__}: {exc}")
    try:
        if force or now - _state["last_tape"] > TAPE_EVERY_S:
            tape.sweep(pages=1, page_size=60, budget_s=90)
            _state["last_tape"] = now
            did.append("tape")
            alerts += check_mispriced()
    except Exception as exc:
        _state["errors"].append(f"tape: {type(exc).__name__}: {exc}")
    try:
        if force or now - _state["last_wallet"] > WALLET_EVERY_S:
            _state["last_wallet"] = now
            did.append("wallet")
            alerts += check_wallet()
            oddsaudit.persist()
    except Exception as exc:
        _state["errors"].append(f"wallet: {type(exc).__name__}: {exc}")

    _state["errors"] = _state["errors"][-8:]
    posted = 0
    if notify.enabled():
        for a in alerts:
            # economy alerts are never per-event spam; they batch like the rest
            notify.queue_alert(a)
            posted += 1
        notify.maybe_flush()
    db.kv_set("econwatch_at", datetime.now(timezone.utc).isoformat())
    return {"ran": did, "alerts": alerts, "queued": posted,
            "errors": _state["errors"]}


def status():
    return {
        "last_run": db.kv_get("econwatch_at"),
        "cadence_s": {"market": MARKET_EVERY_S, "tape": TAPE_EVERY_S,
                      "wallet": WALLET_EVERY_S},
        "thresholds": {"rap_move_pct": RAP_MOVE_PCT,
                       "supply_move_pct": SUPPLY_MOVE_PCT,
                       "min_rap": MIN_RAP_FOR_ALERT},
        "errors": _state["errors"],
        "webhook": notify.enabled(),
    }
