"""Odds and luck, inferred from the lifetime ledger. Spec 4.2, 4.3, 6.2.

SPEC.md 6.2 proposed learning the live odds by recording pulls from here on.
That was the hard way. The profile view already carries a complete retroactive
ledger, and it is exact:

    PurchasedEggs   {egg name: times opened}     -- 177 eggs, 3,384,014 opens
    PetHatchCount   {pet name: times obtained}

`sum(PurchasedEggs.values())` reconciles to the `Eggs Opened` statistic to the
unit, so these are trial counts, not estimates. Against the published per-egg
`pets` tables that is a ready-made audit with a sample no recorder could reach
in a year -- and it costs one public read.

**Two confounds decide whether a number here means anything.**

*Attribution.* Most pets drop from many eggs, so a raw hatch count cannot be
assigned to one egg's odds. Only pets reachable from exactly one opened egg are
used for inference. Everything else is reported separately rather than quietly
averaged. A pet whose hatch count exceeds its egg's trials proves a non-egg
source (fuse machine, gold/rainbow machine, trades, gifts) and is excluded.

*Luck.* This is the useful half. Observed rare rates run above stated because
luck multipliers apply at hatch time, and SPEC 4.3 noted the multipliers are
absent from the config entirely. The deviation is therefore not noise and not
(only) an FFlag -- it is a measurement of realised luck. Fitting one multiplier
per egg across its rare tiers recovers a number the API never publishes.

So a large ratio is read in that order: luck first, FFlag second. A pet flagged
in `oddsFFlags` whose ratio sits far off the luck fitted from its own egg's
other tiers is the real FFlag-override signal.
"""
import json
import math
from datetime import datetime, timezone

from . import bg_api, db, pubapi

MIN_TRIALS = 300


def _ledger(force=False):
    """(PurchasedEggs, PetHatchCount, fetchedAt) from our own public profile."""
    slug = pubapi.self_slug()
    if not slug:
        return {}, {}, None
    env = pubapi.views(slug, ["profile"], force=force).get("views", {}).get("profile") or {}
    if not env.get("available"):
        return {}, {}, None
    d = env.get("data") or {}
    return d.get("PurchasedEggs") or {}, d.get("PetHatchCount") or {}, env.get("fetchedAt")


def _eggs():
    return {e["configName"]: e for e in bg_api.collection("Eggs")}


def _wilson(k, n, z=1.96):
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    inner = max(p * (1 - p) / n + z * z / (4 * n * n), 0.0)
    m = z * math.sqrt(inner) / d
    return (max(0.0, c - m), min(1.0, c + m))


def audit(min_trials=MIN_TRIALS, force=False):
    """Observed vs stated for every uniquely-attributable pet we have data on."""
    purchased, hatched, fetched = _ledger(force=force)
    if not purchased:
        return {"ready": False,
                "note": "needs the `profile` public view enabled on this account"}
    eggs = _eggs()
    opened = {k: v for k, v in purchased.items() if v > 0}

    sources = {}
    for name, n in opened.items():
        e = eggs.get(name)
        if not e:
            continue
        for row in (e.get("configData") or {}).get("pets") or []:
            sources.setdefault(row[0], []).append((name, n, row[1]))

    rows, multi, nonegg = [], 0, []
    for pet, srcs in sources.items():
        if len(srcs) != 1:
            multi += 1
            continue
        egg, n, pct = srcs[0]
        k = hatched.get(pet, 0)
        if n < min_trials:
            continue
        if k > n:
            nonegg.append({"pet": pet, "egg": egg, "trials": n, "hatched": k})
            continue
        stated = pct / 100.0
        exp = stated * n
        sd = math.sqrt(max(n * stated * (1 - stated), 1e-12))
        lo, hi = _wilson(k, n)
        flag = ((eggs[egg].get("configData") or {}).get("oddsFFlags") or {}).get(pet)
        rows.append({
            "pet": pet, "egg": egg, "trials": n, "observed": k,
            "stated": stated, "expected": exp,
            "ratio": (k / n) / stated if stated > 0 else None,
            "z": (k - exp) / sd if sd > 0 else 0.0,
            "obs_lo": lo, "obs_hi": hi, "fflag": flag,
            "stated_one_in": (1 / stated) if stated else None,
            "obs_one_in": (n / k) if k else None,
        })
    rows.sort(key=lambda r: -abs(r["z"]))
    return {"ready": True, "fetched_at": fetched, "rows": rows,
            "eggs_opened": sum(opened.values()), "eggs_seen": len(opened),
            "multi_source_pets": multi, "non_egg_pets": nonegg,
            "min_trials": min_trials}


