"""The automation engine: routines as step machines with named recoveries.

Goal (the user's, verbatim in spirit): farm AFK, hop servers, find an item at a
price, walk up to the stand and buy it -- and *monitor* rather than babysit.

The honest shape of that problem, before any code:

| Piece | Plane | Confidence |
|---|---|---|
| pick + join a server | API + launch URI | **solid** — Roblox publishes the server list |
| confirm the join landed | client log | **solid** — the join line carries the jobId |
| know what an item is worth | API + price tape | **solid** — already built |
| **find who is selling it now** | **screen only** | **the weak link** |
| read the price off the stand | screen only | needs a taught glyph atlas |
| walk to the stand | input + screen | no position data exists; vision-guided |
| confirm the purchase | inventory diff | solid, but lags a refresh cooldown |

The fourth row is the one that decides the design. **There is no live-listings
endpoint.** The public API exposes booth *history* -- completed sales with a
price and a timestamp -- and nothing about what is on a stand right now. So the
buy path cannot be driven from data; it has to read the plaza. Everything above
that line is reliable, everything below it is vision, and the engine is built so
the reliable parts never depend on the unreliable ones.

**Obstacles are first-class.** Every step declares what to do when it fails --
retry, recover, rehop, or abort -- because the failure modes here are ordinary
and constant: a join bounces, the window loses focus, a dialog eats a click, a
stand is gone by the time we walk to it. A step machine that treats those as
exceptions spends its life crashed. This one treats them as transitions.

**Two things the engine will not do.**

- *Guess a price.* If the glyph atlas is untaught or a digit scores low, the
  routine skips that stand. A misread digit is an order of magnitude, and this
  module spends currency.
- *Hide itself.* No timing obfuscation, no injection, no anti-detection. Roblox
  prohibits automation regardless of method (7.6) — this belongs on an alt, not
  on the account holding the inventory. The rails in `hid.py` exist to stop the
  automation hurting *you*; they are not a disguise.
"""
import threading
import time
import traceback
from datetime import datetime, timezone

from . import config, db, hid, market, rank, screen, servers, tape, tiers

# --- outcomes ---------------------------------------------------------------

OK, RETRY, RECOVER, REHOP, SKIP, ABORT = "ok", "retry", "recover", "rehop", "skip", "abort"


class Ctx:
    """Everything a step can see, plus the budget it must respect."""

    def __init__(self, session, run_id, opts, emit):
        self.s = session
        self.run_id = run_id
        self.opts = opts
        self.emit = emit
        self.frame = None
        self.rect = None
        self.job_id = None
        self.spent = 0.0
        self.bought = []
        self.skipped = []
        self.hops = 0
        self.scanned = 0
        # rank_grind bookkeeping
        self.goal = None
        self.baseline = None
        self.baseline_at = None
        self.gained = 0.0
        self.stalls = 0
        self.dead = set()
        self.done_goals = 0
        # maze_keeper bookkeeping. `maze_step` is *learned*, not configured:
        # nothing publishes how far one press moves the level, so the routine
        # measures it and then refuses to press past the target.
        self.tier = None
        self.maze_step = None
        self.maze_settled = None
        self.presses = 0
        self.blind = 0
        # boss_breaker bookkeeping
        self.boss_target = None
        self.boss_hit = None
        self.keys_used = 0
        self.bosses = 0

    # -- vision helpers --
    def refresh_frame(self):
        self.frame, self.rect = screen.grab_window(self.opts.get("window_match", "Roblox"))
        return self.frame is not None

    def to_screen(self, cx, cy):
        """Window-relative fraction -> absolute pixel, for a click."""
        if not self.rect:
            return None
        l, t, r, b = self.rect
        return int(l + cx * (r - l)), int(t + cy * (b - t))

    # -- budget --
    def can_spend(self, amount):
        cap = self.opts.get("max_spend")
        if cap is None:
            return True
        return (self.spent + amount) <= cap

    def budget_left(self):
        cap = self.opts.get("max_spend")
        return None if cap is None else max(0.0, cap - self.spent)


class Step:
    """One transition. `fn(ctx)` returns an outcome constant, or (outcome, detail)."""

    def __init__(self, name, fn, attempts=3, on_fail=ABORT, timeout_s=60):
        self.name = name
        self.fn = fn
        self.attempts = attempts
        self.on_fail = on_fail
        self.timeout_s = timeout_s


class Routine:
    def __init__(self, name, steps, loop=False, preflight=None, describe=""):
        self.name = name
        self.steps = steps
        self.loop = loop
        self.preflight = preflight
        self.describe = describe


# --- the runner -------------------------------------------------------------

