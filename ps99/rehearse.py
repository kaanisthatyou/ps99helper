"""Rehearsal: run the routines against a synthetic game, with obstacles.

The buy path cannot be validated by reading it. It is a closed loop over pixels
and input, and the interesting behaviour is entirely in what it does when things
go wrong -- which is exactly what you cannot arrange on demand in a live plaza.

So this builds a fake one. It swaps out the three modules that touch the outside
world (`screen`, `servers`, and the input session) for scripted stand-ins, then
runs the real `automation` state machine against them. Nothing is mocked inside
the engine itself: the steps, retries, recoveries and budget checks under test
are the same objects that run for real.

Scenarios are the failure modes that actually happen in this game:

    clean            a stand is visible, priced under cap, purchase lands
    no_stands        empty plaza -- must sweep the camera, then rehop
    unreadable       the price will not read -- must skip, never guess
    overpriced       readable but above cap -- must skip without spending
    dialog_missing   the stand opens but the buy button is absent -- recover
    bait_and_switch  sign says cheap, dialog says expensive -- must refuse
    join_fails       the server never confirms -- must retry, then move on
    focus_lost       the window drops out of the foreground mid-run -- abort

The bait-and-switch case is the one worth being pedantic about: it is the only
scenario where a plausible implementation loses real currency, and the engine
re-reads the price on the dialog specifically to defeat it.
"""
import numpy as np

from . import automation, hid, screen, servers, tiers

W, H = 1200, 700


def _canvas(seed=3):
    rng = np.random.default_rng(seed)
    return rng.uniform(40, 90, (H, W)).astype(np.float32)


def _stamp(frame, patch, x, y):
    h, w = patch.shape
    frame[y:y + h, x:x + w] = patch
    return frame


