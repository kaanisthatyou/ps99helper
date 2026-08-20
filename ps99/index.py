"""The item index: every published config, normalised, searchable, with art.

BIG Games publishes 36 collections through the free API and the app was reading
ten of them. This module reads all of them, flattens wildly different shapes
into one record, and hangs the cross-links off it that make the data useful:

  - a pet knows which eggs drop it and at what chance (built by inverting
    `Eggs[].configData.pets`, which is the only place that link exists);
  - anything tradeable knows its RAP and how many exist, per variant, because
    golden / rainbow / shiny are separate assets with separate prices;
  - tiered items (enchant books, potions, charms, ultimates) carry their whole
    ladder rather than one "power" number that means nothing on its own.

Icons are asset ids here, never URLs. `ps99/images.py` turns one into bytes and
`/img/<id>` serves it, so nothing on the page reaches out to another host.
"""
import re
import threading
import time
from pathlib import Path

from . import bg_api, config, images

# Every collection the public API exposes. `bg_api.WATCHED` is the subset whose
# hashes are diffed for change alerts; this is the subset that is *displayed*,
# which is all of them.
COLLECTIONS = [
    "Pets", "Eggs", "Enchants", "Potions", "XPPotions", "Charms", "Boosts",
    "Buffs", "Ultimates", "Lootboxes", "Boxes", "CardItems", "MiscItems",
    "Hoverboards", "Currency", "Fruits", "Seeds", "FishingRods", "Shovels",
    "Sprinklers", "WateringCans", "ZoneFlags", "Booths", "Achievements",
    "Ranks", "Rebirths", "Upgrades", "Mastery", "Merchants", "RandomEvents",
    "SecretRooms", "Zones", "Worlds", "GuildBattles", "Rarity",
]

# Shelves, in the order a player thinks about them.
GROUPS = [
    ("Pets", ["Pets"]),
    ("Eggs", ["Eggs"]),
    ("Books & potions", ["Enchants", "Potions", "XPPotions", "Charms", "Ultimates"]),
    ("Items", ["MiscItems", "Lootboxes", "Boxes", "CardItems", "Fruits", "Seeds",
               "ZoneFlags"]),
    ("Gear", ["Hoverboards", "FishingRods", "Shovels", "WateringCans", "Sprinklers"]),
    ("Buffs & boosts", ["Boosts", "Buffs", "Upgrades"]),
    ("Progression", ["Ranks", "Rebirths", "Mastery", "Achievements"]),
    ("World", ["Zones", "Worlds", "Booths", "Merchants", "RandomEvents",
               "SecretRooms", "Currency", "GuildBattles", "Rarity"]),
]

# Where the artwork hides, per shape. Checked in order; first hit wins.
ICON_KEYS = ["thumbnail", "Thumbnail", "icon", "Icon", "Image", "image",
             "orbImage", "tinyImage"]
GOLD_KEYS = ["goldenThumbnail", "GoldIcon", "goldIcon"]
NAME_KEYS = ["DisplayName", "name", "Name", "Title", "ZoneName", "MapName",
             "MachineName"]
DESC_KEYS = ["Desc", "desc", "indexDesc", "Description", "Text", "BoostDesc",
             "RewardText"]
TIER_KEYS = ["Tiers", "tiers"]

_lock = threading.RLock()
_cache = {"built": 0.0, "sig": None, "items": [], "by_key": {},
          "egg_of": {}, "facets": {}, "missing": []}
BUILD_TTL = 30 * 60


# --- normalisation ----------------------------------------------------------

def _first(d, keys, default=None):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return default


def _rarity(blob):
    """Rarity arrives as a nested config object, a bare string, or nothing."""
    if isinstance(blob, dict):
        return (blob.get("DisplayName") or blob.get("_id") or None,
                blob.get("RarityNumber"))
    if isinstance(blob, str):
        return blob, None
    return None, None