class Runner:
    def __init__(self):
        self.thread = None
        self.stop_flag = threading.Event()
        self.state = "idle"
        self.routine = None
        self.run_id = None
        self.started = None
        self.session = None
        self.ctx = None
        self.last = []
        self.error = None

    # -- lifecycle --
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, routine_name, opts=None):
        if self.running():
            return {"error": "a routine is already running"}
        r = ROUTINES.get(routine_name)
        if not r:
            return {"error": f"no routine named {routine_name!r}"}
        opts = {**DEFAULT_OPTS, **(opts or {})}

        pre = r.preflight(opts) if r.preflight else {"ok": True}
        if not pre.get("ok"):
            # Refuse at the door rather than failing halfway through a run with
            # the character standing in a plaza and the budget half spent.
            return {"error": "preflight failed", "blockers": pre.get("blockers", []),
                    "routine": routine_name}

        hid.KILL.clear()
        self.stop_flag.clear()
        self.error = None
        self.last = []
        self.session = hid.Session(
            dry_run=bool(opts["dry_run"]),
            max_events=int(opts["max_events"]),
            max_seconds=int(opts["max_seconds"]),
            require_foreground=bool(opts["require_foreground"]),
            window_match=opts.get("window_match", "Roblox"))
        now = datetime.now(timezone.utc).isoformat()
        cur = db.ex("INSERT INTO runs_auto(routine,started,dry_run,outcome)"
                    " VALUES(?,?,?,?)", (routine_name, now, int(opts["dry_run"]), "running"))
        self.run_id = cur.lastrowid
        self.routine = r
        self.started = now
        self.state = "running"
        self.ctx = Ctx(self.session, self.run_id, opts, self._emit)
        self.thread = threading.Thread(target=self._run, args=(r,), daemon=True)
        self.thread.start()
        return {"started": routine_name, "run_id": self.run_id,
                "dry_run": opts["dry_run"], "preflight": pre}

    def stop(self, reason="stopped by user"):
        self.stop_flag.set()
        hid.KILL.set()
        if self.session:
            self.session.aborted = reason
        return {"stopping": True, "reason": reason}

    # -- reporting --
    def _emit(self, step, state, detail=""):
        row = {"ts": datetime.now(timezone.utc).isoformat(), "step": step,
               "state": state, "detail": str(detail)[:400]}
        self.last.append(row)
        if len(self.last) > 300:
            del self.last[:100]
        try:
            db.ex("INSERT INTO steps_auto(run_id,ts,step,state,detail)"
                  " VALUES(?,?,?,?,?)", (self.run_id, row["ts"], step, state, row["detail"]))
        except Exception:
            pass

    def _finish(self, outcome, detail=""):
        self.state = outcome
        c = self.ctx
        try:
            db.ex("UPDATE runs_auto SET ended=?, outcome=?, detail=?, spent=?, acquired=?"
                  " WHERE id=?",
                  (datetime.now(timezone.utc).isoformat(), outcome, str(detail)[:400],
                   c.spent if c else 0, ", ".join(x["name"] for x in (c.bought if c else [])),
                   self.run_id))
        except Exception:
            pass

    # -- the loop --
    def _run(self, r):
        ctx = self.ctx
        try:
            passes = 0
            while True:
                if self.stop_flag.is_set():
                    self._emit("runner", "stopped", "stop requested")
                    return self._finish("stopped")
                passes += 1
                self._emit("runner", "pass", f"pass {passes}")
                outcome = self._one_pass(r, ctx)
                if outcome == ABORT:
                    return self._finish("aborted", self.error or "step aborted")
                if not r.loop:
                    return self._finish("done", f"{passes} pass(es)")
                if ctx.opts.get("max_passes") and passes >= ctx.opts["max_passes"]:
                    return self._finish("done", f"pass limit ({passes})")
                self.session.settle(float(ctx.opts.get("pass_gap_s", 3)))
        except hid.Aborted as exc:
            self.error = str(exc)
            self._emit("runner", "aborted", str(exc))
            self._finish("aborted", str(exc))
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit("runner", "error", traceback.format_exc(limit=3))
            self._finish("error", self.error)
        finally:
            self.state = self.state if self.state != "running" else "done"

    def _one_pass(self, r, ctx):
        i = 0
        while i < len(r.steps):
            step = r.steps[i]
            if self.stop_flag.is_set():
                return ABORT
            outcome, detail = self._one_step(step, ctx)
            if outcome == OK:
                i += 1
                continue
            if outcome == SKIP:
                self._emit(step.name, "skip", detail)
                i += 1
                continue
            if outcome == REHOP:
                self._emit(step.name, "rehop", detail)
                # restart the pass: the world changed under us
                return REHOP
            if outcome == ABORT:
                self.error = f"{step.name}: {detail}"
                return ABORT
            # Fail closed. An outcome we do not recognise must never fall through
            # to "advance to the next step" -- that is how a failed *join* ends
            # up followed by a *buy*, with the routine clicking in whatever
            # server it happens to be standing in.
            self.error = f"{step.name}: unhandled outcome {outcome!r} ({detail})"
            self._emit(step.name, "abort", self.error)
            return ABORT
        return OK

    def _one_step(self, step, ctx):
        for attempt in range(1, step.attempts + 1):
            if self.stop_flag.is_set():
                return ABORT, "stopped"
            try:
                self.session.check()
            except hid.Aborted as exc:
                return ABORT, str(exc)
            started = time.time()
            try:
                res = step.fn(ctx)
            except hid.Aborted:
                raise
            except Exception as exc:
                res = (RETRY, f"{type(exc).__name__}: {exc}")
            outcome, detail = (res if isinstance(res, tuple) else (res, ""))
            took = round(time.time() - started, 1)
            if outcome == OK:
                self._emit(step.name, "ok", f"{detail} ({took}s)")
                return OK, detail
            if outcome in (SKIP, REHOP, ABORT):
                return outcome, detail
            self._emit(step.name, "retry", f"attempt {attempt}/{step.attempts}: {detail}")
            if outcome == RECOVER:
                _recover(ctx)
            self.session.settle(1.2)
        # attempts exhausted -> whatever the step declared
        return (step.on_fail, f"failed after {step.attempts} attempts")

    def snapshot(self):
        c = self.ctx
        return {
            "state": self.state,
            "running": self.running(),
            "routine": self.routine.name if self.routine else None,
            "run_id": self.run_id,
            "started": self.started,
            "error": self.error,
            "session": self.session.status() if self.session else None,
            "hid": hid.status(),
            "progress": {
                "hops": c.hops if c else 0,
                "scanned": c.scanned if c else 0,
                "bought": c.bought if c else [],
                "skipped": (c.skipped[-8:] if c else []),
                "spent": c.spent if c else 0,
                "budget_left": c.budget_left() if c else None,
                "goal": (c.goal if c else None),
                "gained": (c.gained if c else 0),
                "dropped": sorted(c.dead) if c else [],
                "goals_finished": (c.done_goals if c else 0),
                "tier": (c.tier if c else None),
                "keys_used": (c.keys_used if c else 0),
                "bosses": (c.bosses if c else 0),
                "tier_step": (c.maze_step if c else None),
                "presses": (c.presses if c else 0),
            },
            "steps": self.last[-40:],
        }


RUN = Runner()


def _recover(ctx):
    """The universal 'something unexpected is on screen' handler.

    Escape closes almost every PS99 panel. It is cheap, safe, and clears the
    most common obstacle: a dialog opened by a stray click that now swallows
    every subsequent one.
    """
    try:
        ctx.emit("recover", "act", "Esc to dismiss any open panel")
        ctx.s.tap("esc")
        ctx.s.settle(0.6)
    except hid.Aborted:
        raise
    except Exception:
        pass


# --- shared steps -----------------------------------------------------------

def step_focus(ctx):
    if ctx.s.dry_run:
        return OK, "dry run — skipping focus"
    if hid.roblox_foreground(ctx.opts.get("window_match", "Roblox")):
        return OK, "already foreground"
    if hid.focus_roblox(ctx.opts.get("window_match", "Roblox")):
        return OK, "focused Roblox"
    return RETRY, "could not bring Roblox to the foreground"


def step_frame(ctx):
    if not ctx.refresh_frame():
        return RETRY, "no Roblox window to capture"
    return OK, f"frame {ctx.frame.shape[1]}x{ctx.frame.shape[0]}"


