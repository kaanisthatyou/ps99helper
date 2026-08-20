"""2.2 - run telemetry.

A run is the interval between two `load instance module FiestaMaze` lines. The
maze counter increments once per run, not per room, so loads map 1:1 to runs.

The headline number the whole app exists to move: time lost against the p10
floor, split into per-run spread (unreachable, inside BIG Games' pathing) and
hangs (recoverable, ~6 per 5.5h, worth ~20 minutes).
"""
import math
from datetime import datetime, timezone

from . import config, db, feed
from .parse import parse_line
from .shapes import ShapeCatalog, shape_of

# A hang is exactly what the P0 watchdog would fire on: a run that outlives the
# no-maze-load threshold. Defining it any other way makes the two disagree.


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return sorted_vals[int(k)]
    return sorted_vals[lo] * (hi - k) + sorted_vals[hi] * (k - lo)


class Analyzer:
    """Feed it lines in order. Used identically for batch ingest and live tail."""

    def __init__(self, session_id, version="", catalog=None, persist=True):
        self.session_id = session_id
        self.version = version
        self.persist = persist
        self.catalog = catalog or ShapeCatalog(version)
        self.runs = []
        self.current = None
        self.last_maze_rel = None
        self.last_line_rel = 0.0
        self.last_line_iso = None
        self.novel = []
        self.counts = {}
        self.job_id = None
        self.access_code = None
        self.user_id = None
        self.machine_tiers = {}
        self.recent = []       # tail of interesting events for the Live tab
        self.human_feed = []   # humanised lines (5.2 readability, not raw log)
        # 6.5 -- the diagnostic tallies. Each of these is a distribution the raw
        # counts cannot express: *which* stall reason, *which* remote overflowed,
        # *which* zone refused a teleport.
        self.diag = {
            "stall_reason": {}, "stall_instance": {}, "stall_seconds": [],
            "empty_cause": {}, "room_stalls": {}, "zones": {},
            "teleport_blocked": {}, "remote_dropped": {}, "disconnect_codes": {},
            "asset_fail": {}, "migration": {}, "machine_rows": {},
            "prize_rooms": {}, "stray_items": {}, "early_aborts": 0,
            "portal_taken": 0, "sessions": 0,
        }

    # -- run bookkeeping ---------------------------------------------------

    def _close_run(self, rel):
        if self.current is None:
            return
        r = self.current
        r["duration_s"] = round(rel - r["started_rel"], 3)
        r["ended_rel"] = rel
        self.runs.append(r)
        self._push_feed(feed.run_finished(
            r["maze_index"], r["duration_s"], config.settings()["floor_s"],
            config.settings()["hang_threshold_s"]), self.last_line_iso)
        if self.persist:
            db.ex(
                "INSERT INTO runs(session_id,maze_index,started_iso,started_rel,duration_s,"
                "ended_rel,stuck_room2,unreachable,recovered,prize_room,eternal_restart,hang,log_file)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.session_id, r["maze_index"], r["started_iso"], r["started_rel"],
                 r["duration_s"], r["ended_rel"], r["stuck_room2"], r["unreachable"],
                 r["recovered"], r["prize_room"], r["eternal_restart"], 0, self.session_id),
            )
        self.current = None

    def _open_run(self, rec):
        idx = (self.runs[-1]["maze_index"] + 1) if self.runs else 1
        self.current = {
            "maze_index": idx, "started_iso": rec["iso"], "started_rel": rec["rel"],
            "duration_s": None, "ended_rel": None, "stuck_room2": 0, "unreachable": 0,
            "recovered": 0, "prize_room": 0, "eternal_restart": 0,
        }

    # -- ingest ------------------------------------------------------------

    def feed(self, raw: str):
        rec = parse_line(raw)
        if rec is None:
            return None
        self.last_line_rel = rec["rel"]
        self.last_line_iso = rec["iso"]

        sh = shape_of(rec)
        if self.catalog.observe(sh, rec["msg"]) and not self.catalog.is_baseline(sh):
            self.novel.append({"iso": rec["iso"], "shape": sh, "sample": rec["msg"][:300]})
            self.novel = self.novel[-200:]

        kind = rec["kind"]
        if not kind:
            return rec
        self.counts[kind] = self.counts.get(kind, 0) + 1
        f = rec["fields"]
        self._diagnose(kind, f)

        if kind == "maze_load":
            self._close_run(rec["rel"])
            self._open_run(rec)
            self.last_maze_rel = rec["rel"]
        elif self.current is not None:
            if kind == "stuck_room" and f.get("room") == "2":
                self.current["stuck_room2"] += 1
            elif kind == "stray_breakable" and f.get("reason") == "occupied but NOT BUILT":
                self.current["unreachable"] += 1
            elif kind == "recovered_room":
                self.current["recovered"] += 1
            elif kind == "prize_portal":
                self.current["prize_room"] += 1
            elif kind == "eternal_restart":
                self.current["eternal_restart"] += 1

        if kind == "join":
            self.job_id = f.get("jobid")
        elif kind == "access_code":
            self.access_code = f.get("code")
        elif kind == "join_loadtime":
            self.user_id = f.get("userid")
        elif kind == "machine_tier":
            self.machine_tiers[f.get("tier")] = f.get("asset")

        if kind in ("stuck_room", "prize_portal", "eternal_restart", "disconnect",
                    "not_farmable", "join", "machine_tier", "prize_leave",
                    "autotap_stall", "teleport_blocked", "disconnect_code",
                    "machine_row_cloned", "portal_taken", "migration"):
            self.recent.append({"iso": rec["iso"], "rel": rec["rel"], "kind": kind, "fields": f})
            self.recent = self.recent[-100:]

        idx = self.current["maze_index"] if self.current else None
        self._push_feed(feed.humanise(rec, idx), rec["iso"], kind)

        if self.persist and kind in ("prize_portal", "eternal_restart", "disconnect",
                                     "not_farmable", "join", "machine_tier",
                                     "autotap_stall", "disconnect_code",
                                     "machine_row_cloned"):
            db.ex("INSERT INTO events(session_id,ts_iso,ts_rel,kind,detail) VALUES(?,?,?,?,?)",
                  (self.session_id, rec["iso"], rec["rel"], kind, str(f)))
        return rec

    # -- 6.5 diagnostics ---------------------------------------------------

    def _diagnose(self, kind, f):
        """Tally the distributions behind the counters.

        `counts` says a thing happened N times; this says which flavour of it.
        Everything here is derived from fields the log already prints -- nothing
        is inferred, and a field the client stopped writing simply stops
        appearing rather than turning into a zero that reads as a measurement.
        """
        d = self.diag

        if kind == "autotap_stall":
            _bump(d["stall_reason"], f.get("reason"))
            _bump(d["stall_instance"], f.get("instance"))
            try:
                d["stall_seconds"].append(float(f.get("secs")))
                d["stall_seconds"] = d["stall_seconds"][-500:]
            except (TypeError, ValueError):
                pass

        elif kind == "stuck_room":
            _bump(d["room_stalls"], f.get("room"))
            zone = f.get("zone") or ""
            # zone reads M36_Room2: the maze id is per-run noise, the room is not.
            _bump(d["zones"], zone.split("_", 1)[-1] if "_" in zone else zone)
            seen, unre = f.get("seen"), f.get("unreachable")
            if seen is None:
                cause = "not reported"
            elif seen == "0":
                cause = "nothing generated"
            elif seen == unre:
                cause = "all walled off"
            else:
                cause = "partly reachable"
            _bump(d["empty_cause"], cause)

        elif kind == "stray_breakable":
            _bump(d["stray_items"], f.get("item"))
            idx = f.get("pathindex")
            if idx is not None and idx.isdigit() and int(idx) <= 5:
                d["early_aborts"] += 1

        elif kind == "prize_portal":
            _bump(d["prize_rooms"], f.get("room"))

        elif kind == "teleport_blocked":
            _bump(d["teleport_blocked"], f.get("dest"))

        elif kind == "remote_dropped":
            # The count is how many events that one line dropped, not one event.
            try:
                n = int(f.get("dropped") or 1)
            except (TypeError, ValueError):
                n = 1
            _bump(d["remote_dropped"], (f.get("remote") or "").rsplit(".", 1)[-1], n)

        elif kind == "disconnect_code":
            _bump(d["disconnect_codes"], f.get("code"))

        elif kind == "asset_fail":
            why = (f.get("why") or "unspecified").split(".")[0][:60]
            _bump(d["asset_fail"], why)

        elif kind == "migration":
            _bump(d["migration"], (f.get("msg") or "")[:60])

        elif kind in ("machine_tier", "machine_row_cloned"):
            row = f.get("row")
            if row:
                _bump(d["machine_rows"], row)

        elif kind == "portal_taken":
            d["portal_taken"] += 1

        elif kind == "play_session":
            d["sessions"] += 1

    def diagnostics(self):
        """The Diagnostics pane's whole payload, sorted and trimmed."""
        d = self.diag
        secs = sorted(d["stall_seconds"])
        return {
            "stall": {
                "reasons": _top(d["stall_reason"]),
                "instances": _top(d["stall_instance"]),
                "count": len(d["stall_seconds"]),
                "median_s": round(percentile(secs, .5), 1) if secs else None,
                "max_s": round(secs[-1], 1) if secs else None,
                # The stall detector fires at a fixed 20s, so lost time is the
                # count times that floor -- a lower bound, never an estimate.
                "lost_min": round(sum(secs) / 60, 1) if secs else 0.0,
            },
            "empty_rooms": {"causes": _top(d["empty_cause"]),
                            "rooms": _top(d["room_stalls"]),
                            "zones": _top(d["zones"], 12)},
            "stray": {"items": _top(d["stray_items"], 12),
                      "early_aborts": d["early_aborts"]},
            "prize_rooms": _top(d["prize_rooms"], 12),
            "teleport_blocked": _top(d["teleport_blocked"], 12),
            "remote_dropped": _top(d["remote_dropped"]),
            "disconnect_codes": _top(d["disconnect_codes"]),
            "asset_fail": _top(d["asset_fail"], 8),
            "migration": _top(d["migration"], 8),
            "machine_rows": _top(d["machine_rows"]),
            "portal_taken": d["portal_taken"],
            "sessions": d["sessions"],
            "counts": dict(sorted(self.counts.items(), key=lambda kv: -kv[1])),
        }

    def feed_many(self, lines):
        for ln in lines:
            self.feed(ln)
        self.catalog.flush()

    def _push_feed(self, entry, iso, kind=None):
        if not entry:
            return
        entry["iso"] = iso
        entry["kind"] = kind or entry["icon"]
        self.human_feed.append(entry)
        self.human_feed = self.human_feed[-300:]

    # -- derived numbers ---------------------------------------------------

    def since_last_maze(self):
        if self.last_maze_rel is None:
            return None
        return round(self.last_line_rel - self.last_maze_rel, 1)

    def stats(self):
        return summarise(self.runs, self.counts, self.since_last_maze())


