"""Human-readable live feed.

The raw log is machine chatter -- `STRAY BREAKABLE 'Vault (Fiesta)' at
-580.74, 105.16, -5623.63 -> cell (-1,1) key=97: occupied but NOT BUILT` is a
fact about the maze generator, not a sentence. This module turns each parsed
event into one plain line saying what happened in the game.

What it cannot do: on-screen point pop-ups (+3 / +1), the maze tier number, the
Fiesta Goals sidebar and "You have unlocked room 5!" are **not written to the
log at all** -- a full-vocabulary search across every retained log finds zero
occurrences of `points`, `Tier`, `Goals` or `unlocked room`. SPEC 2.5 predicted
this. Those need either the authorised API (profile Goals/Statistics) or the
vision plane. The feed marks the events that *do* earn points so the moment is
visible even when the amount is not.
"""

# 4.3 -- the in-game machine renders these five tiers
MACHINE_TIERS = {"1": "Damage", "2": "Key", "3": "Huge", "4": "Titanic", "5": "Gargantuan"}

# Events that are a point-earning moment in the game, even though the log never
# says how many points landed.
POINT_EVENTS = {"prize_portal"}

# Benign and constant (~5/run, 1513 across a session). Kept out of the feed by
# default; its *rate* is the health metric instead (6.5).
#
# `asset_fail` joins them at 951 occurrences across the retained logs -- one bad
# thumbnail is not an event, the burst rate is. `play_session` is bookkeeping
# that always accompanies a join line the feed already prints.
QUIET = {"recovered_room", "ssl_fail", "asset_fail", "play_session"}

# 4.3 -- which effect each Luck Machine row is counting down.
MACHINE_ROWS = {
    "DurationDamage": "Damage", "DurationKey": "Key", "DurationHuge": "Huge",
    "DurationTitanic": "Titanic", "DurationGargantuan": "Gargantuan",
}

# What AutoTap means by each stall reason, in words.
STALL_REASONS = {
    "no-breakable": "nothing spawned in range",
    "outside-breakable-zone": "you are standing outside the breakable zone",
}


