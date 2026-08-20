"""5.1 - hang watchdog. P0, no vision, no auth.

Six interventions recover twenty minutes per 5.5h session (2.2). That is the
single highest-leverage number in the project, and it needs nothing but the log.

Four detectors:
  hang        - no `load instance module FiestaMaze` for hang_threshold_s
  room2       - the 68/68 `STUCK empty room 2` signature (2.3), room-specific
  unreachable - `occupied but NOT BUILT` at a low pathIndex: an early-abort
                signal that lands seconds into a run (6.6)
  damage      - `[AutoTap:Stall] no confirmed damage for Ns`, the game's own
                statement that your pets are hitting nothing. Distinct from a
                hang: the maze keeps loading, it just earns nothing while it
                does, so no other detector sees it.

Alerts are advisory by default. Actuation stays behind a setting because
anything in that plane carries ToS risk (7.6).
"""
import time
import urllib.parse
from datetime import datetime, timezone

from . import config
from .redact import redact

# 6.6 -- an unreachable Vault found this early means the run is already degraded
EARLY_PATH_INDEX = 5

# AutoTap re-prints its stall line roughly every 20s while the condition holds.
# One alert per condition, not one per line, so a two-minute stall is one entry.
DAMAGE_STALL_COOLDOWN_S = 120


def _now():
    return datetime.now(timezone.utc).isoformat()


class Watchdog:
    def __init__(self):
        self.alerts = []
        self.last_hang_alert = 0.0
        self.room2_streak = 0
        self.last_room2_maze = None
        self.interventions = 0
        self.armed = True
        self.last_damage_alert = 0.0

    # -- alert plumbing ----------------------------------------------------

    def _emit(self, level, kind, text, extra=None):
        a = {"ts": _now(), "level": level, "kind": kind,
             "text": redact(text), "extra": extra or {}, "acked": False}
        self.alerts.append(a)
        self.alerts = self.alerts[-100:]
        return a

    def active(self):
        return [a for a in self.alerts if not a["acked"]]

    def ack_all(self):
        for a in self.alerts:
            a["acked"] = True

    # -- detectors ---------------------------------------------------------

    def check_hang(self, since_last_maze_s, job_id=None):
        """Fire once per stall, not once per poll."""
        if since_last_maze_s is None:
            return None
        thr = config.settings()["hang_threshold_s"]
        if since_last_maze_s < thr:
            self.last_hang_alert = 0.0
            return None
        if self.last_hang_alert and time.time() - self.last_hang_alert < thr:
            return None
        self.last_hang_alert = time.time()
        self.interventions += 1
        return self._emit(
            "critical", "hang",
            f"No maze load for {since_last_maze_s:.0f}s (threshold {thr}s) -- run is hung.",
            {"since_s": since_last_maze_s, "rejoin": rejoin_uri(job_id) if job_id else None,
             "suggest": "rejoin same server"},
        )

    def on_event(self, rec):
        """Feed every parsed event; returns an alert or None."""
        kind, f = rec.get("kind"), rec.get("fields", {})
        if kind == "maze_load":
            self.room2_streak = 0
            return None
        if kind == "stuck_room" and f.get("room") == "2":
            maze = f.get("maze")
            if maze != self.last_room2_maze:
                self.last_room2_maze = maze
                self.room2_streak += 1
            if self.room2_streak >= config.settings()["stuck_room2_threshold"]:
                self.room2_streak = 0
                return self._emit(
                    "warn", "room2",
                    f"Room 2 stalled on {config.settings()['stuck_room2_threshold']} "
                    f"consecutive mazes (zone {f.get('zone')}). This is the 68/68 "
                    "generation defect, not a generic stall.",
                    {"zone": f.get("zone"), "maze": maze})
        if kind == "stray_breakable" and f.get("reason") == "occupied but NOT BUILT":
            pi = f.get("pathindex")
            if pi is not None and int(pi) <= EARLY_PATH_INDEX:
                return self._emit(
                    "info", "unreachable_early",
                    f"{f.get('item')} unreachable at pathIndex={pi} -- early-abort candidate.",
                    {"item": f.get("item"), "path_index": int(pi)})
        if kind == "autotap_stall":
            now = time.time()
            if now - self.last_damage_alert < DAMAGE_STALL_COOLDOWN_S:
                return None
            self.last_damage_alert = now
            why = {"no-breakable": "nothing spawned in range",
                   "outside-breakable-zone": "the character is outside the "
                                             "breakable zone"}.get(f.get("reason"),
                                                                   f.get("reason"))
            return self._emit(
                "warn", "damage_stall",
                f"No damage landed for {f.get('secs')}s in {f.get('instance')} "
                f"-- {why}. Runs keep loading but earn nothing.", f)
        if kind == "disconnect":
            return self._emit("critical", "disconnect",
                              "Client reported a disconnect.", {})
        if kind == "not_farmable":
            return self._emit("warn", "not_farmable",
                              f"Room {f.get('room')} never became farmable in {f.get('secs')}s.", f)
        return None


def rejoin_uri(job_id, place_id=config.PLACE_ID):
    """5.1 - relaunch straight back into the same server instance."""
    if not job_id:
        return None
    return (f"roblox://experiences/start?placeId={place_id}"
            f"&gameInstanceId={job_id}")


def private_server_uri(access_code, place_id=config.PLACE_ID):
    """The accessCode is a join credential (7.3): used locally, never exported."""
    if not access_code:
        return None
    return ("https://www.roblox.com/games/start?placeId="
            f"{place_id}&accessCode={urllib.parse.quote(access_code)}&linkCode="
            f"{urllib.parse.quote(access_code)}")