def step_hop(ctx):
    """Pick an unvisited server, launch it, and confirm from the log."""
    pick = servers.pick(pages=int(ctx.opts.get("server_pages", 2)),
                        max_ping=int(ctx.opts.get("max_ping", 250)))
    srv = pick.get("server")
    if not srv:
        return RETRY, (f"no candidate server ({pick.get('candidates', 0)} of "
                       f"{pick.get('scanned', 0)} usable)")
    ctx.emit("hop", "act", f"joining {srv['job_id'][:8]}… "
                           f"({srv['playing']}/{srv['max']}, {srv['ping']}ms)")
    res = servers.launch(srv["job_id"], dry_run=ctx.s.dry_run)
    if res.get("error"):
        return RETRY, res["error"]
    ctx.job_id = srv["job_id"]
    ctx.hops += 1
    if ctx.s.dry_run:
        return OK, f"dry run — would join {srv['job_id'][:8]}…"
    conf = servers.confirm(srv["job_id"],
                           timeout_s=int(ctx.opts.get("join_timeout_s", 90)))
    if not conf.get("confirmed"):
        return RETRY, conf.get("reason", "join not confirmed")
    return OK, f"joined {srv['job_id'][:8]}… in {conf['waited_s']}s"


def step_settle_world(ctx):
    """Let the place finish loading before anything is clicked."""
    ctx.s.settle(float(ctx.opts.get("load_wait_s", 12)), jitter=0.1)
    return OK, "world settled"


# --- routine: AFK server hop -----------------------------------------------

def _pre_hop(opts):
    blockers = []
    if not screen.HAVE_PIL and not opts.get("dry_run"):
        blockers.append("Pillow missing — cannot capture the window")
    return {"ok": not blockers, "blockers": blockers,
            "note": "hopping needs no vision calibration"}


AFK_HOP = Routine(
    "afk_hop",
    [
        Step("focus", step_focus, attempts=3, on_fail=ABORT),
        Step("hop", step_hop, attempts=4, on_fail=ABORT),
        Step("load", step_settle_world, attempts=1, on_fail=SKIP),
        Step("dwell", lambda ctx: (ctx.s.settle(float(ctx.opts.get("dwell_s", 300))), OK)[1],
             attempts=1, on_fail=SKIP),
    ],
    loop=True, preflight=_pre_hop,
    describe="Hop to a fresh server, wait for it to load, idle, repeat. "
             "No vision, no clicking — the safest routine here.")


# --- routine: booth sniper --------------------------------------------------

def _pre_sniper(opts):
    """Refuse to arm unless everything the buy path needs actually exists."""
    blockers = []
    st = screen.status()
    if not st.get("can_read_prices"):
        miss = ", ".join(st.get("missing_glyphs") or []) or "all of them"
        blockers.append(f"glyph atlas is missing {miss} -- an untaught digit drops out "
                        f"of a price silently, so teach all ten in Calibrate")
    if "booth" not in (st.get("templates") or []):
        blockers.append("no 'booth' template — capture one from the plaza first")
    if not opts.get("watchlist"):
        blockers.append("watchlist is empty — nothing to shop for")
    if opts.get("max_spend") in (None, 0) and not opts.get("dry_run"):
        blockers.append("set a spend cap before running live")
    return {"ok": not blockers, "blockers": blockers,
            "note": "the buy path is vision-driven; every blocker above is a "
                    "calibration step, not a bug"}


def step_scan_booths(ctx):
    """Find candidate stands on screen, sweeping the camera if none are visible."""
    if not ctx.refresh_frame():
        return RETRY, "no frame"
    found = screen.find("booth", frame=ctx.frame, rect=ctx.rect,
                        threshold=float(ctx.opts.get("match_threshold", 0.78)))
    hits = found.get("hits") or []
    ctx.scanned += len(hits)
    if hits:
        ctx.booths = hits
        return OK, f"{len(hits)} stand(s) in view"
    sweeps = int(ctx.opts.get("camera_sweeps", 3))
    if getattr(ctx, "_sweeps", 0) >= sweeps:
        ctx._sweeps = 0
        return REHOP, "no stands found after a full sweep"
    ctx._sweeps = getattr(ctx, "_sweeps", 0) + 1
    ctx.emit("scan", "act", f"camera sweep {ctx._sweeps}/{sweeps}")
    ctx.s.look(400)
    ctx.s.settle(0.8)
    return RETRY, "sweeping"


def step_read_prices(ctx):
    """Read each visible stand's price, and refuse to guess."""
    region = screen.regions().get("booth_price")
    if not region:
        return ABORT, "no 'booth_price' region calibrated"
    if not ctx.refresh_frame():
        return RETRY, "no frame"
    reads = []
    for h in getattr(ctx, "booths", [])[:int(ctx.opts.get("max_stands", 6))]:
        r = screen.read_number(ctx.frame, region)
        if r.get("value") is None:
            ctx.skipped.append({"why": r.get("reason", "unreadable"), "at": h})
            continue
        reads.append({"price": r["value"], "confidence": r["confidence"], "at": h})
    ctx.reads = reads
    if not reads:
        return SKIP, "nothing readable on these stands"
    return OK, f"read {len(reads)} price(s)"


def step_evaluate(ctx):
    """Decide what is worth buying, against the tape and the watchlist."""
    wl = {w["item"]: w for w in ctx.opts.get("watchlist", [])}
    fair = {r["name"]: r for r in tape.prices(min_fills=2, limit=800)}
    idx = market.index()
    picks = []
    for r in getattr(ctx, "reads", []):
        name = r.get("item") or ctx.opts.get("assume_item")
        if not name or name not in wl:
            continue
        rule = wl[name]
        cap = rule.get("max_price")
        if cap is None:
            # fall back to a discount off observed value, never off nothing
            obs = (fair.get(name) or {}).get("vwap")
            rap = (idx.get(market.vkey(name)) or {}).get("rap")
            base = obs or rap
            if not base:
                ctx.skipped.append({"item": name, "why": "no fair value known"})
                continue
            cap = base * float(rule.get("discount", 0.7))
        if r["price"] > cap:
            ctx.skipped.append({"item": name, "why": f"{r['price']:,.0f} over cap {cap:,.0f}"})
            continue
        if not ctx.can_spend(r["price"]):
            return SKIP, f"budget exhausted (left {ctx.budget_left():,.0f})"
        picks.append({**r, "item": name, "cap": cap})
    ctx.picks = picks
    if not picks:
        return SKIP, "nothing under cap on these stands"
    return OK, f"{len(picks)} stand(s) worth buying"


def step_approach(ctx):
    """Walk toward the stand, keeping it centred, until the prompt appears.

    There is no position data of any kind without memory reads, so this is
    strictly closed-loop on pixels: face the target, step forward, look again.
    It is the least reliable step in the routine and it is bounded accordingly.
    """
    target = (getattr(ctx, "picks", []) or [None])[0]
    if not target:
        return SKIP, "nothing to approach"
    for attempt in range(int(ctx.opts.get("approach_steps", 8))):
        if not ctx.refresh_frame():
            return RETRY, "lost the frame"
        prompt = screen.find("interact", frame=ctx.frame, rect=ctx.rect, threshold=0.8)
        if prompt.get("hits"):
            return OK, f"interact prompt visible after {attempt} step(s)"
        cx = target["at"]["cx"]
        drift = cx - 0.5
        if abs(drift) > 0.06:
            ctx.s.look(int(drift * 900))          # turn toward it
            ctx.s.settle(0.3)
        ctx.s.hold("w", float(ctx.opts.get("step_hold_s", 0.55)))
        ctx.s.settle(0.4)
    return SKIP, "never reached an interact prompt — stand may be gone or blocked"


