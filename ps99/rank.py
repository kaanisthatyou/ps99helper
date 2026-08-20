"""The rank plane: read the four active rank goals, name them, plan them, work them.

The premise of this file is one line out of `profile`:

    "Goals": {"1": {"Type": 21, "Amount": 1350, "Progress": 0, "Stars": 1,
                    "UID": "e5b236e0…"}, "2": {…}, "3": {…}, "4": {…}}

**The rank quests are already data.** They are in the public profile view, with
the live progress counter attached, for any account that has `profile` toggled
on. Nothing here reads them off the screen, because reading a number that the
API already publishes is how a tool acquires a failure mode it did not need.
Vision is kept for the one thing the API is genuinely bad at, which is *latency*
-- see "the two clocks" below.

What the API does **not** publish is what a `Type` means. There is no enum
anywhere in the 36 collections: `Type: 21` is 21 and nothing else. So this module
is built around a distinction that runs through every function in it:

| Layer | Comes from | Certainty |
|---|---|---|
| which goals are active, their target and progress | `profile.Goals` | **fact** |
| what resource a goal involves | the goal's own fields (`BreakableType`, `CurrencyID`, `PotionTier`, `EnchantTier`) | **fact** |
| which types always appear together, in what ratio | co-occurrence across all 40 ranks | **fact** |
| **the verb** — break / hatch / consume / buy | nowhere | **learned, or admitted** |

The verb is learned by correlation. Every poll snapshots `Goals` beside the 68
`Statistics` counters and the 22 currencies. When a goal's `Progress` rises by
Δ, the set of counters that also rose by exactly Δ in that window is the
candidate set for that `Type`; the next observation intersects it again. Two
consistent observations with a single survivor promote the type to **confirmed**
and it gets a real sentence: *"Break 1,350 breakables — tracks `Breakables
Broken`, confirmed over 4 observations."* Until then the UI says the type is
being learned, and says so in those words. A goal whose verb is a guess is
labelled a guess.

**The two clocks.** A public view refreshes on the player's own 30-minute
cooldown, so `Progress` is authoritative but up to half an hour stale. The
on-screen quest card is live but is pixels. So: the API decides *what the goals
are and whether one is done*, and the optional calibrated screen regions supply
*progress between refreshes*. Neither is asked to do the other's job, and with
no calibration the module simply runs on the slower clock.

**Ranks 16–35 were renamed on 2026-05-02 and the old configs are still served.**
`ladder()` keeps the newest config per `RankNumber`; without that the app calls
rank 16 "Overlord" while the game calls it "Vanguard".
"""
import json
import statistics
import time
from datetime import datetime, timezone

from . import bg_api, db, pubapi

# --- goal structure, derived rather than typed in --------------------------

# Fields a goal may carry beyond Type/Amount/Weight. Each one is a *fact* about
# what the goal involves, published by BIG Games in the rank config itself.
QUALIFIERS = {
    "BreakableType": "breakables of type {v}",
    "CurrencyID": "the {v} currency",
    "PotionTier": "tier {v} potions",
    "EnchantTier": "tier {v} enchants",
}

# Hypotheses. Every entry here is a *guess* and is reported as one until the
# correlation engine confirms or refutes it. They exist so a fresh install is
# not four rows of "unknown", not so the app can pretend to know.
#
# The basis for each is written out because a guess with a stated reason can be
# argued with, and a bare guess cannot.
HYPOTHESES = {
    1:  ("Break breakables", "carries BreakableType, so it is a breaking goal"),
    7:  ("Collect Diamonds", "carries CurrencyID=Diamonds"),
    9:  ("Open eggs", "the second most common type, amounts 5–1,750, and eggs are "
                      "the account's largest lifetime counter"),
    12: ("Upgrade a potion", "carries PotionTier and always ships beside type 13 "
                             "at the same tier — a machine pair"),
    13: ("Upgrade an enchant", "carries EnchantTier and always ships beside type 12"),
    20: ("Break chests", "amounts 30–3,500, one order below type 21"),
    21: ("Break breakables", "the most common type by far (636 of 2,952 slots) and "
                             "the amounts track the breakables counter"),
    34: ("Consume potions", "carries PotionTier, usually 4, and unlike 12 it appears "
                            "without an enchant twin"),
}

