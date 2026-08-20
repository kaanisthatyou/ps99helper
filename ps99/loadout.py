"""4.7 / 4.8 / 5.4 / 5.9 - modifiers, diminishing returns, and boost timers.

The API publishes every multiplier and withholds the endgame base (4.7). That
asymmetry means damage is a calibration problem, not a lookup -- but everything
*except* the base is exact and available with no auth at all, which is what this
module serves.

Two results here are actionable before a single pixel is read:
  - Criticals' DiminishPowerThreshold (27.2) sits below its own tier-10 power
    (29): one maxed Criticals is already past the soft cap.
  - Several enchants have threshold == power, so a second copy is pure waste.
"""
from datetime import datetime, timedelta, timezone

from . import bg_api

DAMAGE_ENCHANTS = [
    "Enchant | Strong Pets", "Enchant | Tap Power", "Enchant | Criticals",
    "Enchant | Exotic Pet", "Enchant | Shiny Supercharge", "Enchant | Swift Taps",
    "Enchant | Tap Teamwork", "Enchant | Chest Breaker", "Enchant | Mega Chest Breaker",
    "Enchant | Pinata Basher",
]


def _short(name):
    return name.split(" | ", 1)[-1]


def enchants(only_damage=False):
    out = []
    for it in bg_api.collection("Enchants"):
        name = it["configName"]
        if only_damage and name not in DAMAGE_ENCHANTS:
            continue
        cfg = it["configData"]
        tiers = cfg.get("Tiers", []) or []
        ladder = [t.get("Power") for t in tiers]
        thr = cfg.get("DiminishPowerThreshold")
        maxp = max([p for p in ladder if p is not None], default=None)
        stack_before_cap = None
        if thr and maxp:
            stack_before_cap = thr / maxp
        out.append({
            "name": name, "short": _short(name),
            "tiers": len(tiers), "ladder": ladder,
            "max_power": maxp, "threshold": thr,
            "icon": cfg.get("PageIcon"),
            "desc": (tiers[0].get("Desc") if tiers else None),
            # the two observations from 4.7, computed rather than asserted
            "self_capped": bool(thr and maxp and maxp >= thr),
            "second_copy_wasted": bool(thr and maxp and abs(thr - maxp) < 1e-9),
            "copies_before_cap": round(stack_before_cap, 2) if stack_before_cap else None,
            "damage_relevant": name in DAMAGE_ENCHANTS,
        })
    out.sort(key=lambda r: (not r["damage_relevant"], r["short"]))
    return out


def charms():
    out = []
    for it in bg_api.collection("Charms"):
        cfg = it["configData"]
        tiers = cfg.get("Tiers", []) or []
        out.append({"name": it["configName"], "short": _short(it["configName"]),
                    "ladder": [t.get("Power") for t in tiers],
                    "desc": tiers[0].get("Desc") if tiers else None,
                    "icon": cfg.get("Icon")})
    return sorted(out, key=lambda r: r["short"])


def mastery_perk(tree, perk, level):
    """Highest perk entry unlocked at `level`, or None."""
    for it in bg_api.collection("Mastery"):
        if it["configName"] != f"Mastery | {tree}":
            continue
        entries = (it["configData"].get("Perks") or {}).get(perk) or []
        best = None
        for e in entries:
            if level >= e.get("Level", 0):
                if best is None or e["Level"] > best["Level"]:
                    best = e
        return best
    return None


def mastery_trees():
    out = []
    for it in bg_api.collection("Mastery"):
        cfg = it["configData"]
        perks = cfg.get("Perks") or {}
        out.append({
            "name": it["configName"], "short": _short(it["configName"]),
            "display": cfg.get("Name"), "icon": cfg.get("Icon"),
            "desc": cfg.get("Desc"),
            "perks": [{"key": k,
                       "levels": [{"level": e.get("Level"), "power": e.get("Power"),
                                   "title": e.get("Title"), "text": e.get("Text")}
                                  for e in v]}
                      for k, v in perks.items()],
        })
    return sorted(out, key=lambda r: r["short"])