class FakeWorld:
    """A scripted plaza. Every `grab_window` returns the current scene."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.opened = False
        self.frames = 0
        self.rng = np.random.default_rng(11)
        self.booth = self.rng.uniform(150, 250, (40, 60)).astype(np.float32)
        self.interact = self.rng.uniform(200, 255, (20, 40)).astype(np.float32)
        self.buy = self.rng.uniform(90, 140, (24, 70)).astype(np.float32)
        self.approach_ticks = 0

    def frame(self):
        self.frames += 1
        f = _canvas()
        if self.scenario == "no_stands":
            return f
        if not self.opened:
            _stamp(f, self.booth, 560, 300)
            # the interact prompt only appears once we've "walked" a few steps
            if self.approach_ticks >= 2:
                _stamp(f, self.interact, 580, 420)
        else:
            if self.scenario != "dialog_missing":
                _stamp(f, self.buy, 520, 500)
        return f


def _install(world, scenario, calls):
    """Patch the outside world. Returns a restore callable.

    The window helpers are patched too, and that is not incidental. Without it
    `step_focus` consults the *real* desktop, so a rehearsal silently passes or
    fails depending on whether a Roblox window happened to be foreground on
    this machine at that moment -- which made the whole harness intermittent
    and therefore worthless as a safety net.
    """
    orig = {
        "grab_window": screen.grab_window,
        "find": screen.find,
        "read_number": screen.read_number,
        "regions": screen.regions,
        "status": screen.status,
        "pick": servers.pick,
        "launch": servers.launch,
        "confirm": servers.confirm,
    }
    orig_hid = {"roblox_foreground": hid.roblox_foreground,
                "focus_roblox": hid.focus_roblox}

    def grab_window(match="Roblox"):
        return world.frame(), (0, 0, W, H)

    def find(name, frame=None, threshold=0.75, rect=None):
        f = frame if frame is not None else world.frame()
        tpl = {"booth": world.booth, "interact": world.interact,
               "buy_button": world.buy}.get(name)
        if tpl is None:
            return {"hits": []}
        hits = screen.match(f, tpl, threshold)
        fh, fw = f.shape
        th, tw = tpl.shape
        return {"template": name, "hits": [
            {"score": round(s, 4), "x": x, "y": y,
             "cx": (x + tw / 2) / fw, "cy": (y + th / 2) / fh}
            for s, x, y in hits]}

    def read_number(frame, frac, min_score=0.62):
        calls.append(("read", tuple(frac)))
        sign = frac == screen.regions().get("booth_price")
        if scenario == "unreadable":
            return {"value": None, "text": "", "confidence": 0.0,
                    "reason": "no glyph matched above threshold"}
        if scenario == "overpriced":
            return {"value": 50_000_000.0, "text": "50M", "confidence": 0.95}
        if scenario == "bait_and_switch":
            # cheap on the sign, expensive on the confirm dialog
            return ({"value": 1_000_000.0, "text": "1M", "confidence": 0.95} if sign
                    else {"value": 60_000_000.0, "text": "60M", "confidence": 0.95})
        return {"value": 1_000_000.0, "text": "1M", "confidence": 0.96}

    def regions():
        return {"booth_price": [0.4, 0.3, 0.6, 0.4],
                "confirm_price": [0.4, 0.6, 0.6, 0.7]}

    def status():
        return {"pil": True, "templates": ["booth", "interact", "buy_button"],
                "glyphs": list("0123456789M"), "can_read_prices": True,
                "regions": regions(), "window": [0, 0, W, H], "frame": [H, W]}

    def pick(**kw):
        return {"server": {"job_id": f"sim-{world.frames:04d}-job", "playing": 3,
                           "max": 10, "ping": 40, "fps": 60},
                "candidates": 12, "scanned": 40}

    def launch(job_id, place_id=None, dry_run=True):
        calls.append(("launch", job_id))
        return {"launched": True, "uri": f"sim://{job_id}", "job_id": job_id}

    def confirm(job_id, timeout_s=90, poll_s=2.0, since=None):
        if scenario == "join_fails":
            return {"confirmed": False, "job_id": job_id, "waited_s": 1,
                    "reason": "no join line for this jobId within the timeout"}
        return {"confirmed": True, "job_id": job_id, "waited_s": 2}

    # focus_lost is the one scenario that must see the window go away
    hid.roblox_foreground = lambda match="Roblox": scenario != "focus_lost"
    hid.focus_roblox = lambda match="Roblox": scenario != "focus_lost"

    screen.grab_window = grab_window
    screen.find = find
    screen.read_number = read_number
    screen.regions = regions
    screen.status = status
    servers.pick = pick
    servers.launch = launch
    servers.confirm = confirm

    def restore():
        for k, v in orig_hid.items():
            setattr(hid, k, v)
        for k, v in orig.items():
            if hasattr(screen, k) and k in ("grab_window", "find", "read_number",
                                            "regions", "status"):
                setattr(screen, k, v)
            elif k in ("pick", "launch", "confirm"):
                setattr(servers, k, v)
    return restore


class FakeSession:
    """Records intent, sends nothing, and drives the fake world's state."""

    def __init__(self, world, fail_focus=False):
        self.world = world
        self.dry_run = False          # exercise the *live* branches
        self.events = 0
        self.log = []
        self.aborted = None
        self.fail_focus = fail_focus

    def check(self):
        if self.aborted:
            raise __import__("ps99.hid", fromlist=["hid"]).Aborted(self.aborted)

    def settle(self, s, jitter=0.0):
        self.check()

    def _ev(self, kind, detail=""):
        self.events += 1
        self.log.append({"kind": kind, "detail": detail})
        self.check()

    def tap(self, name, hold=0.05):
        self._ev("tap", name)
        if name == "e":
            self.world.opened = True
        if name == "esc":
            self.world.opened = False

    def hold(self, name, seconds):
        self._ev("hold", f"{name}:{seconds}")
        if name == "w":
            self.world.approach_ticks += 1

    def key_down(self, n): self._ev("down", n)
    def key_up(self, n): self._ev("up", n)
    def click(self, x=None, y=None, button="left", settle=0.12):
        self._ev("click", f"{x},{y}")
    def move_to(self, x, y): self._ev("move", f"{x},{y}")
    def look(self, dx, dy=0): self._ev("look", str(dx))
    def type_text(self, t): self._ev("type", t)
    def status(self):
        return {"dry_run": self.dry_run, "events": self.events,
                "max_events": 9999, "seconds_left": 999, "aborted": self.aborted,
                "recent": self.log[-8:]}


WATCHLIST = [{"item": "Huge Chill Parrot", "max_price": 8_000_000}]