# What a confirmed type can be *worked* with. Only two of these need no
# calibration at all, and those two are the ones the runner will actually drive.
TACTICS = {
    "idle_farm": {
        "label": "Stand in a farming zone and let your pets work",
        "needs": [],
        "automatable": True,
        # Nothing is spent and nothing is clicked, so this one may run against a
        # goal type that is still only a guess -- and running it is how the
        # guess gets confirmed or killed.
        "risk": "none",
        "note": "PS99 breaks and collects on its own once pets are in range. The "
                "routine only keeps the session alive and watches the counter.",
    },
    "hatch_hold": {
        "label": "Park on an egg and hold the hatch key",
        "needs": ["hatch key set", "character standing on an egg"],
        "automatable": True,
        # Hatching spends currency, so this one waits for a confirmed type.
        "risk": "spends currency",
        "note": "Verified by progress, never by pixels: if the counter does not "
                "move the routine says the key did nothing rather than holding it "
                "for an hour.",
    },
    "manual": {
        "label": "Do it yourself — this one needs menus",
        "needs": ["a human"],
        "automatable": False,
        "risk": "none",
        "note": "Machines, shops and inventory panels are click paths through "
                "menus that move between updates. Tracked here, not driven.",
    },
}

# Which tactic a verb implies. Deliberately conservative: anything not on this
# list is `manual`, because a wrong tactic wastes an hour of grinding.
TACTIC_FOR = {
    "Break breakables": "idle_farm",
    "Break chests": "idle_farm",
    "Open eggs": "hatch_hold",
}

CONFIRM_HITS = 2          # consistent observations before a type is believed
POLL_S = 30 * 60          # the upstream refresh cooldown; faster buys nothing
SNAP_KEEP = 4000          # snapshots retained; ~3 months at the 30 min cooldown


# --- the ladder -------------------------------------------------------------

def ladder(force=False):
    """Every rank, newest config per number, with its goal pool and rewards."""
    rows = bg_api.collection("Ranks", force=force) or []
    best = {}
    for r in rows:
        cd = r.get("configData") or {}
        n = cd.get("RankNumber")
        if n is None:
            continue
        prev = best.get(n)
        # 2026-05-02 renamed 16–35 and left the old configs published.
        if prev is None or (r.get("dateModified") or "") > (prev[0] or ""):
            best[n] = (r.get("dateModified"), cd, r.get("configName"))
    out = []
    for n in sorted(best):
        modified, cd, name = best[n]
        rewards = cd.get("Rewards") or []
        req = [x.get("StarsRequired") for x in rewards if x.get("StarsRequired")]
        out.append({
            "rank": n,
            "title": cd.get("Title") or (name or "").split("|")[-1].strip(),
            "config": name,
            "modified": modified,
            "max_active": cd.get("MaximumActiveGoals"),
            "pools": [[dict(g) for g in pool] for pool in (cd.get("Goals") or [])],
            "rewards": rewards,
            "rankup_rewards": cd.get("RankUpRewards") or [],
            # The top reward threshold is the last thing a rank asks for. Treated
            # as the rank's star target, and labelled as an inference where shown.
            "stars_target": max(req) if req else None,
            "pet_slots": cd.get("UnlockablePetSlots"),
            "egg_slots": cd.get("UnlockableEggSlots"),
            "max_enchants": cd.get("MaxEnchantsEquipped"),
        })
    return out


def _by_rank(force=False):
    return {r["rank"]: r for r in ladder(force=force)}


