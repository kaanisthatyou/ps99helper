"""The maze tier: rate, and time-to-target.

SPEC 9.2 lists **Maze Progress tier** as absent from the API *and* absent from
the log -- vision only. So every number in this module starts life as a
screenshot of the HUD banner read through the glyph atlas, and the module's
whole job is to turn a sparse and occasionally-wrong series of those into two
answers worth trusting: how fast the tier is climbing, and when it reaches a
target.

Three decisions carry the accuracy:

- **Only organic rises count.** `maze_keeper` presses the tier *down* on
  purpose. A reading of 325,000 after one of 373,914 is the tool working, not
  -48,914 of progress. The mirror of that is worse and less obvious: when the
  selector snaps back to the latest tier, 325,000 -> 373,914 looks like a
  colossal gain. So every reading records whether it was taken *after a press*,
  and any interval with one at either end is dropped whole -- its seconds as
  well as its gain, since keeping the seconds alone would deflate the rate just
  as badly. What is left is the tier moving on its own, which is the only thing
  an ETA can be built on.

- **Only active time counts.** Elapsed wall clock between two readings taken
  either side of a night's sleep says nothing about the rate. Gaps longer than
  `IDLE_GAP_S` are dropped from the denominator, so the answer is "how long of
  *playing*", which is the question actually being asked. The wall-clock date
  is then projected from that, and both numbers are reported.

- **Per run is the sturdier rate.** The log gives the run count away for free
  (2.2) and a run is the unit the tier actually advances in. Tiers-per-run does
  not care how long the client was shut, so when the timestamps are thin the
  estimate falls back to it and says that it did.

Sparse data is reported as sparse. An ETA from two readings ten seconds apart
is arithmetic, not a forecast, and this module says which one it is handing you
rather than printing a confident date either way.
"""
from datetime import datetime, timedelta, timezone

from . import db

# A gap longer than this is "the game was not running", not "slow progress".
IDLE_GAP_S = 20 * 60

# Below this much measured play, the per-hour rate is noise and the per-run
# rate does the work instead.
MIN_ACTIVE_S = 5 * 60


def _now():
    return datetime.now(timezone.utc)


def record(tier, confidence=None, runs=None, source="keeper"):
    """Store one reading of the banner. Consecutive duplicates are dropped.

    Duplicates are dropped rather than stored because the keeper reads the
    banner several times a minute while it presses; keeping all of them would
    make the series mostly flat noise, and `seconds_per_step` -- the number the
    ETA leans on -- is measured between *changes*.
    """
    try:
        tier = float(tier)
    except (TypeError, ValueError):
        return {"stored": False, "why": "not a number"}
    if tier <= 0:
        return {"stored": False, "why": "not a tier"}
    last = db.one("SELECT tier FROM tier_reads ORDER BY id DESC LIMIT 1")
    if last and float(last["tier"]) == tier:
        return {"stored": False, "why": "unchanged", "tier": tier}
    db.ex("INSERT INTO tier_reads(ts,tier,confidence,runs,source) VALUES(?,?,?,?,?)",
          (_now().isoformat(), tier, confidence, runs, source))
    return {"stored": True, "tier": tier}


def series(limit=400):
    rows = db.q("SELECT ts, tier, confidence, runs, source FROM tier_reads"
                " ORDER BY id DESC LIMIT ?", (limit,))
    return list(reversed(rows))