def humanise(rec, run_index=None):
    """One parsed record -> a feed entry, or None if it is not worth a line."""
    kind = rec.get("kind")
    f = rec.get("fields", {})
    if not kind or kind in QUIET:
        return None

    if kind == "maze_load":
        return _e("run", "info", f"Run #{run_index} started", run_index)

    if kind == "spawn_leave":
        return _e("door", "info", "Left the spawn room, into the maze", run_index)

    if kind == "prize_portal":
        return _e("prize", "good", "Reached the PRIZE ROOM", run_index, points=True,
                  detail="prize rooms are where Fiesta Gift points come from")
    if kind == "prize_leave":
        return _e("door", "info", "Left the prize room", run_index)

    if kind == "stuck_room":
        room = f.get("room")
        # seen / unreachable separate the two defects that produce an identical
        # symptom: nothing was ever placed, versus it was placed behind a wall.
        seen, unre = f.get("seen"), f.get("unreachable")
        why = None
        if seen is not None:
            if seen == "0":
                why = "the generator placed nothing in it"
            elif unre == seen:
                why = f"all {seen} breakables in it are walled off"
            else:
                why = f"{seen} seen, {unre} of them unreachable"
        base = ("the reproducible room-2 generation defect (2.3)" if room == "2" else None)
        return _e("stall", "warn", f"Room {room} sat empty for {f.get('secs')}s",
                  run_index, detail=why or base)

    if kind == "stray_breakable":
        item = f.get("item", "loot")
        if f.get("reason") == "occupied but NOT BUILT":
            step = f.get("pathindex")
            where = f" at step {step} of the path" if step else ""
            early = step is not None and int(step) <= 5
            return _e("walled", "warn" if early else "info",
                      f"{item} is walled off and unreachable{where}", run_index,
                      detail="found early -- this run is already degraded" if early else None)
        return _e("walled", "info", f"{item} spawned outside the maze", run_index)

    if kind == "autoraid_restart":
        return _e("restart", "bad",
                  f"AutoRaid gave up on room {f.get('room')} after {f.get('secs')}s "
                  "and restarted the run", run_index)

    if kind == "not_farmable":
        b = f.get("breakables")
        extra = f" with {b} breakables" if b is not None else ""
        return _e("stall", "warn",
                  f"Room {f.get('room')} never became farmable in {f.get('secs')}s{extra}",
                  run_index)

    if kind == "eternal_restart":
        return _e("restart", "warn", "Eternal run restarted",
                  run_index, detail="the server countdown keeps running")

    if kind == "machine_tier":
        t = f.get("tier")
        row = MACHINE_ROWS.get(f.get("row") or "", MACHINE_TIERS.get(t, "?"))
        return _e("machine", "info",
                  f"Luck machine {row} row is showing tier {t}", run_index)
    if kind == "machine_row_cloned":
        row = MACHINE_ROWS.get(f.get("row") or "", f.get("row"))
        return _e("machine", "warn",
                  f"The client built a {row} row its own prefab does not ship",
                  run_index,
                  detail="a machine tier arriving ahead of the prefab -- worth a look")
    if kind == "machine_found":
        return _e("machine", "info", "Found the Eternal Maze machine", run_index)

    if kind == "autotap_stall":
        why = STALL_REASONS.get(f.get("reason"), f.get("reason"))
        where = f.get("instance")
        return _e("stall", "warn",
                  f"No damage landed for {f.get('secs')}s in {where}", run_index,
                  detail=f"{why} — the pets are swinging at nothing")

    if kind == "teleport_blocked":
        dest = f.get("dest") or "somewhere"
        if f.get("by") == "Variables":
            return _e("door", "info", f"Teleport to {dest} refused by client state",
                      run_index, detail=f.get("detail"))
        return _e("door", "info", f"{dest} is still locked", run_index,
                  detail="you do not meet its zone requirement yet")

    if kind == "remote_dropped":
        remote = (f.get("remote") or "").rsplit(".", 1)[-1]
        return _e("alert", "warn",
                  f"Client dropped {f.get('dropped')} {remote} events", run_index,
                  detail="the client's own queue overflowed — the display is behind "
                         "the server, not the other way round")

    if kind == "disconnect_code":
        return _e("alert", "bad", f"Client sent disconnect code {f.get('code')}",
                  run_index, detail="Roblox's own reason code, logged on the way out")

    if kind == "migration":
        msg = (f.get("msg") or "")[:90]
        level = "warn" if "BAIL" in msg else "info"
        return _e("door", level, f"World migration: {msg}", run_index)

    if kind == "portal_taken":
        return _e("door", "warn", "Portal was already taken by someone else", run_index)

    if kind == "join":
        return _e("join", "info", "Joined a server", run_index)
    if kind == "join_loadtime":
        return None
    if kind == "disconnect":
        return _e("alert", "bad", "Disconnected from the server", run_index)
    if kind == "access_code":
        return _e("join", "info", "Private-server code captured", run_index,
                  detail="held locally as a secret, never exported (7.3)")
    return None


def run_finished(index, seconds, floor, hang_threshold):
    """Runs end between log lines, so the analyzer emits this one itself."""
    if seconds >= hang_threshold:
        return _e("hang", "bad", f"Run #{index} hung for {seconds:.0f}s", index,
                  detail="past the watchdog threshold -- this is the recoverable kind")
    level = "warn" if seconds >= floor * 1.35 else "good"
    return _e("run", level, f"Run #{index} finished in {seconds:.1f}s", index)


def _e(icon, level, text, run, detail=None, points=False):
    return {"icon": icon, "level": level, "text": text, "run": run,
            "detail": detail, "points": points}