def structure():
    """What the configs *prove* about each type, with no guessing at all.

    Three kinds of evidence come straight out of the 40 rank configs:

    - **qualifiers** — a type that always carries `BreakableType` is about
      breakables, full stop.
    - **groups** — types that always appear in the same pool with the same
      amount are one mechanic split by variant (37/38/39 are a triple; 14/15,
      25/26, 40/41, 43/44, 45/46 are pairs).
    - **range and reach** — the amounts asked for, and which ranks ask.
    """
    seen = {}
    slots = []
    for r in ladder():
        for si, pool in enumerate(r["pools"], 1):
            row = {}
            for g in pool:
                t = g.get("Type")
                e = seen.setdefault(t, {"type": t, "n": 0, "amounts": [], "ranks": set(),
                                        "quals": {}, "slots": set()})
                e["n"] += 1
                if isinstance(g.get("Amount"), (int, float)):
                    e["amounts"].append(float(g["Amount"]))
                e["ranks"].add(r["rank"])
                e["slots"].add(si)
                for k, v in g.items():
                    if k in QUALIFIERS:
                        e["quals"].setdefault(k, set()).add(v)
                row.setdefault(t, []).append(g.get("Amount"))
            slots.append(row)

    # co-occurrence: types that always show up together with matching amounts
    groups = {}
    for t, e in seen.items():
        partners = set()
        for row in slots:
            if t not in row:
                continue
            for other, amts in row.items():
                if other != t and sorted(amts) == sorted(row[t]):
                    partners.add(other)
        # a partner only counts if the pairing is not incidental
        groups[t] = sorted(p for p in partners
                           if seen[p]["n"] > 0 and abs(seen[p]["n"] - e["n"]) <= 2)

    out = {}
    for t, e in sorted(seen.items(), key=lambda kv: (kv[0] is None, kv[0])):
        amts = sorted(e["amounts"])
        out[t] = {
            "type": t,
            "slots_in_configs": e["n"],
            "amount_min": amts[0] if amts else None,
            "amount_max": amts[-1] if amts else None,
            "ranks": [min(e["ranks"]), max(e["ranks"])] if e["ranks"] else None,
            "star_slots": sorted(e["slots"]),
            "qualifiers": {k: sorted(str(x) for x in v) for k, v in e["quals"].items()},
            "group": groups.get(t, []),
        }
    return out


# --- the lexicon: what a Type means, and how sure we are --------------------

def lexicon():
    """type -> {label, certainty, basis, stat, tactic}. The heart of the module.

    Certainty is one of:

    - `confirmed` — a Statistics counter moved in lockstep with the goal's own
      progress, `CONFIRM_HITS` times, with one survivor. This is proof.
    - `labelled`  — a human typed the name in. Trusted, and marked as human.
    - `structural`— the goal's fields name the resource. The *object* is certain
      even where the verb is not.
    - `guess`     — a `HYPOTHESES` entry. Argue with the basis string.
    - `unknown`   — no evidence at all. Said out loud rather than papered over.
    """
    st = structure()
    learned = {r["type"]: r for r in db.q("SELECT * FROM goal_types")}
    out = {}
    for t, s in st.items():
        row = learned.get(t) or {}
        label, certainty, basis, stat = None, "unknown", "", row.get("stat")

        if row.get("source") == "labelled" and row.get("label"):
            label, certainty = row["label"], "labelled"
            basis = row.get("note") or "named by hand in the dashboard"
        elif row.get("source") == "confirmed" and row.get("stat"):
            label = row.get("label") or _verb_from_stat(row["stat"])
            certainty = "confirmed"
            basis = (f"tracks Statistics[{row['stat']!r}] — confirmed over "
                     f"{row.get('hits', 0)} observation(s)")
        elif t in HYPOTHESES:
            label, why = HYPOTHESES[t]
            certainty, basis = "guess", why
        if not label and s["qualifiers"]:
            bits = [QUALIFIERS[k].format(v="/".join(v)) for k, v in s["qualifiers"].items()]
            label = "Something involving " + " and ".join(bits)
            certainty = "structural"
            basis = "the goal config carries " + ", ".join(s["qualifiers"])
        if not label:
            label = f"Goal type {t}"
            basis = ("no qualifier, no confirmed counter — play a session with the "
                     "watcher on and it will name itself")

        cands = json.loads(row["candidates"]) if row.get("candidates") else None
        out[t] = {
            "type": t, "label": label, "certainty": certainty, "basis": basis,
            "stat": stat, "candidates": cands,
            "hits": row.get("hits", 0),
            "tactic": TACTIC_FOR.get(label, "manual"),
            "structure": s,
        }
    return out


def _verb_from_stat(stat):
    """'Breakables Broken' -> 'Break breakables'. The counter names are verbs."""
    words = str(stat).split()
    if len(words) >= 2 and words[-1].endswith("ed"):
        verb = {"Broken": "Break", "Opened": "Open", "Consumed": "Consume",
                "Bought": "Buy", "Purchased": "Purchase", "Used": "Use",
                "Claimed": "Claim", "Completed": "Complete", "Popped": "Pop",
                "Enrolls": "Enroll", "Purchases": "Purchase"}.get(words[-1])
        if verb:
            return f"{verb} {' '.join(words[:-1]).lower()}"
    return str(stat)