def luck(min_trials=MIN_TRIALS, force=False):
    """Fit one realised luck multiplier per egg from its non-common tiers.

    Luck lifts rare tiers and the common tier absorbs the difference, so the
    common is excluded from the fit -- it moves the wrong way. The estimator is
    total observed over total expected across the rare tiers, which is the
    maximum-likelihood ratio for pooled Poisson counts.
    """
    a = audit(min_trials=min_trials, force=force)
    if not a.get("ready"):
        return a
    by_egg = {}
    for r in a["rows"]:
        by_egg.setdefault(r["egg"], []).append(r)
    out = []
    for egg, rs in by_egg.items():
        # the common tier is whichever stated rate is largest
        rare = [r for r in rs if r["stated"] < 0.5]
        if not rare:
            continue
        obs = sum(r["observed"] for r in rare)
        exp = sum(r["expected"] for r in rare)
        if exp <= 0:
            continue
        mult = obs / exp
        # Poisson relative error on the observed count
        err = (1.0 / math.sqrt(obs)) if obs > 0 else None
        out.append({
            "egg": egg, "trials": rs[0]["trials"], "rare_tiers": len(rare),
            "observed": obs, "expected": exp, "luck": mult,
            "rel_err": err,
            "lo": mult * (1 - 1.96 * err) if err else None,
            "hi": mult * (1 + 1.96 * err) if err else None,
            "confident": obs >= 10,
        })
    out.sort(key=lambda r: -r["trials"])
    return {"ready": True, "fetched_at": a["fetched_at"], "eggs": out,
            "note": "luck>1 means rare tiers landed above the published rate"}


def fflag_suspects(force=False):
    """FFlag-controlled pets whose deviation luck alone does not explain.

    SPEC 4.2's warning was that a calculator printing the config number can be
    confidently wrong on exactly the pets that matter. This is the test for it:
    compare each flagged pet's ratio against the luck fitted from the *other*
    tiers of its own egg. Agreement means the config is live. Disagreement means
    the FastFlag has moved it.
    """
    a = audit(force=force)
    if not a.get("ready"):
        return a
    lk = {e["egg"]: e for e in (luck(force=False).get("eggs") or [])}
    out = []
    for r in a["rows"]:
        if not r["fflag"]:
            continue
        base = lk.get(r["egg"])
        expected_ratio = base["luck"] if base else None
        out.append({
            **r,
            "egg_luck": expected_ratio,
            "excess": (r["ratio"] / expected_ratio)
                      if (expected_ratio and r["ratio"] is not None) else None,
            "verdict": _verdict(r, expected_ratio),
        })
    out.sort(key=lambda r: -(r["trials"] or 0))
    return {"ready": True, "rows": out}


def _verdict(r, egg_luck):
    if r["observed"] == 0:
        need = 3.0 / r["stated"] if r["stated"] else None
        return ("no hits yet — need roughly %s opens for a 95%% read"
                % (f"{need:,.0f}" if need else "?"))
    if not egg_luck:
        return "no luck baseline for this egg"
    ex = r["ratio"] / egg_luck
    if ex > 2:
        return "running hot vs this egg's own luck — FastFlag likely raised it"
    if ex < 0.5:
        return "running cold vs this egg's own luck — FastFlag likely cut it"
    return "consistent with the published rate once luck is removed"