def _tiers(cd):
    out = []
    raw = _first(cd, TIER_KEYS) or []
    if not isinstance(raw, list):
        return out
    for i, t in enumerate(raw):
        if not isinstance(t, dict):
            continue
        rname, rnum = _rarity(t.get("Rarity") or t.get("rarity"))
        out.append({
            "n": i + 1,
            "name": _first(t, NAME_KEYS) or ("Tier %d" % (i + 1)),
            "power": t.get("Power") if t.get("Power") is not None else t.get("value"),
            "desc": _first(t, DESC_KEYS),
            "icon": images.asset_id(_first(t, ICON_KEYS)),
            "rarity": rname, "rn": rnum,
            # Potions are the only tiered thing with a duration, and it is the
            # number that actually decides which one you drink.
            "time_s": t.get("Time"),
        })
    return out


# Fields worth surfacing verbatim, per collection. Dumping all of configData
# would bury the two numbers that matter under twenty that do not.
FACTS = {
    "Eggs": ["eggNumber", "shinyChance", "rainbowChance", "goldChance",
             "disableGold", "disableRainbow", "disableModifiers", "hatchTime"],
    "Pets": ["huge", "titanic", "indexObtainable"],
    "Potions": ["MaxTier", "BaseTier"],
    "Enchants": ["MaxTier", "BaseTier", "DiminishPowerThreshold"],
    "Charms": ["MaxTier", "BaseTier"],
    "Ultimates": ["Cooldown", "MaxTier", "FFlagName"],
    "Buffs": ["Length", "AssociatedItemID", "AssociatedItemClass"],
    "Boosts": ["MaximumPercent"],
    "Fruits": ["Boost", "Duration", "IgnoreFruitMachine"],
    "Seeds": ["GrowTime", "Stages"],
    "FishingRods": ["FishingChance", "FishingCurrencyMultiplier", "BarSize",
                    "MinFishingTime", "FishingGameSpeedMultiplier"],
    "WateringCans": ["PlantTimeMultiplier", "PlantTimeMultiplierDuration"],
    "Sprinklers": ["Duration"],
    "ZoneFlags": ["Duration"],
    "Currency": ["MaxAmount", "Tradable", "IsWorldCurrency"],
    "MiscItems": ["InventoryTags"],
    "CardItems": ["AssociatedPetId", "Tradable", "titanic"],
    "Hoverboards": ["CanBeShiny", "Tradable"],
    "Zones": ["ZoneNumber", "WorldNumber", "Price", "GateHealth", "Currency",
              "Breakables", "MaximumAvailableEgg"],
    "Worlds": ["WorldNumber", "PlaceId", "WorldCurrency"],
    "Rebirths": ["RebirthNumber", "ZoneNumberRequired", "StrengthPowerBoost"],
    "Ranks": ["RankNumber", "MaxEnchantsEquipped", "UnlockablePetSlots",
              "UnlockableEggSlots", "MaximumActiveGoals"],
    "Merchants": ["RefreshRate", "PriceMult", "SlotRespectLevels"],
    "RandomEvents": ["Chance", "Duration", "PlaytimeRequirement"],
    "XPPotions": ["Amount", "ItemId"],
    "Boxes": ["Capacity"],
    "Rarity": ["RarityNumber", "Announce"],
}