def _parse(ts):
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def rate(limit=400):
    """Tiers per hour of play, and tiers per run, from the stored readings."""
    rows = series(limit)
    pts = [(t, float(r["tier"]), r.get("runs"), r.get("source"))
           for r in rows for t in [_parse(r["ts"])] if t]
    if len(pts) < 2:
        return {"samples": len(pts), "note": "not enough readings yet — the keeper "
                                             "stores one every time the banner changes",
                "tier": (pts[-1][1] if pts else None), "keeper_adjusted": 0}

    gained = 0.0                 # sum of rises only
    active_s = 0.0               # wall clock, minus the gaps where nothing ran
    steps = []                   # seconds between consecutive rises
    run_gain = 0.0
    runs_seen = 0
    adjusted = 0
    for (t0, v0, r0, s0), (t1, v1, r1, s1) in zip(pts, pts[1:]):
        gap = (t1 - t0).total_seconds()
        if gap <= 0 or gap > IDLE_GAP_S:
            continue
        if "press" in (s0, s1):
            # One end of this interval is where the keeper *put* the tier, not
            # where the game had it. Dropping it from the numerator alone would
            # still leave its seconds in the denominator and quietly deflate the
            # rate, so the interval goes whole -- time and all.
            adjusted += 1
            continue
        active_s += gap
        if v1 > v0:
            gained += v1 - v0
            steps.append(gap)
            if r0 is not None and r1 is not None and r1 > r0:
                run_gain += v1 - v0
                runs_seen += r1 - r0

    rises = [v1 - v0 for (_, v0, _, s0), (_, v1, _, s1) in zip(pts, pts[1:])
             if v1 > v0 and "press" not in (s0, s1)]
    per_hour = (gained / (active_s / 3600.0)) if active_s >= MIN_ACTIVE_S and gained else None
    return {
        "samples": len(pts),
        "tier": pts[-1][1],
        "first_seen": pts[0][0].isoformat(),
        "last_seen": pts[-1][0].isoformat(),
        "gained": gained,
        "active_s": round(active_s, 1),
        "per_hour": per_hour,
        "per_run": (run_gain / runs_seen) if runs_seen else None,
        "runs_measured": runs_seen,
        "step_size": (sum(rises) / len(rises)) if rises else None,
        "seconds_per_step": (sum(steps) / len(steps)) if steps else None,
        "steps_measured": len(steps),
        "keeper_adjusted": adjusted,
    }


def eta(target=400_000, limit=400, run_seconds=None):
    """When the tier reaches `target`, and by which of the two rates.

    `run_seconds` is the median run duration from the log (2.2). When the
    per-hour rate is too thin to trust, tiers-per-run times seconds-per-run is
    the better estimate, and the caller is told which one it got.
    """
    r = rate(limit)
    out = dict(r)
    out["target"] = float(target)
    tier = r.get("tier")
    if tier is None:
        out["note"] = "no tier reading yet — run maze_keeper, or test-read the " \
                      "'maze_tier' region on the Calibrate card"
        return out
    remaining = float(target) - tier
    out["remaining"] = remaining
    if remaining <= 0:
        out["note"] = f"already past tier {float(target):,.0f}"
        out["hours"] = 0.0
        out["eta"] = _now().isoformat()
        return out

    per_hour, per_run = r.get("per_hour"), r.get("per_run")
    step = r.get("step_size")
    out["steps_remaining"] = (remaining / step) if step else None

    hours, basis = None, None
    if per_hour:
        hours, basis = remaining / per_hour, "measured play time"
    elif per_run and run_seconds:
        hours = (remaining / per_run) * (run_seconds / 3600.0)
        basis = f"{per_run:,.0f} tiers/run at a {run_seconds:,.0f}s run"
    elif r.get("seconds_per_step") and step:
        hours = (remaining / step) * (r["seconds_per_step"] / 3600.0)
        basis = "time between tier changes"

    out["hours"] = hours
    out["basis"] = basis
    if hours is None:
        out["note"] = ("not enough measured play to state a rate yet — leave the "
                       "keeper reading for a few runs")
        return out
    out["eta"] = (_now() + timedelta(hours=hours)).isoformat()
    # The ETA is in hours of *play*. Saying so is the difference between a
    # useful number and a wrong one for anybody who sleeps.
    out["note"] = (f"{hours:,.1f} h of play at {basis}"
                   + ("" if r.get("samples", 0) >= 8 else
                      f" — only {r.get('samples')} readings so far, treat it as a first guess"))
    return out


def clear():
    db.ex("DELETE FROM tier_reads")
    return {"cleared": True}
