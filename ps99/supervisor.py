"""The always-on core: tail -> parse -> telemetry -> watchdog -> ring buffer.

P0 and P1 share the log-tailing core and are close to one piece of work (8), so
they are one thread here. Everything else in the app reads this object's state.
"""
import threading
import time
from datetime import datetime, timezone

from . import archiver, bg_api, config, notify, rank, recorder, redact, runs, watchdog
from .logsrc import active_log, player_logs
from .parse import parse_filename

POLL_S = 1.0


class Supervisor:
    def __init__(self):
        self.lock = threading.RLock()
        self.analyzer = None
        self.watchdog = watchdog.Watchdog()
        self.ring = recorder.RingBuffer()
        self.thread = None
        self.stop_flag = threading.Event()
        self.log_name = None
        self.log_version = None
        self.started = None
        self.lines_seen = 0
        self.last_poll = None
        self.error = None
        self._fh = None
        self._pos = 0
        self._next_archive = 0.0
        self._next_hashscan = 0.0
        self._next_rank = 0.0
        self.rank_last = None

    # -- lifecycle ---------------------------------------------------------

    def start(self, backfill=True):
        if self.thread and self.thread.is_alive():
            return {"already": True}
        self.stop_flag.clear()
        self.started = datetime.now(timezone.utc).isoformat()
        self.thread = threading.Thread(target=self._loop, args=(backfill,), daemon=True)
        self.thread.start()
        return {"started": True}

    def stop(self):
        self.stop_flag.set()
        return {"stopped": True}

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    # -- the loop ----------------------------------------------------------

    def _attach(self, meta, backfill):
        """Open the active log. On attach we read it whole so the run history
        for the current session is complete, not just what arrives from now on."""
        import io
        self._close()
        self.log_name = meta["name"]
        self.log_version = meta["version"]
        self.analyzer = runs.Analyzer(meta["name"], meta["version"])
        self._fh = io.open(meta["path"], "r", encoding="utf-8", errors="replace")
        if backfill:
            for line in self._fh:
                self._consume(line.rstrip("\n"), quiet=True)
            self.analyzer.catalog.flush()
        else:
            self._fh.seek(0, 2)
        self._pos = self._fh.tell()

    def _close(self):
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    LEARN_HINTS = ("userid", "UserId", "Players.", "rbxuid", "users/", "UserName")

    def _consume(self, raw, quiet=False):
        self.lines_seen += 1
        # Harvest identifiers as they go past, so a mark saved an hour later is
        # scrubbed even when its window no longer contains the join line (7.3).
        if any(h in raw for h in self.LEARN_HINTS):
            redact.learn(raw)
        self.ring.push(raw)
        rec = self.analyzer.feed(raw)
        if rec is None or quiet:
            return
        alert = self.watchdog.on_event(rec)
        if alert:
            notify.queue_alert(alert)

    def _loop(self, backfill):
        try:
            while not self.stop_flag.is_set():
                self._tick(backfill)
                backfill = True
                time.sleep(POLL_S)
        except Exception as exc:                     # keep the UI alive on failure
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self._close()

    def _tick(self, backfill):
        with self.lock:
            meta = active_log()
            if not meta:
                self.error = "no Roblox Player log found -- is the client installed?"
                return
            if meta["name"] != self.log_name:
                self._attach(meta, backfill)         # new session -> new analyzer
            self.error = None
            if self._fh:
                while True:
                    line = self._fh.readline()
                    if not line:
                        break
                    if not line.endswith("\n"):
                        self._fh.seek(self._pos)     # partial write; retry next tick
                        break
                    self._pos = self._fh.tell()
                    self._consume(line.rstrip("\n"))
                self.analyzer.catalog.flush()
            self.last_poll = datetime.now(timezone.utc).isoformat()

            a = self.watchdog.check_hang(self.analyzer.since_last_maze(),
                                         self.analyzer.job_id)
            if a:
                notify.queue_alert(a)
            notify.maybe_flush()

            now = time.time()
            if config.settings()["archive_enabled"] and now >= self._next_archive:
                self._next_archive = now + 3600
                try:
                    archiver.archive_all()
                except OSError:
                    pass
            if config.settings().get("rank_watch") and now >= self._next_rank:
                # The upstream snapshot only refreshes on the player's own
                # cooldown, so this is the fastest cadence that ever returns a
                # new byte. It runs off-thread: a 60s HTTP timeout under the
                # supervisor lock would freeze the dashboard with it.
                self._next_rank = now + rank.POLL_S
                threading.Thread(target=self._poll_rank, daemon=True).start()
            hours = config.settings()["config_watch_hours"]
            if hours and now >= self._next_hashscan:
                self._next_hashscan = now + hours * 3600
                try:
                    bg_api.scan_hashes()
                except Exception:
                    pass

    def _poll_rank(self):
        """One rank snapshot. Every one of these is a chance to name a goal type."""
        try:
            self.rank_last = rank.snapshot()
            for got in (self.rank_last.get("learned") or []):
                notify.queue_alert({
                    "kind": "rank", "level": "info",
                    "text": f"goal type {got['type']} identified: {got['label']} "
                            f"(tracks {got['stat']})",
                    "ts": datetime.now(timezone.utc).isoformat()})
        except Exception as exc:
            self.rank_last = {"error": f"{type(exc).__name__}: {exc}"}

    def log_lag(self):
        """Seconds between the newest log line and now.

        Roblox buffers its writes, so this is never zero. Showing it stops a
        few seconds of client-side buffering from reading as a broken tailer.
        """
        iso = self.analyzer.last_line_iso if self.analyzer else None
        if not iso:
            return None
        from .parse import iso_to_dt
        dt = iso_to_dt(iso)
        if not dt:
            return None
        return round((datetime.now(timezone.utc) - dt).total_seconds(), 1)

    # -- state for the UI --------------------------------------------------

    def snapshot(self):
        with self.lock:
            if not self.analyzer:
                return {"running": self.running(), "log": None, "error": self.error,
                        "stats": {"runs": 0}, "alerts": self.watchdog.active()}
            st = self.analyzer.stats()
            cur = self.analyzer.current
            return {
                "running": self.running(),
                "error": self.error,
                "log": {"name": self.log_name, "version": self.log_version,
                        "lines": self.lines_seen, "last_poll": self.last_poll},
                "session": {"job_id": self.analyzer.job_id,
                            "has_access_code": bool(self.analyzer.access_code),
                            "user_id": self.analyzer.user_id,
                            "machine_tiers": self.analyzer.machine_tiers},
                "current_run": ({"index": cur["maze_index"],
                                 "elapsed_s": self.analyzer.since_last_maze(),
                                 "stuck_room2": cur["stuck_room2"],
                                 "unreachable": cur["unreachable"],
                                 "recovered": cur["recovered"]} if cur else None),
                "stats": st,
                "yield": runs.yield_chain(st),
                "alerts": self.watchdog.active(),
                "feed": list(reversed(self.analyzer.human_feed[-80:])),
                "log_lag_s": self.log_lag(),
                "recent": list(reversed(self.analyzer.recent[-25:])),
                "novel": list(reversed(self.analyzer.novel[-25:])),
                "ring_lines": len(self.ring.buf),
                "rejoin": watchdog.rejoin_uri(self.analyzer.job_id),
            }

    def run_table(self, limit=400):
        with self.lock:
            if not self.analyzer:
                return []
            return [{"index": r["maze_index"], "iso": r["started_iso"],
                     "duration_s": r["duration_s"], "stuck_room2": r["stuck_room2"],
                     "unreachable": r["unreachable"], "recovered": r["recovered"],
                     "prize_room": r["prize_room"], "eternal_restart": r["eternal_restart"]}
                    for r in self.analyzer.runs[-limit:]]


SUP = Supervisor()


def available_logs():
    out = []
    for m in player_logs():
        meta = parse_filename(m["name"]) or {}
        out.append({**m, "started": m["started"], "version": meta.get("version")})
    return out