def step_buy(ctx):
    """Open the stand, confirm the price on the dialog, and commit."""
    target = (getattr(ctx, "picks", []) or [None])[0]
    if not target:
        return SKIP, "nothing to buy"
    ctx.s.tap("e")
    ctx.s.settle(1.0)
    if not ctx.refresh_frame():
        return RECOVER, "no frame after opening the stand"

    # Re-read the price *on the dialog*. The sign and the dialog can disagree,
    # and the dialog is the one that charges.
    region = screen.regions().get("confirm_price")
    if region:
        r = screen.read_number(ctx.frame, region)
        if r.get("value") is None:
            return RECOVER, f"cannot read the confirm price ({r.get('reason')}) — refusing to buy"
        if r["value"] > target["cap"]:
            return SKIP, f"dialog says {r['value']:,.0f}, over cap {target['cap']:,.0f}"
        target["price"] = r["value"]

    if not ctx.can_spend(target["price"]):
        return SKIP, "budget would be exceeded"

    btn = screen.find("buy_button", frame=ctx.frame, rect=ctx.rect, threshold=0.82)
    hits = btn.get("hits") or []
    if not hits:
        return RECOVER, "buy button not found on the dialog"

    if ctx.s.dry_run:
        ctx.emit("buy", "dry", f"would buy {target['item']} at {target['price']:,.0f}")
        ctx.bought.append({"name": target["item"], "price": target["price"], "dry": True})
        ctx.spent += target["price"]
        return OK, "dry run — purchase not sent"

    pos = ctx.to_screen(hits[0]["cx"], hits[0]["cy"])
    ctx.s.click(*pos)
    ctx.s.settle(1.5)
    ctx.spent += target["price"]
    ctx.bought.append({"name": target["item"], "price": target["price"], "dry": False})
    return OK, f"bought {target['item']} at {target['price']:,.0f}"


def step_verify(ctx):
    """Confirm against the inventory view -- the only ground truth we have.

    Lags the public refresh cooldown, so a miss here is 'not yet visible',
    never 'did not happen'.
    """
    if not ctx.bought:
        return SKIP, "nothing to verify"
    if ctx.s.dry_run:
        return OK, "dry run — nothing to verify"
    try:
        from . import pubapi
        slug = pubapi.self_slug()
        inv = pubapi.view(slug, "inventory", force=True) if slug else None
    except Exception as exc:
        return SKIP, f"inventory read failed: {type(exc).__name__}"
    if not inv:
        return SKIP, "inventory view not public — cannot verify purchases"
    names = {i.get("displayName") for i in (inv.get("items") or [])}
    last = ctx.bought[-1]["name"]
    return OK, ("confirmed in inventory" if last in names
                else "not visible yet (refresh cooldown) — treat as unconfirmed")


BOOTH_SNIPER = Routine(
    "booth_sniper",
    [
        Step("focus", step_focus, attempts=3, on_fail=ABORT),
        Step("hop", step_hop, attempts=3, on_fail=REHOP),
        Step("load", step_settle_world, attempts=1, on_fail=SKIP),
        Step("frame", step_frame, attempts=3, on_fail=REHOP),
        Step("scan", step_scan_booths, attempts=4, on_fail=REHOP),
        Step("read", step_read_prices, attempts=2, on_fail=SKIP),
        Step("evaluate", step_evaluate, attempts=1, on_fail=SKIP),
        Step("approach", step_approach, attempts=2, on_fail=SKIP),
        Step("buy", step_buy, attempts=2, on_fail=SKIP),
        Step("verify", step_verify, attempts=1, on_fail=SKIP),
    ],
    loop=True, preflight=_pre_sniper,
    describe="Hop, scan the plaza for stands, read prices, buy anything under "
             "your cap, verify against inventory. Needs vision calibration.")


# --- routine: rank grinder --------------------------------------------------
#
# The one routine here that is closed-loop on *data* rather than pixels. It
# picks the goal on the rank board worth the most stars per hour, works it with
# the tactic that goal's type implies, and then goes back to the API and asks
# whether the counter actually moved. That last step is the whole design:
#
#   - if the counter moved, the window is logged as evidence and the type gets
#     one observation closer to being confirmed;
#   - if it did not move twice running, the routine stops working that goal and
#     says the tactic does nothing for it, rather than idling for six hours in
#     a zone that was never going to advance it.
#
# Nothing is clicked in the `idle_farm` tactic. PS99 breaks, collects and banks
# on its own once pets are in range; what an AFK session actually needs is to
# not be idle-kicked and to be *watched*. So the input surface is one camera
# nudge every few minutes, and everything else is reading.


def _mins(seconds):
    """A duration a human reads at a glance -- seconds stay seconds."""
    return f"{seconds:.0f}s" if seconds < 90 else f"{seconds / 60:.0f} min"


def _pre_rank(opts):
    blockers = []
    try:
        p = rank.plan()
    except Exception as exc:
        return {"ok": False, "blockers": [f"rank plane unavailable: {exc}"]}
    if p.get("error"):
        blockers.append(p["error"])
    elif not p.get("runnable"):
        blockers.append("no goal on the board can be worked unattended — "
                        + (p.get("note") or ""))
    return {"ok": not blockers, "blockers": blockers,
            "note": "needs no vision calibration: the board, the progress and the "
                    "verification all come from the profile API"}


def step_pick_goal(ctx):
    """Take the best automatable goal off the board, skipping dead tactics."""
    p = rank.plan(force=False)
    if p.get("error"):
        return ABORT, p["error"]
    dead = getattr(ctx, "dead", set())
    for t in p["tasks"]:
        if not t["automatable"] or t["slot"] in dead:
            continue
        ctx.goal = t
        ctx.emit("pick", "act",
                 f"slot {t['slot']} · {t['task']} · {t['stars']}★ · {t['why']}")
        return OK, f"{t['task']} ({t['remaining']:,.0f} to go)"
    if p.get("tasks") and not p.get("runnable"):
        return ABORT, "nothing on the board is automatable"
    return ABORT, ("every automatable goal has been tried and none of them moved — "
                   "the tactics this rank needs are menu work")


def step_baseline(ctx):
    """Force a fresh read so the window is measured against a known number."""
    snap = rank.snapshot(force=True)
    st = rank.state()
    if st.get("error"):
        return RETRY, st["error"]
    g = next((x for x in st["goals"] if x["slot"] == ctx.goal["slot"]), None)
    if not g:
        return REHOP, "the board changed under us — re-planning"
    ctx.baseline = g["progress"]
    ctx.baseline_at = time.time()
    return OK, (f"progress {g['progress']:,.0f}/{g['amount']:,.0f}"
                + (" (upstream snapshot unchanged)" if not snap.get("stored") else ""))