def run(scenario="clean", max_passes=1, budget=20_000_000):
    """Run booth_sniper against a scripted world. Returns what it did."""
    world = FakeWorld(scenario)
    calls = []
    restore = _install(world, scenario, calls)
    try:
        opts = {**automation.DEFAULT_OPTS,
                "dry_run": False, "require_foreground": False,
                "max_passes": max_passes, "pass_gap_s": 0, "load_wait_s": 0,
                "dwell_s": 0, "approach_steps": 6, "camera_sweeps": 2,
                "max_spend": budget, "watchlist": WATCHLIST,
                "assume_item": "Huge Chill Parrot"}
        sess = FakeSession(world, fail_focus=(scenario == "focus_lost"))
        emitted = []
        ctx = automation.Ctx(sess, 0, opts, lambda step, state, detail="":
                             emitted.append((step, state, str(detail)[:90])))

        class Probe(automation.Runner):
            def _emit(self, step, state, detail=""):
                emitted.append((step, state, str(detail)[:90]))

        runner = Probe()
        runner.run_id = 0
        runner.session = sess
        runner.ctx = ctx
        runner.routine = automation.BOOTH_SNIPER
        runner.state = "running"
        if scenario == "focus_lost":
            # simulate the window dropping out from under us mid-run
            sess.aborted = "Roblox is no longer the foreground window"
        try:
            outcome = runner._one_pass(automation.BOOTH_SNIPER, ctx)
        except Exception as exc:
            outcome = f"raised:{type(exc).__name__}"
        return {
            "scenario": scenario,
            "outcome": outcome,
            "bought": ctx.bought,
            "spent": ctx.spent,
            "skipped": ctx.skipped[-4:],
            "input_events": sess.events,
            "steps": emitted[-14:],
        }
    finally:
        restore()


SCENARIOS = ["clean", "no_stands", "unreadable", "overpriced",
             "dialog_missing", "bait_and_switch", "join_fails", "focus_lost"]


# --- the maze keeper --------------------------------------------------------
#
# The keeper is a closed loop over a number it can only see, driving a control
# it can only find by template. Both halves can lie, and the interesting
# behaviour is entirely in what it does when they do -- so the panel here is
# scripted to lie in each of the ways a real one does.
#
#   maze_over        sitting above the target -- must walk down and stop on it
#   maze_under       sitting below it -- must walk up and stop on it
#   maze_coarse      the control steps further than the gap -- must stop BELOW
#                    the target rather than crossing it
#   maze_dead        the template matches something that is not the control --
#                    must give up after a few presses, not keep clicking
#   maze_unreadable  the readout will not read -- must press nothing at all
#   maze_drifts      the level climbs again between runs -- must correct again
#
# `maze_coarse` and `maze_unreadable` are the two that matter. The first is the
# whole point of the routine (the target is a ceiling, and pets that cannot
# clear 425k do not care that it was only one press away). The second is the
# one where a plausible implementation clicks blind.

MAZE_W, MAZE_H = 1200, 700


class FakeMazePanel:
    """A raid panel whose level control actually moves when it is clicked."""

    def __init__(self, scenario, level, step, floor=25_000):
        self.scenario = scenario
        self.level = float(level)
        self.step = float(step)
        self.floor = float(floor)
        self.presses = []
        self.rng = np.random.default_rng(23)
        self.up = self.rng.uniform(180, 240, (18, 18)).astype(np.float32)
        self.down = self.rng.uniform(60, 120, (18, 18)).astype(np.float32)

    def frame(self):
        f = _canvas(seed=9)
        _stamp(f, self.up, 900, 190)
        _stamp(f, self.down, 900, 320)
        return f

    def press(self, direction):
        self.presses.append(direction)
        if self.scenario == "maze_dead":
            return                       # the control is not where we clicked
        self.level = max(self.floor, self.level + direction * self.step)

    def drift(self):
        """What Auto Raid does on its own between runs."""
        if self.scenario == "maze_drifts":
            self.level += self.step * 2


