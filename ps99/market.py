"""The economy plane: /api/rap and /api/exists — public, no auth, no quota.

SPEC.md section 3.1 listed only `/collections` and `/collection/<name>` as free,
and reached `rap`/`exists` solely as enrichment on an OAuth inventory. Both are
whole endpoints in their own right, covering every item in the game:

    /api/rap     ~14,000 rows   recent average price, per variant
    /api/exists  ~17,500 rows   how many exist, per variant

Variants are carried in `configData` and matter enormously: `pt` 1 golden /
2 rainbow, `sh` shiny, `tn` tier for enchants and potions. A rainbow of a pet is
a different asset from the plain one, with its own price and its own supply.

**What is actually ours here.** The levels are public — anyone can read them, so
knowing "Titanic Hippomelon has a RAP of 662 billion" is worth nothing on its
own. Two things are not public:

- **History.** Upstream serves a 4-hour cache and publishes no time series at
  all. If we do not store snapshots, nobody has them. Price *moves* — and the
  supply moves underneath them — are the only tradeable signal, and they exist
  only in our own `market` table.
- **The ratio.** RAP against `exists` is a scarcity-adjusted price. Items whose
  supply is climbing while RAP holds are being inflated; items whose supply is
  flat while RAP climbs are being cornered.

Cost of a full refresh: 2 requests, ~2.5 MB. Upstream caches RAP for 4 hours, so
anything faster than that is wasted bandwidth against an unchanged payload.
"""
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config, db

# legacy/README.md: "Data from the API is cached for 60 seconds, except for
# Recent Average Price (RAP) data, which is cached for 4 hours."
RAP_TTL = 4 * 3600
EXISTS_TTL = 3600

LEGACY_BASE = "https://ps99.biggamesapi.io/api"


def _get(url, timeout=90):
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT, "Accept": "application/json"})
    from .pubapi import _throttle          # one shared IP budget
    _throttle()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cached(name, url, ttl, force=False):
    config.ensure_dirs()
    path = Path(config.CACHE) / f"{name}.json"
    if not force and path.exists() and time.time() - path.stat().st_mtime < ttl:
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            pass
    data = _get(url).get("data", [])
    path.write_text(json.dumps(data), "utf-8")
    return data


def rap(force=False):
    return _cached("market_rap", f"{LEGACY_BASE}/rap", RAP_TTL, force)


def exists(force=False):
    return _cached("market_exists", f"{LEGACY_BASE}/exists", EXISTS_TTL, force)


# --- canonical variant key --------------------------------------------------

def vkey(name, pt=0, sh=0, tn=None):
    """One stable string per tradeable asset.

    Golden/rainbow/shiny/tier are separate assets with separate prices, so the
    key has to carry them or a rainbow's value silently lands on the plain pet.
    """
    parts = [str(name)]
    if pt:
        parts.append({1: "golden", 2: "rainbow"}.get(int(pt), f"pt{pt}"))
    if sh:
        parts.append("shiny")
    if tn is not None:
        parts.append(f"t{tn}")
    return "|".join(parts)


def _key_of(row):
    cd = row.get("configData") or {}
    return vkey(cd.get("id"), cd.get("pt") or 0, cd.get("sh") or 0, cd.get("tn"))


def index(force=False):
    """`{vkey: {name, category, pt, sh, tn, rap, exists}}` over the whole game."""
    out = {}
    for r in rap(force):
        cd = r.get("configData") or {}
        k = _key_of(r)
        out.setdefault(k, {"name": cd.get("id"), "category": r.get("category"),
                           "pt": cd.get("pt") or 0, "sh": cd.get("sh") or 0,
                           "tn": cd.get("tn"), "rap": None, "exists": None})
        out[k]["rap"] = r.get("value")
    for r in exists(force):
        cd = r.get("configData") or {}
        k = _key_of(r)
        out.setdefault(k, {"name": cd.get("id"), "category": r.get("category"),
                           "pt": cd.get("pt") or 0, "sh": cd.get("sh") or 0,
                           "tn": cd.get("tn"), "rap": None, "exists": None})
        out[k]["exists"] = r.get("value")
    return out


# --- snapshots: the part that is ours --------------------------------------