def label_type(t, label, note=""):
    """Name a type by hand. Beats a guess, loses to a confirmation."""
    now = datetime.now(timezone.utc).isoformat()
    db.ex("INSERT INTO goal_types(type,label,source,updated,note) VALUES(?,?,?,?,?)"
          " ON CONFLICT(type) DO UPDATE SET label=excluded.label,"
          " source=CASE WHEN goal_types.source='confirmed' THEN 'confirmed' ELSE 'labelled' END,"
          " updated=excluded.updated, note=excluded.note",
          (int(t), label, "labelled", now, note))
    return lexicon().get(int(t))


# --- snapshots: the substrate the verbs are learned from -------------------

def snapshot(force=False):
    """Store Goals beside Statistics and Currency. One row, one moment."""
    slug = pubapi.self_slug()
    if not slug:
        return {"error": "no account id found in the client logs yet"}
    env = pubapi.views(slug, ["profile"], force=force).get("views", {}).get("profile") or {}
    if not env.get("available"):
        return {"error": "the profile view is not public — turn it on in the "
                         "in-game dashboard, and every rank feature here lights up"}
    d = env.get("data") or {}
    goals = d.get("Goals") or {}
    now = datetime.now(timezone.utc).isoformat()
    prev = _latest()
    row = {
        "taken": now,
        "fetched_at": env.get("fetchedAt"),
        "rank": d.get("Rank"), "stars": d.get("RankStars"),
        "completed": d.get("GoalsCompleted"),
        "goals": json.dumps(goals),
        "stats": json.dumps(d.get("Statistics") or {}),
        "currency": json.dumps(d.get("Currency") or {}),
    }
    # A read inside the cooldown returns byte-identical data. Storing it again
    # would invent a zero-delta interval and quietly halve every rate estimate.
    if prev and prev.get("fetched_at") and prev["fetched_at"] == row["fetched_at"]:
        return {"stored": False, "reason": "same upstream snapshot as last time",
                "fetched_at": row["fetched_at"], "goals": len(goals)}
    db.ex("INSERT OR REPLACE INTO rank_snap(taken,fetched_at,rank,stars,completed,"
          "goals,stats,currency) VALUES(?,?,?,?,?,?,?,?)",
          (row["taken"], row["fetched_at"], row["rank"], row["stars"],
           row["completed"], row["goals"], row["stats"], row["currency"]))
    db.ex("DELETE FROM rank_snap WHERE taken NOT IN "
          "(SELECT taken FROM rank_snap ORDER BY taken DESC LIMIT ?)", (SNAP_KEEP,))
    _track_goals(goals, d.get("Rank"), now)
    found = discover()
    return {"stored": True, "taken": now, "fetched_at": row["fetched_at"],
            "goals": len(goals), "learned": found.get("promoted", [])}


def _latest():
    return db.one("SELECT * FROM rank_snap ORDER BY taken DESC LIMIT 1")


def _snaps(limit=400):
    rows = db.q("SELECT * FROM rank_snap ORDER BY taken DESC LIMIT ?", (limit,))
    for r in rows:
        for k in ("goals", "stats", "currency"):
            try:
                r[k] = json.loads(r[k] or "{}")
            except ValueError:
                r[k] = {}
    return list(reversed(rows))


def _track_goals(goals, rank, now):
    """Per-UID lifetimes. A UID that vanishes after progressing was completed.

    This is the only place a *duration* for a real goal comes from, and a
    measured duration beats any rate model built out of lifetime counters.
    """
    live = set()
    for slot, g in (goals or {}).items():
        uid = g.get("UID")
        if not uid:
            continue
        live.add(uid)
        db.ex("INSERT INTO goal_done(uid,type,amount,stars,first_seen,last_seen,rank,"
              "last_progress) VALUES(?,?,?,?,?,?,?,?)"
              " ON CONFLICT(uid) DO UPDATE SET last_seen=excluded.last_seen,"
              " last_progress=excluded.last_progress",
              (uid, g.get("Type"), g.get("Amount"), g.get("Stars"), now, now, rank,
               g.get("Progress") or 0))
    if live:
        # Anything still open that is no longer on the profile is finished or
        # rerolled. Progress at the last sighting separates the two.
        qs = ",".join("?" * len(live))
        for r in db.q(f"SELECT * FROM goal_done WHERE done IS NULL AND uid NOT IN ({qs})",
                      tuple(live)):
            got = r.get("last_progress") or 0
            amt = r.get("amount") or 0
            db.ex("UPDATE goal_done SET done=?, outcome=? WHERE uid=?",
                  (now, "completed" if amt and got >= amt * 0.9 else "left", r["uid"]))


