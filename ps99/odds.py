"""4.1 / 5.3 / 6.2 - odds explorer, expected cost, and live-odds inference.

Needs no auth and no vision, so it is buildable immediately (8).

4.2 is the reason this module is careful: eggs carry `oddsFFlags`, meaning the
top-tier odds are overridden at runtime by a server-side FastFlag. The config
number is a default, not necessarily what is live -- exactly on the pets that
matter most. Every entry that carries a flag is labelled as such, and 6.2's
Bayesian posterior over observed pulls is what actually tells you the live rate.
"""
import math

from . import bg_api, db

FIESTA_CATEGORY = "PinataFiesta"
MACHINE_CATEGORY = "Machine Eggs"
DEFAULT_EGG_COST = 300
DEFAULT_CURRENCY = "FiestaCoins"


def _egg_view(item, luck=1.0):
    cfg = item.get("configData", {})
    pets = cfg.get("pets", []) or []
    flags = cfg.get("oddsFFlags", {}) or {}
    raw = []
    for p in pets:
        name = p[0]
        pct = float(p[1])
        tag = p[2] if len(p) > 2 else None
        raw.append({"pet": name, "pct": pct, "tag": tag, "fflag": flags.get(name)})

    # Luck multiplies the rare entries; the common absorbs the remainder. This
    # is a model, not a published rule -- it is labelled as such in the UI.
    saturated = False
    if luck and luck != 1.0 and len(raw) > 1:
        common = max(raw, key=lambda r: r["pct"])
        rares = [r for r in raw if r is not common]
        boosted = sum(r["pct"] * luck for r in rares)
        if boosted >= 100.0:
            # Luck this high exceeds the pool: rescale to keep a distribution
            # rather than emitting nonsense. Flagged so the UI can say so.
            saturated = True
            for r in rares:
                r["pct_eff"] = r["pct"] * luck / boosted * 100.0
            common["pct_eff"] = 0.0
        else:
            for r in rares:
                r["pct_eff"] = r["pct"] * luck
            common["pct_eff"] = 100.0 - boosted
    else:
        for r in raw:
            r["pct_eff"] = r["pct"]

    cost = cfg.get("overrideCost", DEFAULT_EGG_COST)
    for r in raw:
        p = r["pct_eff"] / 100.0
        r["one_in"] = round(1 / p) if p > 0 else None
        r["expected_eggs"] = round(1 / p, 1) if p > 0 else None
        r["expected_cost"] = round(cost / p) if p > 0 else None
        r["eggs_for_50pct"] = _trials_for(p, 0.50)
        r["eggs_for_90pct"] = _trials_for(p, 0.90)
    raw.sort(key=lambda r: r["pct_eff"])
    return {
        "name": item.get("configName"),
        "display": cfg.get("name"),
        "category": item.get("category"),
        "currency": cfg.get("currency", DEFAULT_CURRENCY),
        "cost": cost,
        "rarity": (cfg.get("rarity") or {}).get("DisplayName"),
        "icon": cfg.get("icon"),
        "hash": item.get("hashShort"),
        "modified": item.get("dateModified"),
        "shiny_chance": cfg.get("shinyChance"),
        "gold_chance": cfg.get("goldChance"),
        "rainbow_chance": cfg.get("rainbowChance"),
        "has_fflag": bool(flags),
        "fflags": flags,
        "luck": luck,
        "luck_saturated": saturated,
        "pets": raw,
    }


def _trials_for(p, target):
    """How many eggs until P(at least one) >= target."""
    if p <= 0 or p >= 1:
        return None
    return int(math.ceil(math.log(1 - target) / math.log(1 - p)))


def _sort_key(name):
    """'Pinata Egg 10' after 'Pinata Egg 9'."""
    parts = name.rsplit(" ", 1)
    try:
        return (parts[0], int(parts[1]))
    except (IndexError, ValueError):
        return (name, 0)


def eggs(category=FIESTA_CATEGORY, luck=1.0, force=False):
    items = bg_api.collection("Eggs", force=force)
    sel = [i for i in items if i.get("category") == category]
    sel.sort(key=lambda i: _sort_key(i.get("configName", "")))
    return [_egg_view(i, luck) for i in sel]


def categories():
    items = bg_api.collection("Eggs")
    seen = {}
    for i in items:
        seen[i.get("category")] = seen.get(i.get("category"), 0) + 1
    return sorted(seen.items(), key=lambda kv: -kv[1])