def _normalise(row):
    coll = row.get("collection") or "?"
    cd = row.get("configData") or {}
    cfg = row.get("configName") or _first(cd, NAME_KEYS) or "?"
    rname, rnum = _rarity(cd.get("Rarity") or cd.get("rarity"))
    tiers = _tiers(cd)
    icon = images.asset_id(_first(cd, ICON_KEYS))
    if not icon and tiers:
        # Charms and a few potions keep the art on the tier, not the parent.
        icon = next((t["icon"] for t in tiers if t["icon"]), None)
    if not icon:
        icons = cd.get("Icons")
        if isinstance(icons, list) and icons:
            head = icons[0]
            icon = images.asset_id(head if isinstance(head, str)
                                   else (head or {}).get("Icon"))
    facts = {}
    for k in FACTS.get(coll, []):
        v = cd.get(k)
        if v not in (None, "", [], {}):
            facts[k] = v
    return {
        "coll": coll,
        "id": cfg,
        "name": _first(cd, NAME_KEYS) or cfg,
        "cat": row.get("category") or coll,
        "icon": icon,
        "gold_icon": images.asset_id(_first(cd, GOLD_KEYS)),
        "rarity": rname, "rn": rnum,
        "desc": _first(cd, DESC_KEYS) or (tiers[0]["desc"] if tiers else None),
        "tiers": tiers,
        "facts": facts,
        "tags": cd.get("InventoryTags") or [],
        "mod": row.get("dateModified"),
        "hash": row.get("hashShort"),
        # Kept whole so the detail drawer can show anything the summary drops.
        "_cd": cd,
    }


def key(coll, ident):
    return "%s/%s" % (coll, ident)


# --- build ------------------------------------------------------------------

def _signature():
    """Cache mtimes: rebuild only when a collection file actually changed."""
    parts = []
    for c in COLLECTIONS:
        p = Path(config.CACHE) / ("collection_%s.json" % c)
        parts.append("%s:%d" % (c, int(p.stat().st_mtime) if p.exists() else 0))
    return "|".join(parts)


def build(force=False, max_age=bg_api.CACHE_TTL):
    with _lock:
        sig = _signature()
        if (not force and _cache["items"] and _cache["sig"] == sig
                and time.time() - _cache["built"] < BUILD_TTL):
            return _cache

        items, by_key, missing = [], {}, []
        for coll in COLLECTIONS:
            try:
                rows = bg_api.collection(coll, max_age=max_age, force=force)
            except Exception as exc:                   # one dead collection
                missing.append({"coll": coll, "error": str(exc)[:120]})
                continue
            for row in rows or []:
                row.setdefault("collection", coll)
                it = _normalise(row)
                it["key"] = key(coll, it["id"])
                by_key[it["key"]] = it
                items.append(it)

        egg_of = _invert_eggs(by_key)
        for it in items:
            if it["coll"] == "Pets":
                it["from"] = egg_of.get(it["id"], [])

        _cache.update({"built": time.time(), "sig": _signature(), "items": items,
                       "by_key": by_key, "egg_of": egg_of, "missing": missing,
                       "facets": _facets(items)})
        return _cache


def _invert_eggs(by_key):
    """pet name -> [{egg, chance}] -- the only drop-source link there is."""
    out = {}
    for it in by_key.values():
        if it["coll"] != "Eggs":
            continue
        pets = it["_cd"].get("pets") or []
        total = sum(float(p[1]) for p in pets if _pair(p))
        for p in pets:
            if not _pair(p):
                continue
            out.setdefault(p[0], []).append({
                "egg": it["id"], "egg_name": it["name"], "icon": it["icon"],
                "weight": float(p[1]),
                "chance": round(100.0 * float(p[1]) / total, 6) if total else None,
            })
    for lst in out.values():
        lst.sort(key=lambda r: -(r["chance"] or 0))
    return out


def _pair(p):
    return (isinstance(p, (list, tuple)) and len(p) >= 2 and _isnum(p[1]))


def _isnum(v):
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _facets(items):
    colls, rarities, cats, tags, order = {}, {}, {}, {}, {}
    for it in items:
        colls[it["coll"]] = colls.get(it["coll"], 0) + 1
        cats[it["cat"]] = cats.get(it["cat"], 0) + 1
        if it["rarity"]:
            rarities[it["rarity"]] = rarities.get(it["rarity"], 0) + 1
            if it["rn"] is not None:
                order[it["rarity"]] = it["rn"]
        for t in it["tags"]:
            tags[t] = tags.get(t, 0) + 1
    return {
        "collections": [{"name": k, "count": v} for k, v in
                        sorted(colls.items(), key=lambda kv: -kv[1])],
        "rarities": [{"name": k, "count": v, "rn": order.get(k)} for k, v in
                     sorted(rarities.items(), key=lambda kv: order.get(kv[0], 0))],
        "categories": [{"name": k, "count": v} for k, v in
                       sorted(cats.items(), key=lambda kv: -kv[1])][:80],
        "tags": [{"name": k, "count": v} for k, v in
                 sorted(tags.items(), key=lambda kv: -kv[1])],
        "groups": [{"name": g, "colls": c} for g, c in GROUPS],
    }