# --- discovery: which counter is this type actually counting? --------------

def discover():
    """Intersect candidate counters across every observed progress move.

    The rule is deliberately strict — a candidate must move by *exactly* the
    same amount as the goal in the same window. Counters in this game move in
    the millions, so a loose match would confirm the wrong one within an hour.
    """
    snaps = _snaps()
    if len(snaps) < 2:
        return {"observations": 0, "promoted": [], "note": "need two snapshots"}

    learned = {r["type"]: r for r in db.q("SELECT * FROM goal_types")}
    obs, promoted = 0, []
    for a, b in zip(snaps, snaps[1:]):
        d_stats = _deltas(a["stats"], b["stats"])
        d_stats.update({f"Currency:{k}": v
                        for k, v in _deltas(a["currency"], b["currency"]).items()})
        if not d_stats:
            continue
        by_uid_a = {g.get("UID"): g for g in (a["goals"] or {}).values()}
        for g in (b["goals"] or {}).values():
            old = by_uid_a.get(g.get("UID"))
            if not old:
                continue
            dp = (g.get("Progress") or 0) - (old.get("Progress") or 0)
            if dp <= 0:
                continue
            obs += 1
            t = g.get("Type")
            cands = {k for k, v in d_stats.items() if abs(v - dp) < 1e-6}
            row = learned.get(t) or {"type": t, "hits": 0, "candidates": None,
                                     "source": None, "stat": None, "label": None}
            prev = set(json.loads(row["candidates"])) if row.get("candidates") else None
            merged = cands if prev is None else (prev & cands)
            if not merged and prev is not None:
                # Contradiction: start over rather than keep a poisoned set. A
                # counter can legitimately drop out (an event counter retiring).
                merged = cands
                row["hits"] = 0
            row["hits"] = (row.get("hits") or 0) + 1
            row["candidates"] = json.dumps(sorted(merged))
            if len(merged) == 1 and row["hits"] >= CONFIRM_HITS and row.get("source") != "labelled":
                stat = next(iter(merged))
                row.update({"stat": stat, "source": "confirmed",
                            "label": row.get("label") or _verb_from_stat(stat)})
                promoted.append({"type": t, "stat": stat, "label": row["label"]})
            learned[t] = row

    now = datetime.now(timezone.utc).isoformat()
    for t, row in learned.items():
        db.ex("INSERT INTO goal_types(type,stat,label,source,hits,candidates,updated,note)"
              " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(type) DO UPDATE SET"
              " stat=excluded.stat, label=COALESCE(goal_types.label,excluded.label),"
              " source=CASE WHEN goal_types.source='labelled' THEN 'labelled'"
              "             ELSE excluded.source END,"
              " hits=excluded.hits, candidates=excluded.candidates, updated=excluded.updated",
              (t, row.get("stat"), row.get("label"), row.get("source"),
               row.get("hits", 0), row.get("candidates"), now, row.get("note")))
    return {"observations": obs, "promoted": promoted, "snapshots": len(snaps)}


def _deltas(a, b):
    """Counters that went up between two snapshots.

    A key that is absent from the older snapshot counts as having been zero:
    a counter the game only starts publishing once it is non-zero really did
    go 0 -> n, and dropping it would make exactly the newest mechanics — the
    ones whose goal types nobody has identified yet — invisible to the
    correlation engine.
    """
    out = {}
    for k, nv in (b or {}).items():
        if not isinstance(nv, (int, float)):
            continue
        ov = (a or {}).get(k)
        ov = ov if isinstance(ov, (int, float)) else 0
        if nv > ov:
            out[k] = nv - ov
    return out


# --- rates and ETAs ---------------------------------------------------------