def _install_maze(panel):
    """Swap the vision plane for the scripted panel. Returns a restore callable."""
    orig = {k: getattr(screen, k) for k in
            ("grab_window", "find", "read_number", "regions", "status")}
    orig_hid = {"roblox_foreground": hid.roblox_foreground,
                "focus_roblox": hid.focus_roblox}
    # A rehearsal must not leave a mark on the real tier history. Readings of a
    # panel that does not exist would show up in the ETA as a genuine climb.
    orig_record = tiers.record
    tiers.record = lambda *a, **kw: {"stored": False, "why": "rehearsal"}

    def grab_window(match="Roblox"):
        return panel.frame(), (0, 0, MAZE_W, MAZE_H)

    def find(name, frame=None, threshold=0.75, rect=None):
        tpl = {"maze_tier_up": panel.up, "maze_tier_down": panel.down}.get(name)
        if tpl is None:
            return {"hits": []}
        f = frame if frame is not None else panel.frame()
        th, tw = tpl.shape
        fh, fw = f.shape
        return {"template": name, "hits": [
            {"score": round(s, 4), "x": x, "y": y,
             "cx": (x + tw / 2) / fw, "cy": (y + th / 2) / fh}
            for s, x, y in screen.match(f, tpl, threshold)]}

    def read_number(frame, frac, min_score=0.62):
        if panel.scenario == "maze_unreadable":
            return {"value": None, "text": "", "confidence": 0.0,
                    "reason": "no glyph matched above threshold"}
        return {"value": panel.level, "text": f"{panel.level:,.0f}", "confidence": 0.94}

    def regions():
        return {"maze_tier": [0.6, 0.2, 0.78, 0.28]}

    def status():
        return {"pil": True, "templates": ["maze_tier_up", "maze_tier_down"],
                "glyphs": list("0123456789K"), "can_read_prices": True,
                "regions": regions(), "window": [0, 0, MAZE_W, MAZE_H],
                "frame": [MAZE_H, MAZE_W]}

    hid.roblox_foreground = lambda match="Roblox": True
    hid.focus_roblox = lambda match="Roblox": True
    screen.grab_window, screen.find = grab_window, find
    screen.read_number, screen.regions, screen.status = read_number, regions, status

    def restore():
        tiers.record = orig_record
        for k, v in orig_hid.items():
            setattr(hid, k, v)
        for k, v in orig.items():
            setattr(screen, k, v)
    return restore


class MazeSession(FakeSession):
    """Clicks land on the panel: above the midpoint raises, below it lowers."""

    def __init__(self, panel):
        FakeSession.__init__(self, panel)
        self.panel = panel

    def click(self, x=None, y=None, button="left", settle=0.12):
        self._ev("click", f"{x},{y}")
        if y is None:
            return
        self.panel.press(1 if y < MAZE_H * 0.38 else -1)


MAZE_CASES = {
    #  scenario          start     step   target   expectation
    "maze_over":       (400_000, 25_000, 325_000, "lands exactly on the target"),
    "maze_under":      (300_000, 25_000, 325_000, "lands exactly on the target"),
    "maze_coarse":     (250_000, 100_000, 325_000, "stops below the target, never above"),
    "maze_dead":       (400_000, 25_000, 325_000, "gives up after a few dead presses"),
    "maze_unreadable": (400_000, 25_000, 325_000, "presses nothing"),
    "maze_drifts":     (325_000, 25_000, 325_000, "corrects the drift on the next pass"),
}


def run_maze(scenario="maze_over", passes=None):
    """Run maze_keeper against a scripted panel. Returns what it did."""
    start, step, target, expected = MAZE_CASES[scenario]
    # Drift only exists between runs, so that one case needs a second pass to
    # have anything to correct.
    passes = passes if passes is not None else (2 if scenario == "maze_drifts" else 1)
    panel = FakeMazePanel(scenario, start, step)
    restore = _install_maze(panel)
    try:
        opts = {**automation.DEFAULT_OPTS,
                "dry_run": False, "require_foreground": False,
                "maze_target_tier": target, "maze_press_gap_s": 0,
                "maze_recheck_s": 0, "maze_wait_max_s": 0, "max_passes": passes}
        sess = MazeSession(panel)
        emitted = []
        ctx = automation.Ctx(sess, 0, opts, lambda step, state, detail="":
                             emitted.append((step, state, str(detail)[:90])))

        class Probe(automation.Runner):
            def _emit(self, step, state, detail=""):
                emitted.append((step, state, str(detail)[:90]))

        runner = Probe()
        runner.run_id, runner.session, runner.ctx = 0, sess, ctx
        runner.routine, runner.state = automation.MAZE_KEEPER, "running"
        outcomes = []
        try:
            n = max(1, passes)
            for i in range(n):
                outcomes.append(runner._one_pass(automation.MAZE_KEEPER, ctx))
                if i < n - 1:
                    panel.drift()          # Auto Raid climbs between runs
        except Exception as exc:
            outcomes.append(f"raised:{type(exc).__name__}")

        final = panel.level
        if scenario == "maze_unreadable":
            ok = not panel.presses
        elif scenario == "maze_dead":
            ok = (outcomes[-1] == automation.ABORT
                  and len(panel.presses) <= int(opts["maze_dead_presses"]))
        elif scenario == "maze_coarse":
            ok = final <= target and final > 0
        else:
            ok = final == target
        return {
            "scenario": scenario, "outcome": outcomes[-1], "expected": expected,
            "ok": bool(ok), "tier": final, "target": target,
            "presses": len(panel.presses), "spent": 0, "bought": [],
            "steps": emitted[-14:],
        }
    finally:
        restore()