# --- query ------------------------------------------------------------------

SORTS = {
    "name": lambda it: (it["name"] or "").lower(),
    "rarity": lambda it: (-(it["rn"] or 0), (it["name"] or "").lower()),
    "new": lambda it: (it["mod"] or ""),
    "coll": lambda it: (it["coll"], (it["name"] or "").lower()),
}


def search(q="", coll=None, rarity=None, cat=None, tag=None, sort="name",
           limit=120, offset=0, has_icon=False):
    st = build()
    rows = st["items"]
    if coll and coll != "*":
        want = set(coll.split(","))
        rows = [r for r in rows if r["coll"] in want]
    if rarity:
        rows = [r for r in rows if r["rarity"] == rarity]
    if cat:
        rows = [r for r in rows if r["cat"] == cat]
    if tag:
        rows = [r for r in rows if tag in r["tags"]]
    if has_icon:
        rows = [r for r in rows if r["icon"]]
    if q:
        terms = [t for t in re.split(r"\s+", q.strip().lower()) if t]

        def hit(r):
            hay = " ".join(str(x) for x in (
                r["name"], r["id"], r["cat"], r["rarity"], r["desc"],
                " ".join(r["tags"]))).lower()
            return all(t in hay for t in terms)

        rows = [r for r in rows if hit(r)]

    rows = sorted(rows, key=SORTS.get(sort, SORTS["name"]), reverse=(sort == "new"))
    total = len(rows)
    page = rows[offset:offset + limit]
    return {"total": total, "offset": offset, "limit": limit,
            "rows": [_card(r) for r in page]}


def _card(r):
    """The grid tile. Deliberately small -- 120 of these ship per page."""
    return {"key": r["key"], "coll": r["coll"], "id": r["id"], "name": r["name"],
            "cat": r["cat"], "icon": r["icon"], "rarity": r["rarity"],
            "rn": r["rn"], "tiers": len(r["tiers"]),
            "desc": (r["desc"] or "")[:130] or None,
            "tags": r["tags"][:3], "mod": r["mod"]}


def item(k):
    """One item, fully expanded, with every cross-link we can resolve."""
    st = build()
    it = st["by_key"].get(k)
    if not it:
        return {"error": "no item %r" % (k,)}
    out = {kk: vv for kk, vv in it.items() if kk != "_cd"}
    out["market"] = _market_rows(it)
    if it["coll"] == "Pets":
        out["from"] = st["egg_of"].get(it["id"], [])
        out["card"] = next((c["key"] for c in st["items"]
                            if c["coll"] == "CardItems"
                            and c["_cd"].get("AssociatedPetId") == it["id"]), None)
    if it["coll"] == "Eggs":
        out["pets"] = _egg_pets(it, st)
    if it["coll"] == "Buffs":
        aid = it["facts"].get("AssociatedItemID")
        if aid:
            out["item_link"] = next((x["key"] for x in st["items"]
                                     if x["id"] == aid and x["coll"] != "Buffs"), None)
    out["raw"] = it["_cd"]
    return out


