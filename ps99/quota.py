"""3.3 / 7.5 - the quota ledger.

48 fresh pulls per UTC day on standard, 96 on VIP, and the budget is *shared
with every other app touching the account, including the official site*. So the
meter has to be visible before anything spends a slot.

7.5's suggested policy: 4 scheduled snapshots (every 6h) + ~20 reserved for
recorder markers + headroom. createdAt (3.4) means sparse polling loses nothing.
"""
from datetime import datetime, timezone

from . import config, db

TIERS = {"standard": {"per_day": 48, "min_interval_min": 30},
         "vip": {"per_day": 96, "min_interval_min": 15}}

RESERVE_RECORDER = 20
RESERVE_SCHEDULED = 4


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def tier():
    return TIERS.get(config.settings()["quota_tier"], TIERS["standard"])


def state():
    day = _today()
    row = db.one("SELECT * FROM quota WHERE day=?", (day,)) or {"consumed": 0, "last_call": None}
    t = tier()
    used = row["consumed"]
    remaining = max(0, t["per_day"] - used)
    mins_since = None
    if row["last_call"]:
        try:
            last = datetime.fromisoformat(row["last_call"])
            mins_since = round((datetime.now(timezone.utc) - last).total_seconds() / 60, 1)
        except ValueError:
            pass
    return {
        "day": day, "tier": config.settings()["quota_tier"],
        "per_day": t["per_day"], "used": used, "remaining": remaining,
        "min_interval_min": t["min_interval_min"],
        "minutes_since_last": mins_since,
        "ready": mins_since is None or mins_since >= t["min_interval_min"],
        "budget": {"scheduled": RESERVE_SCHEDULED, "recorder": RESERVE_RECORDER,
                   "headroom": max(0, t["per_day"] - RESERVE_SCHEDULED - RESERVE_RECORDER)},
        "pct": round(used / t["per_day"] * 100) if t["per_day"] else 0,
    }


def spend(n=1):
    """Record consumption. Call this only when the API says a slot was actually
    consumed (`refresh.consumedThisCall`), not on every request -- several calls
    within minutes spend at most one slot."""
    day = _today()
    now = datetime.now(timezone.utc).isoformat()
    db.ex("INSERT INTO quota(day,consumed,last_call) VALUES(?,?,?)"
          " ON CONFLICT(day) DO UPDATE SET consumed=consumed+?, last_call=?",
          (day, n, now, n, now))
    return state()


def history(days=14):
    return db.q("SELECT * FROM quota ORDER BY day DESC LIMIT ?", (days,))