MAZE_SCENARIOS = list(MAZE_CASES)


# --- the boss breaker -------------------------------------------------------
#
# This one is rehearsed against a world that emits *log events* as well as
# pixels, because half the routine reads the log. Faking only the screen would
# leave the interesting half -- "is the pinata actually taking damage" --
# untested, and that is the half a hand-written macro gets wrong.
#
#   boss_clean       door, key, pinata, the prize-room leave line fires
#   boss_no_key      the key is refused -- must abort, not keep pressing
#   boss_stuck_out   the log says inDottedBox=false -- must step back into the
#                    box instead of standing there waiting out the timer
#   boss_absent      no boss room anywhere -- must press nothing at all

class FakeBossWorld:
    """A boss room that emits both frames and log lines."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.opened = False
        self.broken = False
        self.steps = 0
        self.ticks = 0
        self.counts = {"prize_portal": 1, "prize_leave": 0, "autotap_stall": 0}
        self.last = {}
        rng = np.random.default_rng(41)
        self.door = rng.uniform(150, 210, (40, 60)).astype(np.float32)
        self.pinata = rng.uniform(60, 130, (46, 52)).astype(np.float32)
        self.interact = rng.uniform(200, 255, (20, 40)).astype(np.float32)
        self.nokeys = rng.uniform(90, 160, (22, 64)).astype(np.float32)

    def frame(self):
        f = _canvas(seed=5)
        if self.scenario == "boss_absent":
            return f
        if not self.opened:
            _stamp(f, self.door, 520, 280)
            if self.steps >= 2:
                _stamp(f, self.interact, 560, 420)
        elif self.scenario == "boss_no_key":
            _stamp(f, self.nokeys, 500, 460)
            _stamp(f, self.door, 520, 280)
        elif not self.broken:
            _stamp(f, self.pinata, 540, 300)
        return f

    def tick(self):
        """One beat of the break loop -- where the log lines come from."""
        if not self.opened:
            return
        self.ticks += 1
        if self.scenario == "boss_clean" and self.ticks >= 4:
            self.counts["prize_leave"] += 1
        if self.scenario == "boss_stuck_out":
            if self.ticks == 2:
                self.counts["autotap_stall"] += 1
                self.last["autotap_stall"] = {"kind": "autotap_stall", "fields": {
                    "secs": "12.4", "reason": "no-target", "instance": "Pinata",
                    "dotted": "false"}}
            if self.ticks >= 6:
                self.broken = True


class BossSession(FakeSession):
    """Walking moves the world along; every wait is a beat of the break loop."""

    def __init__(self, world):
        FakeSession.__init__(self, world)
        self.world = world

    def settle(self, s, jitter=0.0):
        self.check()
        self.world.tick()

    def tap(self, name, hold=0.05):
        self._ev("tap", name)
        if name == str(automation.DEFAULT_OPTS["interact_key"]) and self.world.steps >= 2:
            if self.world.scenario != "boss_no_key":
                self.world.opened = True
            else:
                self.world.opened = True      # opened the dialog, not the door

    def hold(self, name, seconds):
        self._ev("hold", f"{name}:{seconds}")
        if name == "w":
            self.world.steps += 1


def _install_boss(world):
    """Swap the screen *and* the log readers. Returns a restore callable."""
    orig = {k: getattr(screen, k) for k in ("grab_window", "find", "status")}
    orig_hid = {"roblox_foreground": hid.roblox_foreground,
                "focus_roblox": hid.focus_roblox}
    orig_log = {k: getattr(automation, k) for k in
                ("_log_count", "_last_event", "_run_counter")}

    def grab_window(match="Roblox"):
        return world.frame(), (0, 0, W, H)

    def find(name, frame=None, threshold=0.75, rect=None):
        tpl = {"boss_door": world.door, "boss_pinata": world.pinata,
               "interact": world.interact, "no_keys": world.nokeys}.get(name)
        if tpl is None:
            return {"hits": []}
        f = frame if frame is not None else world.frame()
        th, tw = tpl.shape
        fh, fw = f.shape
        return {"template": name, "hits": [
            {"score": round(s, 4), "x": x, "y": y,
             "cx": (x + tw / 2) / fw, "cy": (y + th / 2) / fh}
            for s, x, y in screen.match(f, tpl, threshold)]}

    def status():
        return {"pil": True, "can_read_prices": True, "glyphs": [],
                "templates": ["boss_door", "boss_pinata", "interact", "no_keys"],
                "regions": {}, "window": [0, 0, W, H], "frame": [H, W]}

    hid.roblox_foreground = lambda match="Roblox": True
    hid.focus_roblox = lambda match="Roblox": True
    screen.grab_window, screen.find, screen.status = grab_window, find, status
    automation._log_count = lambda kind: world.counts.get(kind, 0)
    automation._last_event = lambda kind: world.last.get(kind)
    automation._run_counter = lambda: 7

    def restore():
        for k, v in orig_hid.items():
            setattr(hid, k, v)
        for k, v in orig.items():
            setattr(screen, k, v)
        for k, v in orig_log.items():
            setattr(automation, k, v)
    return restore


BOSS_EXPECT = {
    "boss_clean": "opens the room and sees the pinata through",
    "boss_no_key": "aborts on a refused key instead of pressing again",
    "boss_stuck_out": "steps back into the damage box when the log says it is out",
    "boss_absent": "presses nothing when there is no boss room",
}


def run_boss(scenario="boss_clean"):
    """Run boss_breaker against a scripted room. Returns what it did."""
    world = FakeBossWorld(scenario)
    restore = _install_boss(world)
    try:
        opts = {**automation.DEFAULT_OPTS,
                "dry_run": False, "require_foreground": False,
                "camera_sweeps": 2, "boss_approach_steps": 6,
                "boss_wait_max_s": 0, "boss_break_max_s": 30,
                "step_hold_s": 0, "match_threshold": 0.78}
        sess = BossSession(world)
        emitted = []
        ctx = automation.Ctx(sess, 0, opts, lambda step, state, detail="":
                             emitted.append((step, state, str(detail)[:90])))

        class Probe(automation.Runner):
            def _emit(self, step, state, detail=""):
                emitted.append((step, state, str(detail)[:90]))

        runner = Probe()
        runner.run_id, runner.session, runner.ctx = 0, sess, ctx
        runner.routine, runner.state = automation.BOSS_BREAKER, "running"
        try:
            outcome = runner._one_pass(automation.BOSS_BREAKER, ctx)
        except Exception as exc:
            outcome = f"raised:{type(exc).__name__}"

        taps = [e for e in sess.log if e["kind"] == "tap"]
        nudged = any(s == "break" and st == "act" for s, st, _ in emitted)
        if scenario == "boss_absent":
            ok = not taps and ctx.bosses == 0
        elif scenario == "boss_no_key":
            ok = outcome == automation.ABORT and len(taps) == 1
        elif scenario == "boss_stuck_out":
            ok = nudged and ctx.bosses == 1
        else:
            ok = ctx.bosses == 1
        return {"scenario": scenario, "outcome": outcome, "ok": bool(ok),
                "expected": BOSS_EXPECT[scenario], "spent": 0, "bought": [],
                "bosses": ctx.bosses, "keys_used": ctx.keys_used,
                "presses": len(taps), "steps": emitted[-14:]}
    finally:
        restore()


BOSS_SCENARIOS = list(BOSS_EXPECT)


def run_all():
    """Every scenario of every rehearsable routine, each judging itself.

    Each result carries its own `ok`, because the pass criteria differ per
    routine: the buy path is judged on whether it spent, the keeper on where it
    left the level. A single caller-side heuristic cannot say both.
    """
    out = []
    for s in SCENARIOS:
        r = run(s)
        r["expected"] = ("buys the stand" if s == "clean" else "spends nothing")
        r["ok"] = bool(r["bought"]) == (s == "clean")
        out.append(r)
    out.extend(run_maze(s) for s in MAZE_SCENARIOS)
    out.extend(run_boss(s) for s in BOSS_SCENARIOS)
    return out