def _egg_pets(egg, st):
    pets = egg["_cd"].get("pets") or []
    total = sum(float(p[1]) for p in pets if _pair(p))
    rows = []
    for p in pets:
        if not _pair(p):
            continue
        name, w = p[0], float(p[1])
        pet = st["by_key"].get(key("Pets", name))
        rows.append({
            "pet": name,
            "icon": pet["icon"] if pet else None,
            "key": pet["key"] if pet else None,
            "rarity": pet["rarity"] if pet else None,
            "rn": pet["rn"] if pet else None,
            "huge": bool(pet["facts"].get("huge")) if pet else False,
            "weight": w,
            "chance": round(100.0 * w / total, 6) if total else None,
            "one_in": round(total / w) if w else None,
        })
    rows.sort(key=lambda r: -(r["chance"] or 0))
    return rows


# --- market cross-link ------------------------------------------------------

VARIANTS = [("normal", 0, 0), ("golden", 1, 0), ("rainbow", 2, 0),
            ("shiny", 0, 1), ("shiny golden", 1, 1), ("shiny rainbow", 2, 1)]


def _market_rows(it):
    """RAP + supply per variant. Empty, not noisy, when the market cache is cold."""
    from . import market
    try:
        idx = market.index()
    except Exception:
        return []
    out = []
    for label, pt, sh in VARIANTS:
        v = idx.get(market.vkey(it["id"], pt, sh))
        if not v or (v.get("rap") is None and v.get("exists") is None):
            continue
        out.append({"variant": label, "rap": v.get("rap"),
                    "exists": v.get("exists"), "category": v.get("category")})
    return out


# --- housekeeping -----------------------------------------------------------

def status():
    st = build()
    return {
        "items": len(st["items"]),
        "collections": len(st["facets"]["collections"]),
        "with_icons": sum(1 for i in st["items"] if i["icon"]),
        "pets_linked": len(st["egg_of"]),
        "missing": st.get("missing", []),
        "built": st["built"],
        "images": images.cache_state(),
        "cache": bg_api.cache_state(),
    }


def icon_of(coll, name):
    """One asset id, or None. Falls back to the first tier that has art, which
    is where Charms and a few Potions keep theirs."""
    it = build()["by_key"].get(key(coll, name))
    if not it:
        return None
    if it["icon"]:
        return it["icon"]
    return next((t["icon"] for t in it["tiers"] if t["icon"]), None)


def add_icons(rows, coll, name_field="name", into="icon"):
    """Stamp an asset id onto rows the other modules already build.

    They carry `rbxassetid://...` strings or nothing; the UI wants a bare id it
    can hand to /img/. Rewriting in place keeps every existing field intact and
    means the pane only has to learn to render an icon, not to refetch.
    """
    for r in rows or []:
        have = images.asset_id(r.get(into))
        r[into] = have or icon_of(coll, r.get(name_field))
    return rows


def buff_icons(rows):
    """Buffs ship no art of their own -- 36 of the 37 have no Icon field at all.

    What they do carry is `AssociatedItemID`: the consumable that grants the
    buff. That item has art, and it is the thing a player recognises anyway, so
    the link is worth resolving rather than showing 36 blank frames.
    """
    st = build()
    by_id = {}
    for it in st["items"]:
        if it["coll"] != "Buffs" and it["icon"]:
            by_id.setdefault(it["id"], it["icon"])
    for r in rows or []:
        if not r.get("icon"):
            r["icon"] = by_id.get(r.get("item"))
    return rows


def refresh(force=True):
    """Re-pull every collection from the API, then rebuild."""
    errs = []
    for c in COLLECTIONS:
        try:
            bg_api.collection(c, force=force)
        except Exception as exc:
            errs.append({"coll": c, "error": str(exc)[:120]})
    st = build(force=True)
    return {"items": len(st["items"]), "errors": errs,
            "collections": len(st["facets"]["collections"])}


def warm_icons(coll=None, budget_s=25, limit=400):
    st = build()
    rows = [i for i in st["items"] if i["icon"]]
    if coll and coll != "*":
        rows = [i for i in rows if i["coll"] == coll]
    return images.warm([i["icon"] for i in rows[:limit]], budget_s=budget_s)