def _bump(bucket, key, n=1):
    if key in (None, ""):
        key = "unspecified"
    bucket[key] = bucket.get(key, 0) + n


def _top(bucket, limit=8):
    return [{"name": k, "count": v} for k, v in
            sorted(bucket.items(), key=lambda kv: -kv[1])[:limit]]


def summarise(runs, counts=None, since_last=None):
    d = sorted(r["duration_s"] for r in runs if r.get("duration_s"))
    counts = counts or {}
    if not d:
        return {"runs": 0, "counts": counts, "since_last_maze_s": since_last}
    floor = config.settings()["floor_s"]
    p = {k: round(percentile(d, v), 1) for k, v in
         (("p10", .10), ("p25", .25), ("median", .50), ("p75", .75), ("p90", .90))}
    total = sum(d)
    lost = sum(max(0.0, x - floor) for x in d)
    hang_cut = float(config.settings()["hang_threshold_s"])
    hangs = [x for x in d if x >= hang_cut]
    hang_lost = sum(x - floor for x in hangs)
    return {
        "runs": len(d),
        "min": round(d[0], 1), "max": round(d[-1], 1),
        "mean": round(total / len(d), 1),
        **p,
        "floor_s": floor,
        "total_min": round(total / 60, 1),
        "lost_min": round(lost / 60, 1),
        "lost_pct": round(lost / total * 100, 1) if total else 0.0,
        "hang_cut_s": round(hang_cut, 1),
        "hangs": len(hangs),
        "hang_lost_min": round(hang_lost / 60, 1),
        "hang_share_pct": round(hang_lost / lost * 100, 1) if lost else 0.0,
        "spread_lost_min": round((lost - hang_lost) / 60, 1),
        "hang_durations": [round(x, 1) for x in sorted(hangs, reverse=True)[:10]],
        "counts": counts,
        "since_last_maze_s": since_last,
        # 6.5 -- rates that predict failure rather than report it
        "recovered_per_run": round(counts.get("recovered_room", 0) / len(d), 2),
        "stuck_per_run": round(counts.get("stuck_room", 0) / len(d), 2),
        "unreachable_per_run": round(counts.get("stray_breakable", 0) / len(d), 2),
        "prize_rooms": counts.get("prize_portal", 0),
        "prize_rate_pct": round(counts.get("prize_portal", 0) / len(d) * 100, 2),
    }