def rates(window_h=72):
    """Per-hour rate for every counter, measured from our own snapshots.

    Only intervals where *something* moved are counted, because the account is
    not logged in most of the day and an idle night would otherwise halve every
    rate. That biases the estimate toward "while you are playing", which is the
    number an ETA actually wants.
    """
    snaps = _snaps()
    if len(snaps) < 2:
        return {"ready": False, "reason": "need two snapshots", "rows": {}}
    cutoff = time.time() - window_h * 3600
    totals, hours = {}, 0.0
    for a, b in zip(snaps, snaps[1:]):
        ta, tb = _epoch(a["taken"]), _epoch(b["taken"])
        if not ta or not tb or tb < cutoff:
            continue
        dt = (tb - ta) / 3600.0
        if dt <= 0 or dt > 6:                 # a gap that long is downtime, not play
            continue
        d = _deltas(a["stats"], b["stats"])
        d.update({f"Currency:{k}": v
                  for k, v in _deltas(a["currency"], b["currency"]).items()})
        if not d:
            continue
        hours += dt
        for k, v in d.items():
            totals[k] = totals.get(k, 0.0) + v
    if hours <= 0:
        return {"ready": False, "reason": "no active interval observed yet", "rows": {}}
    return {"ready": True, "hours": round(hours, 2),
            "rows": {k: v / hours for k, v in totals.items()}}