def step_work(ctx):
    """Apply the goal's tactic for one window, and keep the session alive.

    The window defaults to the upstream refresh cooldown, because verifying
    faster than the API refreshes just reads the same bytes twice and calls it
    a failure.
    """
    tactic = ctx.goal["tactic"]
    window = float(ctx.opts.get("work_window_s", 1800))
    nudge = float(ctx.opts.get("antiidle_every_s", 240))
    if ctx.s.dry_run:
        # A dry run that sits still for half an hour teaches nothing. Compress
        # the window so a whole pass — pick, work, verify — is watchable, and
        # let `verify` report the cooldown honestly at the end of it.
        window = float(ctx.opts.get("dry_window_s", 20))
        nudge = min(nudge, 5.0)
    ctx.emit("work", "act", f"{tactic} for {_mins(window)}"
                            + (" (dry run — compressed)" if ctx.s.dry_run else ""))
    end = time.time() + window
    nudges = 0
    while time.time() < end:
        slice_s = min(nudge, max(1.0, end - time.time()))
        ctx.s.settle(slice_s, jitter=0.05)
        if tactic == "hatch_hold":
            # Hold the hatch key rather than tapping it: PS99's auto-hatch runs
            # while the key is down, and a tap opens one egg.
            ctx.s.hold(str(ctx.opts.get("hatch_key", "e")),
                       float(ctx.opts.get("hatch_hold_s", 3.0)))
        else:
            # Anti-idle only. Two opposed nudges leave the camera where it was,
            # which matters when the character is parked facing a spawner.
            ctx.s.look(3)
            ctx.s.look(-3)
        nudges += 1
    return OK, f"{_mins(window)} worked, {nudges} keep-alive(s)"


def step_verify_goal(ctx):
    """Did the counter move? The only question that decides anything here."""
    snap = rank.snapshot(force=True)
    st = rank.state()
    if st.get("error"):
        return RETRY, st["error"]
    g = next((x for x in st["goals"] if x["slot"] == ctx.goal["slot"]), None)
    if not g:
        ctx.done_goals = getattr(ctx, "done_goals", 0) + 1
        return OK, "the goal left the board — completed or rerolled"
    gained = g["progress"] - (ctx.baseline or 0)
    hours = max(1e-6, (time.time() - ctx.baseline_at) / 3600.0)
    if not snap.get("stored"):
        return SKIP, ("upstream has not refreshed yet — not counted as a stall, "
                      "the cooldown is theirs, not ours")
    if gained > 0:
        ctx.stalls = 0
        ctx.gained = getattr(ctx, "gained", 0) + gained
        left = g["remaining"] / (gained / hours) if gained else None
        return OK, (f"+{gained:,.0f} in {_mins(hours * 3600)}"
                    + (f" — {left:.1f}h left at that rate" if left else ""))
    ctx.stalls = getattr(ctx, "stalls", 0) + 1
    if ctx.stalls >= int(ctx.opts.get("stall_windows", 2)):
        dead = getattr(ctx, "dead", set())
        dead.add(ctx.goal["slot"])
        ctx.dead = dead
        ctx.stalls = 0
        return REHOP, (f"'{ctx.goal['tactic']}' moved slot {ctx.goal['slot']} by nothing "
                       f"in {ctx.stalls or int(ctx.opts.get('stall_windows', 2))} windows "
                       f"— dropping it and re-planning")
    return SKIP, f"no movement this window ({ctx.stalls} of "\
                 f"{int(ctx.opts.get('stall_windows', 2))} before it is dropped)"


RANK_GRIND = Routine(
    "rank_grind",
    [
        Step("focus", step_focus, attempts=3, on_fail=ABORT),
        Step("pick", step_pick_goal, attempts=2, on_fail=ABORT),
        Step("baseline", step_baseline, attempts=3, on_fail=ABORT),
        Step("work", step_work, attempts=1, on_fail=ABORT, timeout_s=7200),
        Step("verify", step_verify_goal, attempts=2, on_fail=SKIP),
    ],
    loop=True, preflight=_pre_rank,
    describe="Work the rank board: take the goal worth the most stars per hour, "
             "apply its tactic, then ask the API whether the counter actually "
             "moved. Drops any tactic that does nothing. No vision needed.")


# --- routine: maze level keeper ---------------------------------------------
#
# The maze climbs on its own. BIG Games' Auto Raid walks the level up to the
# highest one you have cleared, which is the right default for someone whose
# pets can clear it and the wrong one for everybody else: the run takes two or
# three times as long, pays the same, and the p10 floor in 2.2 stops being
# reachable at all.
#
# The level is **vision only** (9.2). It is absent from the profile view and
# absent from the log -- the log knows a run *started*, never which level it
# started at. So this routine reads the number off the panel and corrects it,
# and it is built around the one rule that makes a clicking loop safe here:
#
#   **every press is verified by a re-read, and an unreadable number presses
#   nothing.** A blind decrement loop aimed at a panel that starts runs is how
#   you come back to four hundred presses against a control that was never
#   there. If the readout goes quiet the routine stops; it does not persevere.
#
# It will not overshoot upward either. The target is a **ceiling**, not a
# setpoint: the whole reason it exists is that the pets cannot clear above it.
# So the step size is *learned* from the deltas the presses actually produce,
# and when the next press up would cross the target the routine stops one step
# short and says so.


def _pre_maze(opts):
    blockers = []
    st = screen.status()
    if not st.get("can_read_prices"):
        miss = ", ".join(st.get("missing_glyphs") or []) or "all of them"
        blockers.append(f"glyph atlas is missing {miss} -- an untaught digit drops out "
                        f"of the number silently, so teach all ten in Calibrate")
    if "maze_tier" not in (st.get("regions") or {}):
        blockers.append("no 'maze_tier' region -- draw a box around the number in the "
                        "'Maze Progress - Tier N' banner in Calibrate")
    tpls = st.get("templates") or []
    if "maze_tier_down" not in tpls:
        blockers.append("no 'maze_tier_down' template -- capture whatever control lowers "
                        "the tier (the Auto Raid selector's down arrow)")
    if opts.get("maze_raise", True) and "maze_tier_up" not in tpls:
        blockers.append("no 'maze_tier_up' template -- capture the up control, or turn "
                        "off 'raise to reach the target'")
    if not opts.get("maze_target_tier"):
        blockers.append("set the tier to hold")
    return {"ok": not blockers, "blockers": blockers,
            "note": "the tier is vision-only (9.2) -- the API does not publish it and the "
                    "log never names it, so this routine reads the HUD banner"}