def yield_chain(stats, coins_per_run=None, egg_cost=300):
    """5.3 - the panel that justifies the app.

    run cadence -> coins/hour -> eggs/hour -> expected pets/hour, and what the
    lost minutes cost in eggs.
    """
    if not stats.get("runs"):
        return {}
    mean = stats["mean"]
    runs_per_hour = 3600.0 / mean if mean else 0
    ideal_per_hour = 3600.0 / stats["floor_s"] if stats["floor_s"] else 0
    out = {
        "runs_per_hour": round(runs_per_hour, 1),
        "ideal_runs_per_hour": round(ideal_per_hour, 1),
        "runs_lost_per_hour": round(ideal_per_hour - runs_per_hour, 1),
    }
    if coins_per_run:
        coins_h = runs_per_hour * coins_per_run
        ideal_h = ideal_per_hour * coins_per_run
        out.update({
            "coins_per_hour": round(coins_h),
            "eggs_per_hour": round(coins_h / egg_cost, 1),
            "eggs_lost_per_hour": round((ideal_h - coins_h) / egg_cost, 2),
        })
    return out


def ingest_file(path, persist=True, session_id=None):
    """Batch-analyse one historical log. Idempotent per session_id."""
    from .logsrc import read_all
    from pathlib import Path
    from .parse import parse_filename
    name = Path(path).name
    meta = parse_filename(name) or {}
    sid = session_id or name
    if persist:
        db.ex("DELETE FROM runs WHERE session_id=?", (sid,))
        db.ex("DELETE FROM events WHERE session_id=?", (sid,))
    a = Analyzer(sid, meta.get("version", ""), persist=persist)
    a.feed_many(read_all(path))
    # The trailing run is still in flight -- closing it would invent a short run.
    a.catalog.flush()
    return a


def utc_now():
    return datetime.now(timezone.utc).isoformat()