def potions(potions_mastery=0):
    """4.8 - the correction that matters.

    Expiry is not `Time`; it is `Time x LongerPotions`. A keeper that ignores
    mastery is wrong by up to 2x. MagicPotion at L80 shifts the *Power* lookup
    one tier up, so it is applied to the effective tier, not the duration.
    """
    longer = mastery_perk("Potions", "LongerPotions", potions_mastery)
    mult = longer["Power"] if longer else 1.0
    magic = mastery_perk("Potions", "MagicPotion", potions_mastery) is not None
    supreme = mastery_perk("Potions", "SupremePotions", potions_mastery) is not None
    out = []
    for it in bg_api.collection("Potions"):
        cfg = it["configData"]
        tiers = []
        raw = cfg.get("Tiers", []) or []
        for i, t in enumerate(raw):
            eff_i = min(i + 1, len(raw) - 1) if (magic and i == 0) else i
            tiers.append({
                "tier": i + 1,
                "display": t.get("DisplayName"),
                "power": t.get("Power"),
                "effective_power": raw[eff_i].get("Power"),
                "tier_shifted": eff_i != i,
                "base_time_s": t.get("Time"),
                "effective_time_s": round((t.get("Time") or 0) * mult),
                "icon": t.get("Icon"),
                "desc": t.get("Desc"),
            })
        out.append({"name": it["configName"], "short": _short(it["configName"]),
                    "tiers": tiers})
    return {"duration_multiplier": mult,
            "magic_potion": magic, "supreme_potions": supreme,
            "mastery_level": potions_mastery,
            "note": "duration = Time x LongerPotions (4.8); MagicPotion shifts the power tier",
            "potions": sorted(out, key=lambda r: r["short"])}


def buffs():
    out = []
    for it in bg_api.collection("Buffs"):
        cfg = it["configData"]
        out.append({"name": it["configName"], "display": cfg.get("DisplayName"),
                    "length_s": cfg.get("Length"),
                    "item": cfg.get("AssociatedItemID"),
                    "item_class": cfg.get("AssociatedItemClass")})
    return sorted(out, key=lambda r: (r["display"] or ""))


def boosts():
    out = []
    for it in bg_api.collection("Boosts"):
        cfg = it["configData"]
        out.append({"name": it["configName"], "display": cfg.get("DisplayName"),
                    "max_pct": cfg.get("MaximumPercent"), "icon": cfg.get("Icon")})
    return sorted(out, key=lambda r: (r["display"] or ""))


# --- 5.4 boost keeper -----------------------------------------------------

def expiry(applied_iso, duration_s, potions_mastery=0, is_potion=True):
    """If the app applied it, expiry is arithmetic -- vision is a drift check."""
    mult = 1.0
    if is_potion:
        p = mastery_perk("Potions", "LongerPotions", potions_mastery)
        mult = p["Power"] if p else 1.0
    start = datetime.fromisoformat(applied_iso)
    end = start + timedelta(seconds=duration_s * mult)
    now = datetime.now(timezone.utc)
    return {"applied": applied_iso, "base_s": duration_s, "multiplier": mult,
            "effective_s": round(duration_s * mult),
            "expires": end.isoformat(),
            "remaining_s": max(0, round((end - now).total_seconds())),
            "expired": end <= now}


def enchant_advice():
    """5.9's output half that needs no calibration: which enchants waste a slot."""
    rows = enchants()
    wasted = [r for r in rows if r["second_copy_wasted"]]
    capped = [r for r in rows if r["self_capped"] and not r["second_copy_wasted"]]
    return {
        "second_copy_wasted": [{"short": r["short"], "power": r["max_power"],
                                "threshold": r["threshold"]} for r in wasted],
        "single_copy_past_cap": [{"short": r["short"], "power": r["max_power"],
                                  "threshold": r["threshold"]} for r in capped],
        "caveat": ("DiminishPowerThreshold semantics are not published (4.7). These "
                   "are the arithmetic consequences if the field means what it reads "
                   "like -- confirm with a perturbation experiment before spending "
                   "materials."),
    }