def _read_tier(ctx, source="read"):
    """The tier as the HUD banner currently shows it, or None -- never a guess.

    Every trusted reading is banked (9.2 / tiers.py). It is the only record of
    this number that exists anywhere, and the reading is already paid for --
    throwing it away would mean the ETA had nothing to work from.
    """
    region = screen.regions().get("maze_tier")
    if not region:
        return None, "no 'maze_tier' region calibrated"
    if not ctx.refresh_frame():
        return None, "no frame"
    r = screen.read_number(ctx.frame, region)
    if r.get("value") is None:
        return None, r.get("reason", "unreadable")
    if r.get("confidence", 0) < float(ctx.opts.get("maze_min_confidence", 0.7)):
        return None, "low confidence (%.2f) on %r" % (r.get("confidence", 0), r.get("text", ""))
    value = float(r["value"])
    try:
        tiers.record(value, confidence=r.get("confidence"), runs=_run_counter(),
                     source=source)
    except Exception:
        pass                      # a bookkeeping failure must never stop a routine
    return value, r.get("text", "")


def step_read_tier(ctx):
    """Read the tier, and count how long we have been unable to."""
    level, why = _read_tier(ctx)
    if level is None:
        ctx.blind += 1
        if ctx.blind >= int(ctx.opts.get("maze_blind_passes", 5)):
            return ABORT, (f"the tier readout has been unreadable for {ctx.blind} "
                           f"passes ({why}) -- recalibrate 'maze_tier' rather than "
                           f"leaving this running blind")
        return RETRY, f"{why} -- is the 'Maze Progress' banner on screen?"
    ctx.blind = 0
    ctx.tier = level
    return OK, f"panel reads {level:,.0f}"


def _press(ctx, direction):
    """Click the tier control once. Returns (sent, detail)."""
    name = "maze_tier_up" if direction > 0 else "maze_tier_down"
    if not ctx.refresh_frame():
        return False, "no frame"
    found = screen.find(name, frame=ctx.frame, rect=ctx.rect,
                        threshold=float(ctx.opts.get("match_threshold", 0.78)))
    hits = found.get("hits") or []
    if not hits:
        return False, f"'{name}' is not on screen"
    pos = ctx.to_screen(hits[0]["cx"], hits[0]["cy"])
    if not pos:
        return False, "no window rect"
    ctx.s.click(*pos)
    ctx.s.settle(float(ctx.opts.get("maze_press_gap_s", 0.35)))
    ctx.presses += 1
    return True, name


def step_hold_tier(ctx):
    """Walk the tier to the target, one verified press at a time."""
    target = float(ctx.opts.get("maze_target_tier") or 0)
    if target <= 0:
        return ABORT, "no maze tier target set -- nothing to hold"
    tol = float(ctx.opts.get("maze_tolerance", 0))
    budget = int(ctx.opts.get("maze_max_presses", 40))
    level = ctx.tier
    if level is None:
        # `read` skipped rather than aborted. Correcting a level we never saw
        # would be exactly the blind clicking this routine exists to avoid.
        return SKIP, "no tier reading this pass -- nothing to correct"

    if target - tol <= level <= target:
        return OK, f"already at {level:,.0f}"
    if ctx.s.dry_run:
        way = "down" if level > target else "up"
        return OK, (f"dry run -- would press {way} to move {level:,.0f} to "
                    f"{target:,.0f} (no input sent)")
    if level > target and not ctx.opts.get("maze_lower", True):
        return SKIP, f"{level:,.0f} is over {target:,.0f} but lowering is turned off"
    if level < target and not ctx.opts.get("maze_raise", True):
        return OK, f"{level:,.0f} is under the {target:,.0f} cap -- leaving it there"

    presses, dead = 0, 0
    while presses < budget:
        if target - tol <= level <= target:
            ctx.maze_settled = level
            return OK, f"held at {level:,.0f} after {presses} press(es)"
        direction = -1 if level > target else 1
        if direction > 0 and ctx.maze_step and level + ctx.maze_step > target:
            # One more press up would cross the ceiling, and the ceiling is the
            # entire point of the routine. This is where it stops.
            ctx.maze_settled = level
            return OK, (f"{level:,.0f} is the closest the control reaches below "
                        f"{target:,.0f} (it moves in steps of {ctx.maze_step:,.0f}) "
                        f"-- not raising past the cap")
        before = level
        sent, why = _press(ctx, direction)
        if not sent:
            return RECOVER, f"could not press: {why}"
        presses += 1
        after, why = _read_tier(ctx, source="press")
        if after is None:
            return RECOVER, f"readout went unreadable mid-adjustment ({why}) -- stopped"
        if after == before:
            dead += 1
            if dead >= int(ctx.opts.get("maze_dead_presses", 3)):
                which = "maze_tier_up" if direction > 0 else "maze_tier_down"
                return ABORT, (f"{dead} presses moved nothing -- the '{which}' template "
                               f"is matching something that is not the tier control. "
                               f"Recapture it.")
            continue
        dead = 0
        moved = abs(after - before)
        ctx.maze_step = moved if ctx.maze_step is None else min(ctx.maze_step, moved)
        ctx.emit("hold", "act", f"{before:,.0f} -> {after:,.0f}")
        level = after
    ctx.tier = level
    return SKIP, (f"press budget ({budget}) ran out at {level:,.0f} -- target "
                  f"{target:,.0f} is further away than one pass can walk")


def _run_counter():
    """How many maze runs the log tail has seen, or None if it is not running."""
    try:
        from . import supervisor
        a = supervisor.SUP.analyzer
        if a is None:
            return None
        return len(a.runs) + (1 if a.current else 0)
    except Exception:
        return None


def step_await_run(ctx):
    """Wait for the next run to start, because that is when the tier moves.

    The log is free and exact about *when* a run begins (2.2) even though it is
    silent about which level it begins at. Waking on that line rather than on a
    timer puts the check at the only moment the value can have changed, and
    keeps the panel from being screenshotted every few seconds for nothing.
    """
    idle = float(ctx.opts.get("maze_recheck_s", 30))
    wait_max = float(ctx.opts.get("maze_wait_max_s", 300))
    start = _run_counter()
    if start is None:
        ctx.s.settle(idle)
        return OK, f"log tail is not running -- rechecking every {_mins(idle)}"
    deadline = time.time() + wait_max
    while time.time() < deadline:
        ctx.s.settle(2.0)
        now = _run_counter()
        if now is not None and now != start:
            return OK, f"run #{now} started -- checking the tier again"
    return OK, f"no new run in {_mins(wait_max)} -- checking anyway"