def cost(egg_name, pet_name=None, luck_mult=1.0):
    """Expected spend to hit a pet, at the egg's published price.

    Answers the only question that matters before committing currency: what
    does this actually cost, and does the balance cover it.
    """
    eggs = _eggs()
    e = eggs.get(egg_name)
    if not e:
        return {"error": f"no egg named {egg_name!r}"}
    cd = e.get("configData") or {}
    price = cd.get("overrideCost") or cd.get("price") or 0
    cur = cd.get("currency")
    rows = []
    for name, pct, *rest in [tuple(r) for r in (cd.get("pets") or [])]:
        p = (pct / 100.0) * (luck_mult if pct / 100.0 < 0.5 else 1.0)
        p = min(p, 1.0)
        rows.append({
            "pet": name, "stated_pct": pct, "effective_p": p,
            "one_in": (1 / p) if p else None,
            "expected_opens": (1 / p) if p else None,
            "expected_cost": (price / p) if p else None,
            "tag": rest[0] if rest else None,
            "fflag": (cd.get("oddsFFlags") or {}).get(name),
        })
    if pet_name:
        rows = [r for r in rows if r["pet"] == pet_name]
    return {"egg": egg_name, "price": price, "currency": cur,
            "luck_applied": luck_mult, "pets": rows}


def affordable(currency=None, luck_mult=1.0, force=False):
    """Every egg we can afford right now, with what the balance actually buys.

    Pairs the live currency balance from the profile view against each egg's
    price, because "you hold N of a currency" is only interesting next to "that
    is M opens, and the top pet needs K".
    """
    slug = pubapi.self_slug()
    env = (pubapi.views(slug, ["profile"], force=force).get("views", {})
           .get("profile") or {}) if slug else {}
    bal = {}
    if env.get("available"):
        for cid, blob in ((env.get("data") or {}).get("Currency") or {}).items():
            bal[cid] = blob.get("_am") if isinstance(blob, dict) else blob
    out = []
    for name, e in _eggs().items():
        cd = e.get("configData") or {}
        price = cd.get("overrideCost") or cd.get("price")
        cur = cd.get("currency")
        if not price or not cur:
            continue
        if currency and cur != currency:
            continue
        held = bal.get(cur)
        if not held:
            continue
        pets = cd.get("pets") or []
        top = min(pets, key=lambda r: r[1]) if pets else None
        p = (top[1] / 100.0 * luck_mult) if top else None
        out.append({
            "egg": name, "category": e.get("category"), "price": price,
            "currency": cur, "held": held, "opens_affordable": held // price,
            "top_pet": top[0] if top else None,
            "top_one_in": (1 / p) if p else None,
            "top_expected_cost": (price / p) if p else None,
            "covered": (held / (price / p)) if p else None,
        })
    out.sort(key=lambda r: -(r["opens_affordable"] or 0))
    return {"balances": bal, "eggs": out, "luck_applied": luck_mult}


def persist(force=False):
    a = audit(force=force)
    if not a.get("ready"):
        return a
    now = datetime.now(timezone.utc).isoformat()
    db.conn().executemany(
        "INSERT OR REPLACE INTO oddsfit(computed,egg,pet,trials,observed,stated,"
        "ratio,z,fflag) VALUES(?,?,?,?,?,?,?,?,?)",
        [(now, r["egg"], r["pet"], r["trials"], r["observed"], r["stated"],
          r["ratio"], r["z"], r["fflag"]) for r in a["rows"]])
    db.conn().commit()
    db.kv_set("oddsfit_at", now)
    return {"stored": len(a["rows"]), "at": now}


def status():
    return {"last_fit": db.kv_get("oddsfit_at"),
            "rows": db.one("SELECT COUNT(*) c FROM oddsfit")["c"]}