def cost_calc(egg_name, pet_name, luck=1.0, confidence=0.90, budget_coins=None):
    """4.1 - at 300 coins/egg a 1-in-2,000,000 pet is 600,000,000 FiestaCoins."""
    for e in eggs(FIESTA_CATEGORY, luck) + eggs(MACHINE_CATEGORY, luck):
        if e["name"] != egg_name:
            continue
        for p in e["pets"]:
            if p["pet"] != pet_name:
                continue
            prob = p["pct_eff"] / 100.0
            n = _trials_for(prob, confidence)
            out = {
                "egg": egg_name, "pet": pet_name, "currency": e["currency"],
                "cost_per_egg": e["cost"], "stated_pct": p["pct"], "effective_pct": p["pct_eff"],
                "one_in": p["one_in"], "expected_eggs": p["expected_eggs"],
                "expected_cost": p["expected_cost"],
                "confidence": confidence, "eggs_for_confidence": n,
                "cost_for_confidence": n * e["cost"] if n else None,
                "fflag": p["fflag"],
                "warning": ("Top-tier odds for this pet are overridden at runtime by "
                            f"FastFlag {p['fflag']} -- the config value is a default, not "
                            "necessarily what is live (4.2). Use the inference tab.")
                if p["fflag"] else None,
            }
            if budget_coins:
                eggs_afford = int(budget_coins // e["cost"])
                out["budget_eggs"] = eggs_afford
                out["budget_hit_pct"] = round(
                    (1 - (1 - prob) ** eggs_afford) * 100, 4) if prob else 0.0
            return out
    return {"error": "egg or pet not found"}


# --- 6.2 FFlag odds inference ---------------------------------------------

def record_pull(egg, pet, count=1, source="manual"):
    from datetime import datetime, timezone
    db.ex("INSERT INTO pulls(created,egg,pet,count,source) VALUES(?,?,?,?,?)",
          (datetime.now(timezone.utc).isoformat(), egg, pet, count, source))


def _beta_ppf(a, b, q, lo=0.0, hi=1.0, iters=80):
    """Bisection on the regularised incomplete beta. Small a/b, plenty fast."""
    for _ in range(iters):
        mid = (lo + hi) / 2
        if _betainc(a, b, mid) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _betainc(a, b, x):
    """Regularised incomplete beta via its continued fraction.

    The CF only converges quickly on one side of (a+1)/(a+b+2), so swap to the
    complement first -- doing it after the fact recurses forever.
    """
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):
        return 1.0 - _betainc(b, a, 1 - x)
    lbeta = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    front = math.exp(math.log(x) * a + math.log(1 - x) * b - lbeta) / a
    f, c, d = 1.0, 1.0, 0.0
    for i in range(0, 200):
        m = i // 2
        if i == 0:
            num = 1.0
        elif i % 2 == 0:
            num = (m * (b - m) * x) / ((a + 2 * m - 1) * (a + 2 * m))
        else:
            num = -((a + m) * (a + b + m) * x) / ((a + 2 * m) * (a + 2 * m + 1))
        d = 1.0 + num * d
        if abs(d) < 1e-30:
            d = 1e-30
        d = 1.0 / d
        c = 1.0 + num / c
        if abs(c) < 1e-30:
            c = 1e-30
        f *= c * d
        if abs(1.0 - c * d) < 1e-10:
            break
    return min(1.0, max(0.0, front * (f - 1.0)))


def infer(egg_name=None):
    """Posterior over the live rate for every pet with observed pulls.

    Jeffreys prior Beta(0.5, 0.5); posterior Beta(0.5+k, 0.5+n-k). The stated
    rate is compared against the 95% credible interval -- that comparison is the
    only way an FFlag override becomes visible (4.2, 6.1).
    """
    rows = db.q("SELECT egg, pet, SUM(count) k FROM pulls GROUP BY egg, pet")
    totals = {}
    for r in rows:
        totals[r["egg"]] = totals.get(r["egg"], 0) + r["k"]
    by_egg = {e["name"]: e for e in eggs(FIESTA_CATEGORY) + eggs(MACHINE_CATEGORY)}
    out = []
    for r in rows:
        if egg_name and r["egg"] != egg_name:
            continue
        n = totals.get(r["egg"], 0)
        k = r["k"]
        egg = by_egg.get(r["egg"])
        stated = None
        fflag = None
        if egg:
            for p in egg["pets"]:
                if p["pet"] == r["pet"]:
                    stated, fflag = p["pct"], p["fflag"]
        a, b = 0.5 + k, 0.5 + max(0, n - k)
        mean = a / (a + b) * 100
        lo = _beta_ppf(a, b, 0.025) * 100
        hi = _beta_ppf(a, b, 0.975) * 100
        verdict = "insufficient data"
        if stated is not None and n >= 30:
            if stated < lo:
                verdict = "live rate looks HIGHER than config"
            elif stated > hi:
                verdict = "live rate looks LOWER than config"
            else:
                verdict = "consistent with config"
        out.append({
            "egg": r["egg"], "pet": r["pet"], "pulls": n, "hits": k,
            "stated_pct": stated, "posterior_pct": round(mean, 6),
            "ci95": [round(lo, 6), round(hi, 6)],
            "ratio": round(mean / stated, 2) if stated else None,
            "fflag": fflag, "verdict": verdict,
        })
    out.sort(key=lambda r: (-(r["pulls"] or 0), r["pet"]))
    return out


def pull_totals():
    return db.q("SELECT egg, SUM(count) n, COUNT(DISTINCT pet) pets"
                " FROM pulls GROUP BY egg ORDER BY n DESC")