MAZE_KEEPER = Routine(
    "maze_keeper",
    [
        Step("focus", step_focus, attempts=3, on_fail=ABORT),
        Step("read", step_read_tier, attempts=3, on_fail=SKIP),
        Step("hold", step_hold_tier, attempts=2, on_fail=SKIP),
        Step("await", step_await_run, attempts=1, on_fail=SKIP, timeout_s=600),
    ],
    loop=True, preflight=_pre_maze,
    describe="Pin the maze to one tier instead of letting Auto Raid climb to the "
             "latest. Reads the tier off the HUD banner, presses it back to your "
             "target, and rechecks at the start of every run. Never presses on an "
             "unreadable number, and never raises past the target.")


# --- routine: boss pinata breaker -------------------------------------------
#
# Two halves, and they run on completely different planes. Getting that split
# right is most of the design.
#
# **Opening the room is vision.** A door, a prompt, a key count -- none of it is
# published and none of it is logged, so it is pixels and an interact press,
# with the same rule as everywhere else in this module: if the template did not
# match, nothing is pressed. A stray E in a maze opens whatever happens to be
# under the cursor.
#
# **Breaking the pinata is not.** This is the part a naive macro gets wrong by
# mashing a button for three minutes. PS99 does not work that way -- the pets
# swing on their own once the thing is in range (the same fact `rank_grind`
# leans on), so there is no click to make. The only thing that can actually go
# wrong is *position*, and the client prints exactly that:
#
#     [AutoTap:Stall] no confirmed damage for 12.4s -- reason=no-target
#                     instance=Pinata inDottedBox=false
#
# `inDottedBox=false` is the difference between "the game is having a bad time"
# and "you are standing outside the damage box", and it is the only one of the
# two that is worth acting on. So the break step is a *watcher*: it reads the
# stall stream, steps back into the box when the log says it is outside, and
# otherwise does nothing at all. Confirmed damage is the log's word, not a
# guess from a health bar nobody can read reliably.
#
# The finish line is the log too -- `prize-room leave portal FIRED`, or the next
# `FiestaMaze` load. Pixels are only the fallback for it.


def _pre_boss(opts):
    blockers = []
    st = screen.status()
    tpls = st.get("templates") or []
    if not screen.HAVE_PIL and not opts.get("dry_run"):
        blockers.append("Pillow missing -- cannot capture the window")
    if "boss_door" not in tpls:
        blockers.append("no 'boss_door' template -- capture the locked boss room door")
    if "boss_pinata" not in tpls:
        blockers.append("no 'boss_pinata' template -- capture the boss pinata itself")
    if "interact" not in tpls:
        blockers.append("no 'interact' template -- capture the interact prompt")
    if _run_counter() is None:
        blockers.append("the log tail is not running -- this routine verifies damage "
                        "from the log, so start it on the Live tab first")
    return {"ok": not blockers, "blockers": blockers,
            "note": "opening the room is vision; confirming the pinata is actually "
                    "taking damage is the log, which is the half that can be trusted"}


def _last_event(kind):
    """The most recent parsed event of a kind, or None if the tail is not up."""
    try:
        from . import supervisor
        a = supervisor.SUP.analyzer
        if a is None:
            return None
        for rec in reversed(a.recent):
            if rec.get("kind") == kind:
                return rec
    except Exception:
        return None
    return None


def _log_count(kind):
    """How many of a log event the tail has seen, or None if it is not running."""
    try:
        from . import supervisor
        a = supervisor.SUP.analyzer
        return None if a is None else int(a.counts.get(kind, 0))
    except Exception:
        return None


def _seek(ctx, name, threshold=None):
    """Best on-screen match for a template, or None."""
    if ctx.frame is None and not ctx.refresh_frame():
        return None
    thr = threshold if threshold is not None else float(ctx.opts.get("match_threshold", 0.78))
    hits = screen.find(name, frame=ctx.frame, rect=ctx.rect, threshold=thr).get("hits") or []
    return hits[0] if hits else None


def _face_and_step(ctx, hit):
    """Turn toward a target and take one step. The only navigation there is.

    There is no position data of any kind without memory reads, so walking is
    closed-loop on pixels and nothing else: centre the thing, move, look again.
    """
    drift = hit["cx"] - 0.5
    if abs(drift) > 0.06:
        ctx.s.look(int(drift * 900))
        ctx.s.settle(0.3)
    ctx.s.hold("w", float(ctx.opts.get("step_hold_s", 0.55)))
    ctx.s.settle(0.4)


def step_find_boss(ctx):
    """Look for the boss door, sweeping the camera, then waiting on the log."""
    if not ctx.refresh_frame():
        return RETRY, "no frame"
    for name in ("boss_door", "boss_pinata"):
        hit = _seek(ctx, name)
        if hit:
            ctx.boss_target = name
            ctx.boss_hit = hit
            return OK, f"'{name}' in view"
    sweeps = int(ctx.opts.get("camera_sweeps", 3))
    if getattr(ctx, "_bsweeps", 0) < sweeps:
        ctx._bsweeps = getattr(ctx, "_bsweeps", 0) + 1
        ctx.emit("find", "act", f"camera sweep {ctx._bsweeps}/{sweeps}")
        ctx.s.look(400)
        ctx.s.settle(0.8)
        return RETRY, "sweeping"
    ctx._bsweeps = 0
    # Nothing in view. The prize portal firing is the free, exact signal that a
    # room worth walking into just opened, so wait on that rather than spinning
    # the camera for another minute.
    seen = _log_count("prize_portal")
    if seen is None:
        return SKIP, "no boss room in view"
    waited = 0.0
    limit = float(ctx.opts.get("boss_wait_max_s", 600))
    while waited < limit:
        ctx.s.settle(5.0)
        waited += 5.0
        if (_log_count("prize_portal") or 0) != seen:
            return RETRY, "a prize room just opened -- looking again"
    return SKIP, f"no prize room in {_mins(limit)}"


def step_open_boss(ctx):
    """Walk to the door and use the key. Refuses to press at nothing."""
    if getattr(ctx, "boss_target", None) == "boss_pinata":
        return OK, "the pinata is already exposed -- no door to open"
    for attempt in range(int(ctx.opts.get("boss_approach_steps", 10))):
        if not ctx.refresh_frame():
            return RETRY, "lost the frame"
        if _seek(ctx, "interact", threshold=0.8):
            break
        hit = _seek(ctx, "boss_door")
        if not hit:
            return SKIP, "lost sight of the door on the way over"
        _face_and_step(ctx, hit)
    else:
        return SKIP, "never reached an interact prompt at the door"

    ctx.s.tap(str(ctx.opts.get("interact_key", "e")))
    ctx.s.settle(1.2)
    if not ctx.refresh_frame():
        return RECOVER, "no frame after using the key"
    if _seek(ctx, "no_keys", threshold=0.82):
        return ABORT, "out of keys -- nothing here to do until you have another"
    if _seek(ctx, "boss_pinata"):
        ctx.boss_target = "boss_pinata"
        ctx.keys_used += 1
        return OK, "door opened, pinata in view"
    if _seek(ctx, "boss_door"):
        return RETRY, "the door is still there -- key not accepted"
    ctx.keys_used += 1
    return OK, "door no longer there -- assuming it opened"