def snapshot(force=True):
    """Store one dated row per asset. This table is the whole moat."""
    idx = index(force=force)
    taken = datetime.now(timezone.utc).isoformat()
    rows = [(taken, k, v["category"], v["name"], v["pt"], v["sh"], v["tn"],
             v["rap"], v["exists"]) for k, v in idx.items()]
    c = db.conn()
    c.executemany(
        "INSERT OR REPLACE INTO market(taken,vkey,category,name,pt,sh,tn,rap,exists_n)"
        " VALUES(?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    db.kv_set("market_snapshot_at", taken)
    return {"taken": taken, "assets": len(rows),
            "snapshots": db.one("SELECT COUNT(DISTINCT taken) c FROM market")["c"]}


def snapshots():
    return [r["taken"] for r in db.q(
        "SELECT DISTINCT taken FROM market ORDER BY taken DESC")]


def movers(limit=40, min_exists=0, category=None):
    """Biggest RAP and supply moves between the two most recent snapshots.

    Needs two snapshots to say anything; with one it reports that honestly
    rather than inventing a baseline.
    """
    snaps = snapshots()
    if len(snaps) < 2:
        return {"ready": False, "snapshots": len(snaps),
                "note": "two snapshots are needed before anything has moved"}
    new, old = snaps[0], snaps[1]
    args = [new, old]
    extra = ""
    if category:
        extra += " AND a.category=?"
        args.append(category)
    if min_exists:
        extra += " AND a.exists_n>=?"
        args.append(min_exists)
    rows = db.q(
        "SELECT a.vkey, a.name, a.category, a.pt, a.sh, a.tn,"
        "       a.rap rap_new, b.rap rap_old,"
        "       a.exists_n ex_new, b.exists_n ex_old"
        " FROM market a JOIN market b ON a.vkey=b.vkey"
        " WHERE a.taken=? AND b.taken=? AND a.rap IS NOT NULL AND b.rap IS NOT NULL"
        "   AND b.rap>0" + extra, tuple(args))
    for r in rows:
        r["rap_pct"] = 100.0 * (r["rap_new"] - r["rap_old"]) / r["rap_old"]
        if r["ex_old"]:
            r["ex_pct"] = 100.0 * ((r["ex_new"] or 0) - r["ex_old"]) / r["ex_old"]
        else:
            r["ex_pct"] = None
    rows.sort(key=lambda r: -abs(r["rap_pct"]))
    return {"ready": True, "from": old, "to": new, "moves": rows[:limit]}


# --- scarcity ---------------------------------------------------------------

def scarcity(limit=50, category="Pet", min_rap=1_000_000):
    """RAP per unit of supply, and the assets where the two disagree.

    A high RAP on a large supply is a liquid, fairly-priced asset. A high RAP on
    a tiny supply is thin -- the number is real but you cannot sell at it. The
    ratio separates the two, which a bare RAP table cannot.
    """
    idx = index()
    rows = []
    for k, v in idx.items():
        if category and v["category"] != category:
            continue
        r, e = v.get("rap"), v.get("exists")
        if not r or r < min_rap or not e:
            continue
        rows.append({**v, "vkey": k, "rap_per_exist": r / e, "supply": e})
    rows.sort(key=lambda r: -r["rap_per_exist"])
    return rows[:limit]


def value(name, pt=0, sh=0, tn=None, count=1):
    """Value one holding at RAP. Returns None when the asset has no RAP."""
    v = index().get(vkey(name, pt, sh, tn))
    if not v or v.get("rap") is None:
        return None
    return v["rap"] * count


def value_items(items):
    """Total an enriched inventory `items[]` (public or OAuth -- same shape).

    The API already enriches each row with `rap`, so this trusts that field and
    only falls back to the index for rows it omitted.
    """
    idx = index()
    total = 0.0
    priced = unpriced = 0
    breakdown = []
    for it in items or []:
        cnt = it.get("count") or 1
        r = it.get("rap")
        if r is None:
            raw = it.get("rawData") or {}
            v = idx.get(vkey(it.get("id"), raw.get("pt") or 0,
                             raw.get("sh") or 0, raw.get("tn")))
            r = (v or {}).get("rap")
        if r is None:
            unpriced += 1
            continue
        priced += 1
        total += r * cnt
        breakdown.append({"name": it.get("displayName") or it.get("id"),
                          "count": cnt, "rap": r, "value": r * cnt,
                          "exists": it.get("exists")})
    breakdown.sort(key=lambda b: -b["value"])
    return {"total": total, "priced": priced, "unpriced": unpriced,
            "top": breakdown[:40]}


def status():
    return {
        "last_snapshot": db.kv_get("market_snapshot_at"),
        "snapshots": db.one("SELECT COUNT(DISTINCT taken) c FROM market")["c"],
        "assets": db.one("SELECT COUNT(DISTINCT vkey) c FROM market")["c"],
        "rap_cache_h": _age("market_rap"),
        "exists_cache_h": _age("market_exists"),
    }


def _age(name):
    p = Path(config.CACHE) / f"{name}.json"
    return round((time.time() - p.stat().st_mtime) / 3600, 2) if p.exists() else None
