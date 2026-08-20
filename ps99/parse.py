"""Log line -> typed event.

Every pattern here was taken off a real 6,977-line client log, not guessed.
Section references point at SPEC.md.
"""
import re
from datetime import datetime, timezone

# 2.1 -- dual timestamps: ISO wall clock AND session-relative seconds.
# "2026-08-19T05:37:29.679Z,161.679657,0964,6,Warning [FLog::CreatorWarning] ..."
LINE_RE = re.compile(
    r"^(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z),"
    r"(?P<rel>\d+\.\d+),"
    r"(?P<thread>[0-9a-f]+),"
    r"(?P<level>\d+)"
    r"(?:,(?P<sev>\w+))?"
    r"\s*(?:\[(?P<tag>[^\]]+)\]\s*)?"
    r"(?P<msg>.*)$"
)

FILENAME_RE = re.compile(
    r"^(?P<version>[\d.]+)_(?P<stamp>\d{8}T\d{6}Z)_(?P<type>Player|Studio)_(?P<id>[0-9A-F]+)_last\.log$"
)

# --- game-side signatures --------------------------------------------------

PATTERNS = [
    # 2.2 -- the run counter. 309 loads mapped 1:1 to maze ids 3..311.
    ("maze_load", re.compile(r"load instance module FiestaMaze")),

    # 2.3 -- 68/68 of these were _Room2. Room-specific by design.
    # The seen / unreachable / destroyed triple is the diagnosis: seen=0 means
    # the generator never placed anything, seen>0 with unreachable=seen means it
    # placed loot behind a wall. Those are two different defects and the earlier
    # version of this pattern threw both counters away.
    ("stuck_room", re.compile(
        r"\[AutoRaid\] STUCK empty room (?P<room>\d+) \((?P<secs>[\d.]+)s\)"
        r".*?zone=(?P<zone>\w+)"
        r"(?: seen=(?P<seen>\d+) unreachable=(?P<unreachable>\d+) destroyed=(?P<destroyed>\d+))?"
        r"(?:.*?bossZones seen=(?P<boss_seen>\d+) unreachable=(?P<boss_unreachable>\d+))?"
        r"(?:.*?cellBuilt=(?P<cellbuilt>\w+))?"
        r".*?raid=(?P<raid>\d+) maze=(?P<maze>\d+)")),

    # The pets are swinging at nothing. AutoTap says so with a reason and the
    # instance it happened in -- the difference between "no breakable spawned"
    # and "you walked out of the zone" is the difference between a game bug and
    # a positioning problem, and only this line distinguishes them.
    ("autotap_stall", re.compile(
        r"\[AutoTap:Stall\] no confirmed damage for (?P<secs>[\d.]+)s"
        r" -- reason=(?P<reason>[\w-]+) instance=(?P<instance>\w+)"
        r" inDottedBox=(?P<dotted>\w+)")),

    # Why a teleport did not happen. Two distinct blockers on one shape:
    # a client-state variable (cannon / rebirthing) or a zone requirement.
    ("teleport_blocked", re.compile(
        r"\[DEBUG_TELEPORT\] CanTeleportTo\(\"(?P<dest>[^\"]*)\"\)"
        r" blocked by (?P<by>[\w.]+):\s*(?P<detail>.*)$")),

    # The client dropped replicated events because its own queue overflowed.
    # Dropped Breakables_UpdatePets events mean the pet display is behind the
    # server, not that the server is.
    ("remote_dropped", re.compile(
        r"Remote event invocation queue exhausted for (?P<remote>[\w.]+);"
        r".*?\((?P<dropped>\d+) events? dropped\)")),

    # Roblox's own disconnect code, distinct from the text-matched `disconnect`
    # below: this one fires on the way *out* and carries the numeric reason.
    ("disconnect_code", re.compile(r"Sending disconnect with reason: (?P<code>\d+)")),

    ("play_session", re.compile(r"Entered play session\.")),

    # World-to-world teleports run a migration sequence; a BAIL line in it is
    # why you landed back where you started.
    ("migration", re.compile(r"\[Migration(?::(?P<phase>\w+))?\] (?P<msg>.+)$")),

    # 6.5 -- asset health. A thumbnail that will not load is a rate metric, and
    # a DnsResolve burst here precedes the disconnects rather than following.
    ("asset_fail", re.compile(
        r"Asset \((?P<class>\w+)\) \"(?P<uri>[^\"]+)\" load failed"
        r"(?:(?: in (?P<where>\S+))?: (?P<why>.+))?$")),

    ("portal_taken", re.compile(r"This portal is already taken!")),

    # 2.3 -- loot placed in cells the generator never built. pathIndex is the
    # early-abort signal: detected seconds into the run.
    # Two distinct reasons on this shape: "occupied but NOT BUILT" (unreachable
    # loot, the early-abort signal) and "NOT OCCUPIED" (outside the maze, and
    # carrying no pathIndex) -- so the tail fields are optional.
    ("stray_breakable", re.compile(
        r"STRAY BREAKABLE '(?P<item>[^']+)'.*?cell \((?P<cx>-?\d+),(?P<cy>-?\d+)\) key=(?P<key>\d+): "
        r"(?P<reason>occupied but NOT BUILT|NOT OCCUPIED)"
        r"(?:.*?onPath=(?P<onpath>\w+) pathIndex=(?P<pathindex>\d+))?"
        r".*?builtCells=(?P<built>\d+) clearedCells=(?P<cleared>\d+)")),

    # 2.3 -- benign, ~5/run. The RATE is the health metric (6.5).
    ("recovered_room", re.compile(
        r"recovered a room event that landed before the raid handle "
        r"\(raid=(?P<raid>\d+) room=(?P<room>\d+)\)")),

    # 2.4 -- the open question. 9 in 309 runs.
    ("prize_portal", re.compile(
        r"end-room to prize room portal FIRED.*?Rooms\.(?P<room>\w+).*?eternal=(?P<eternal>\w+)")),
    ("prize_leave", re.compile(r"prize-room leave portal FIRED")),

    ("eternal_restart", re.compile(r"RESTARTING an ETERNAL run")),
    ("not_farmable", re.compile(
        r"\[AutoRaid\] room (?P<room>\d+) never became farmable in (?P<secs>[\d.]+)s"
        r"(?: \(cellBuilt=(?P<built>\w+) breakables=(?P<breakables>\d+)\))?")),

    # BIG Games' own recovery firing: AutoRaid gave up and restarted the run.
    # Seeing this means the maze failed, not that the app did something.
    ("autoraid_restart", re.compile(
        r"\[AutoRaid\] empty room watchdog fired in room (?P<room>\d+) after (?P<secs>[\d.]+)s")),

    # The player actually entering the maze -- the run's real start line.
    ("spawn_leave", re.compile(r"spawn-room leave portal FIRED")),

    # 4.3 -- machine tiers render as icons; the multiplier itself is not logged.
    # The trailing GUI path names the row (DurationDamage / DurationKey / ...),
    # which is what the tier number actually refers to.
    ("machine_tier", re.compile(
        r"\[FiestaLuckMachine\] tier (?P<tier>\d+) icon -> rbxassetid://(?P<asset>\d+)"
        r"(?:.*?Items\.(?P<row>\w+)\.)?")),
    # The client is building a row its own prefab does not ship -- how a new
    # machine tier shows up before any patch notes do.
    ("machine_row_cloned", re.compile(
        r"\[FiestaLuckMachine\] row (?P<row>\w+) is not in the prefab"
        r" -- cloned it from (?P<from>\w+) at LayoutOrder (?P<order>\d+)")),
    ("machine_found", re.compile(r"\[EternalMaze\] machine found")),

    # 5.1 -- rejoin needs the jobId of the server you were on.
    ("join", re.compile(
        r"! Joining game '(?P<jobid>[0-9a-fA-F-]{36})' place (?P<place>\d+) at (?P<ip>[\d.]+)")),
    ("join_loadtime", re.compile(
        r"Report game_join_loadtime: placeid:(?P<place>\d+), join_time:(?P<jt>[\d.]+),"
        r" universeid:(?P<universe>\d+).*?userid:(?P<userid>\d+)")),

    # 7.3 -- captured so the watchdog can relaunch a private server; never exported raw.
    ("access_code", re.compile(r"accessCode[\"'=: ]{1,4}(?P<code>[0-9a-fA-F-]{8,})")),

    # Kept apart from disconnects on purpose: SslConnectFail fired 136 times in
    # one healthy session. It is a rate metric (6.5), not an incident.
    ("ssl_fail", re.compile(r"SslConnectFail")),
    ("disconnect", re.compile(
        r"(Disconnect(ed)? from server|connection lost|Client:Disconnect|"
        r"DisconnectReason|Received disconnect)", re.I)),
]


def parse_line(raw: str):
    """Return a dict for a raw log line, or None if it is not a timestamped line."""
    m = LINE_RE.match(raw)
    if not m:
        return None
    d = m.groupdict()
    rec = {
        "iso": d["iso"],
        "rel": float(d["rel"]),
        "tag": d["tag"] or "",
        "sev": d["sev"] or "",
        "msg": d["msg"],
        "raw": raw,
        "kind": None,
        "fields": {},
    }
    for kind, pat in PATTERNS:
        mm = pat.search(raw)
        if mm:
            rec["kind"] = kind
            rec["fields"] = {k: v for k, v in (mm.groupdict() or {}).items() if v is not None}
            break
    return rec


def iso_to_dt(iso: str):
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_filename(name: str):
    m = FILENAME_RE.match(name)
    if not m:
        return None
    d = m.groupdict()
    try:
        d["started"] = datetime.strptime(d["stamp"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        d["started"] = None
    return d