def _epoch(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _measured_eta(t):
    """Median hours the *last few* goals of this type actually took."""
    rows = db.q("SELECT first_seen,done FROM goal_done WHERE type=? AND outcome='completed'"
                " ORDER BY done DESC LIMIT 8", (int(t),))
    hrs = []
    for r in rows:
        a, b = _epoch(r["first_seen"]), _epoch(r["done"])
        if a and b and b > a:
            hrs.append((b - a) / 3600.0)
    return statistics.median(hrs) if hrs else None


# --- the live picture -------------------------------------------------------

def state(force=False):
    """The whole rank pane in one object: where you are, what is asked, what next."""
    slug = pubapi.self_slug()
    if not slug:
        return {"error": "no account id found in the client logs yet"}
    got = pubapi.views(slug, ["profile"], force=force)
    env = (got.get("views") or {}).get("profile") or {}
    if not env.get("available"):
        return {"error": "profile view is private", "slug": slug,
                "fix": "in-game dashboard -> make the profile view public"}
    d = env.get("data") or {}
    lex = lexicon()
    ranks = _by_rank()
    cur = ranks.get(d.get("Rank")) or {}
    nxt = ranks.get((d.get("Rank") or 0) + 1) or {}
    rt = rates()
    live = read_screen_progress()

    goals = []
    for slot in sorted((d.get("Goals") or {}), key=lambda x: int(x) if str(x).isdigit() else 0):
        g = (d.get("Goals") or {})[slot]
        goals.append(_describe(slot, g, lex, rt, live))

    stars = d.get("RankStars") or 0
    target = cur.get("stars_target")
    return {
        "slug": slug,
        "username": (got.get("account") or {}).get("username"),
        "fetched_at": env.get("fetchedAt"),
        "stale": bool(env.get("isStale")),
        "rank": d.get("Rank"), "title": cur.get("title"),
        "next_title": nxt.get("title"), "next_rank": nxt.get("rank"),
        "stars": stars,
        "stars_target": target,
        "stars_left": (target - stars) if target is not None else None,
        "stars_on_the_board": sum(x["stars"] for x in goals),
        "goals_completed": d.get("GoalsCompleted"),
        "max_active": cur.get("max_active"),
        "goals": goals,
        "rewards": _rewards(cur, stars),
        "rankup_rewards": cur.get("rankup_rewards"),
        "unlocks": {"pet_slots": nxt.get("pet_slots"), "egg_slots": nxt.get("egg_slots"),
                    "max_enchants": nxt.get("max_enchants")} if nxt else None,
        "rates": {"ready": rt.get("ready"), "hours": rt.get("hours"),
                  "reason": rt.get("reason")},
        "screen": live,
        "snapshots": db.one("SELECT COUNT(*) n FROM rank_snap")["n"],
    }


def _describe(slot, g, lex, rt, live):
    """One goal, turned into a sentence, an ETA and a tactic."""
    t = g.get("Type")
    L = lex.get(t) or {"label": f"Goal type {t}", "certainty": "unknown",
                       "basis": "", "stat": None, "tactic": "manual",
                       "structure": {}}
    amount = float(g.get("Amount") or 0)
    prog = float(g.get("Progress") or 0)
    seen = (live.get("slots") or {}).get(str(slot)) if live else None
    if seen is not None and seen > prog:
        prog = seen                             # the live clock beats the stale one
    remaining = max(0.0, amount - prog)

    rate = (rt.get("rows") or {}).get(L.get("stat")) if L.get("stat") else None
    eta = (remaining / rate) if rate else _measured_eta(t)
    quals = {k: v for k, v in g.items() if k in QUALIFIERS}

    sentence = L["label"]
    if L["certainty"] in ("confirmed", "labelled", "guess"):
        sentence = f"{L['label'].split(' ', 1)[0]} {amount:,.0f} {L['label'].split(' ', 1)[-1]}" \
            if " " in L["label"] else f"{L['label']} ×{amount:,.0f}"
    if quals:
        sentence += " (" + ", ".join(f"{k}: {v}" for k, v in quals.items()) + ")"

    tactic = TACTICS.get(L.get("tactic") or "manual", TACTICS["manual"])
    return {
        "slot": int(slot) if str(slot).isdigit() else slot,
        "uid": g.get("UID"), "type": t,
        "amount": amount, "progress": prog, "remaining": remaining,
        "pct": (100.0 * prog / amount) if amount else None,
        "stars": int(g.get("Stars") or 0),
        "task": sentence,
        "certainty": L["certainty"], "basis": L["basis"], "stat": L.get("stat"),
        "candidates": L.get("candidates"),
        "qualifiers": quals,
        "tactic": L.get("tactic") or "manual",
        "tactic_label": tactic["label"],
        "tactic_risk": tactic.get("risk", "none"),
        "automatable": _automatable(tactic, L["certainty"]),
        "rate_per_h": rate,
        "eta_h": eta,
        "eta_source": ("your measured rate" if rate else
                       ("how long your last goals of this type took" if eta else None)),
        "stars_per_h": (g.get("Stars") or 0) / eta if eta else None,
        "live_read": seen,
    }


def _automatable(tactic, certainty):
    """May the runner work this goal unattended?

    A confirmed or hand-labelled type may be worked with any tactic. A *guess*
    may only be worked by a tactic that spends nothing and clicks nothing --
    idle farming against a wrong guess costs a dwell window and produces the
    observation that corrects it. Hatching against a wrong guess costs eggs.
    """
    if not tactic.get("automatable"):
        return False
    if certainty in ("confirmed", "labelled"):
        return True
    return certainty == "guess" and tactic.get("risk", "none") == "none"


def _rewards(rank_row, stars):
    """Which reward tiers this rank still owes, given the stars on the board."""
    out = []
    for r in (rank_row.get("rewards") or []):
        need = r.get("StarsRequired")
        item = ((r.get("Item") or {}).get("_data") or {})
        out.append({"stars_required": need, "claimed": need is not None and stars >= need,
                    "id": item.get("id"), "amount": item.get("_am"), "tier": item.get("tn")})
    return sorted(out, key=lambda x: (x["stars_required"] is None, x["stars_required"] or 0))


# --- the plan ---------------------------------------------------------------

def plan(force=False):
    """Order the board by stars per hour, and say what the runner can take.

    Stars are the currency of a rank, not goals — slot 4 is worth four times
    slot 1. So the ordering metric is stars per hour, not time to finish, and a
    long slot-4 goal correctly outranks a quick slot-1 one.
    """
    s = state(force=force)
    if s.get("error"):
        return s
    goals = [g for g in s["goals"] if g["remaining"] > 0]
    known = [g for g in goals if g["stars_per_h"]]
    unknown = [g for g in goals if not g["stars_per_h"]]
    known.sort(key=lambda g: -g["stars_per_h"])
    ordered = known + unknown

    auto = [g for g in ordered if g["automatable"]]
    tasks = []
    for i, g in enumerate(ordered, 1):
        tasks.append({
            "order": i, "slot": g["slot"], "task": g["task"], "stars": g["stars"],
            "remaining": g["remaining"], "eta_h": g["eta_h"],
            "stars_per_h": g["stars_per_h"], "certainty": g["certainty"],
            "tactic": g["tactic"], "tactic_label": g["tactic_label"],
            "automatable": g["automatable"],
            "why": _why(g),
        })
    total_eta = sum(g["eta_h"] for g in ordered if g["eta_h"]) or None
    return {
        "rank": s["rank"], "title": s["title"], "stars": s["stars"],
        "stars_left": s["stars_left"], "stars_on_the_board": s["stars_on_the_board"],
        "tasks": tasks,
        "runnable": [t["slot"] for t in tasks if t["automatable"]],
        "eta_h_all_four": total_eta,
        "enough": (s["stars_on_the_board"] >= (s["stars_left"] or 0)
                   if s["stars_left"] is not None else None),
        "note": _plan_note(s, auto),
    }


def _why(g):
    if g["automatable"]:
        note = g.get("tactic_label") or g["tactic"]
        if g["certainty"] == "guess":
            return (f"{note} — on a guess, but this tactic spends nothing, and the "
                    f"run either confirms type {g['type']} or disproves it")
        return note
    if g["tactic"] == "manual":
        return "needs menus; tracked here, done by you"
    return (f"type {g['type']} is still a guess and this tactic "
            f"{g.get('tactic_risk', 'has a cost')} — not run unattended")


def _plan_note(s, auto):
    if s.get("stars_left") is None:
        return "this rank publishes no star threshold"
    if not auto:
        return ("nothing on the board is automatable right now — either the types are "
                "still being learned, or all four need menus")
    return (f"{len(auto)} of {len(s['goals'])} goals can be worked without touching "
            f"a menu; {s['stars_left']} more star(s) to {s.get('next_title') or 'the next rank'}")


# --- the optional live clock ------------------------------------------------

GOAL_REGIONS = ["rank_goal_1", "rank_goal_2", "rank_goal_3", "rank_goal_4"]


def read_screen_progress():
    """Read the quest card's own numbers, if — and only if — it is calibrated.

    The API's `Progress` is authoritative and up to 30 minutes old. This closes
    that gap and nothing else: it never decides what a goal *is*, only how far
    along it is right now. With no calibration it returns `{"available": false}`
    and every caller falls back to the slower clock without a branch.
    """
    # Imported here, not at module scope: the vision plane pulls in numpy, and
    # the rank plane is otherwise stdlib-only. A board that reads fine without
    # a screen should not fail to import because of one.
    try:
        from . import screen
    except ImportError as exc:
        return {"available": False, "reason": f"vision plane unavailable ({exc})"}
    regions = screen.regions()
    have = [r for r in GOAL_REGIONS if r in regions]
    if not have:
        return {"available": False,
                "reason": "no rank_goal_* regions calibrated — running on the "
                          "30 min API clock, which is correct but stale"}
    try:
        frame, rect = screen.grab_window()
    except Exception as exc:
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    if frame is None:
        return {"available": False, "reason": "no Roblox window on screen"}
    slots, low = {}, []
    for name in have:
        r = screen.read_number(frame, regions[name])
        slot = name.rsplit("_", 1)[-1]
        if r.get("value") is None:
            low.append({"slot": slot, "reason": r.get("reason", "unreadable")})
            continue
        slots[slot] = r["value"]
    return {"available": bool(slots), "slots": slots, "unreadable": low,
            "regions": have}


# --- status -----------------------------------------------------------------

def status():
    lex = lexicon()
    by = {}
    for v in lex.values():
        by[v["certainty"]] = by.get(v["certainty"], 0) + 1
    last = _latest()
    return {
        "types": len(lex),
        "certainty": by,
        "confirmed": [{"type": v["type"], "label": v["label"], "stat": v["stat"]}
                      for v in lex.values() if v["certainty"] == "confirmed"],
        "snapshots": db.one("SELECT COUNT(*) n FROM rank_snap")["n"],
        "last_snapshot": last["taken"] if last else None,
        "goals_tracked": db.one("SELECT COUNT(*) n FROM goal_done")["n"],
        "goals_completed_observed": db.one(
            "SELECT COUNT(*) n FROM goal_done WHERE outcome='completed'")["n"],
        "screen": read_screen_progress(),
        "tactics": TACTICS,
    }