def step_break_boss(ctx):
    """Stand in the box and let the pets work; the log says whether they are.

    Nothing is clicked in this step, on purpose. PS99 breaks what is in range on
    its own, so there is no attack to send -- and a routine that mashes a button
    for three minutes is indistinguishable from one that works, right up until
    the moment it is standing outside the damage box doing nothing.
    """
    thr_gone = int(ctx.opts.get("boss_gone_checks", 3))
    limit = float(ctx.opts.get("boss_break_max_s", 180))
    deadline = time.time() + limit
    leaves0 = _log_count("prize_leave")
    runs0 = _run_counter()
    stalls0 = _log_count("autotap_stall") or 0
    gone, nudges = 0, 0
    seen = False          # the pinata has to be *seen* before it can be "gone"
    started = time.time()
    while time.time() < deadline:
        ctx.s.settle(3.0)

        if leaves0 is not None and (_log_count("prize_leave") or 0) != leaves0:
            ctx.bosses += 1
            return OK, f"prize room left after {_mins(time.time() - started)} — done"
        if runs0 is not None and _run_counter() != runs0:
            return SKIP, "the run moved on before the pinata went down"

        stalls = _log_count("autotap_stall") or 0
        if stalls > stalls0:
            stalls0 = stalls
            ev = _last_event("autotap_stall") or {}
            f = ev.get("fields") or {}
            if str(f.get("dotted", "")).lower() == "false":
                if nudges >= int(ctx.opts.get("boss_max_nudges", 6)):
                    return SKIP, ("still outside the damage box after "
                                  f"{nudges} corrections — this is not a positioning "
                                  "problem any more")
                nudges += 1
                ctx.refresh_frame()          # aim at where it is now, not where it was
                hit = _seek(ctx, "boss_pinata")
                if hit:
                    ctx.emit("break", "act",
                             f"log says inDottedBox=false — stepping back in ({nudges})")
                    _face_and_step(ctx, hit)
                continue
            # A stall the client blames on itself is not ours to fix. Say which
            # one it was and keep waiting; the deadline is the backstop.
            ctx.emit("break", "wait",
                     f"stall: reason={f.get('reason')} instance={f.get('instance')}")

        if not ctx.refresh_frame():
            continue
        if _seek(ctx, "boss_pinata"):
            seen, gone = True, 0
            continue
        if not seen:
            # Nothing was ever there. An empty frame is not a kill, and counting
            # it as one is how a routine reports work it never did.
            continue
        gone += 1
        if gone >= thr_gone:
            ctx.bosses += 1
            return OK, (f"pinata gone from {thr_gone} consecutive frames after "
                        f"{_mins(time.time() - started)}")
    if not seen:
        return SKIP, f"never saw a pinata in {_mins(limit)} — nothing was broken"
    return SKIP, (f"{_mins(limit)} on this pinata without it going down — "
                  f"{nudges} reposition(s), still there")


BOSS_BREAKER = Routine(
    "boss_breaker",
    [
        Step("focus", step_focus, attempts=3, on_fail=ABORT),
        Step("find", step_find_boss, attempts=4, on_fail=SKIP),
        Step("open", step_open_boss, attempts=2, on_fail=SKIP),
        Step("break", step_break_boss, attempts=1, on_fail=SKIP, timeout_s=600),
    ],
    loop=True, preflight=_pre_boss,
    describe="Find the boss room, use a key on the door, then hold position "
             "while the pets break the pinata — checking the log for confirmed "
             "damage and stepping back into the box when it says you are outside "
             "it. Presses nothing it has not matched on screen first.")


ROUTINES = {r.name: r for r in (AFK_HOP, BOOTH_SNIPER, RANK_GRIND,
                                MAZE_KEEPER, BOSS_BREAKER)}

DEFAULT_OPTS = {
    "dry_run": True,
    "max_events": 4000,
    "max_seconds": 3600,
    "require_foreground": True,
    "window_match": "Roblox",
    "max_passes": 0,            # 0 = unlimited (still bounded by max_seconds)
    "pass_gap_s": 3,
    "dwell_s": 300,
    "load_wait_s": 12,
    "join_timeout_s": 90,
    "server_pages": 2,
    "max_ping": 250,
    "match_threshold": 0.78,
    "camera_sweeps": 3,
    "max_stands": 6,
    "approach_steps": 8,
    "step_hold_s": 0.55,
    "max_spend": None,
    "watchlist": [],
    # rank_grind. The work window defaults to the upstream refresh cooldown:
    # verifying faster than the API refreshes reads the same bytes twice.
    "work_window_s": 1800,
    "dry_window_s": 20,
    "antiidle_every_s": 240,
    "stall_windows": 2,
    "hatch_key": "e",
    "hatch_hold_s": 3.0,
    # maze_keeper. The target is a ceiling: the routine walks down to it freely
    # and stops one step short on the way up rather than crossing it.
    "maze_target_tier": 325_000,
    "maze_tolerance": 0,
    "maze_raise": True,
    "maze_lower": True,
    "maze_max_presses": 40,
    "maze_dead_presses": 3,
    "maze_blind_passes": 5,
    "maze_min_confidence": 0.7,
    "maze_press_gap_s": 0.35,
    "maze_recheck_s": 30,
    "maze_wait_max_s": 300,
    # boss_breaker. Nothing here sends an attack: the pets do that on their own,
    # so the only knobs that matter are how long to wait and how far to walk.
    "interact_key": "e",
    "boss_approach_steps": 10,
    "boss_wait_max_s": 600,
    "boss_break_max_s": 180,
    "boss_gone_checks": 3,
    "boss_max_nudges": 6,
}


def routines():
    out = []
    for name, r in ROUTINES.items():
        pre = r.preflight(DEFAULT_OPTS) if r.preflight else {"ok": True}
        out.append({"name": name, "describe": r.describe, "loop": r.loop,
                    "steps": [s.name for s in r.steps],
                    "ready": pre.get("ok"), "blockers": pre.get("blockers", []),
                    "note": pre.get("note", "")})
    return out


def history(limit=25):
    rows = db.q("SELECT * FROM runs_auto ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["steps"] = db.q("SELECT ts,step,state,detail FROM steps_auto"
                          " WHERE run_id=? ORDER BY id DESC LIMIT 12", (r["id"],))
    return rows


def status():
    return {"runner": RUN.snapshot(), "routines": routines(),
            "vision": screen.status(), "servers": servers.status(),
            "defaults": DEFAULT_OPTS}
