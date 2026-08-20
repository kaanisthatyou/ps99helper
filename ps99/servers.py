"""Server hopping. Spec 5.1's rejoin, generalised into a search.

The watchdog already knew how to relaunch into a *specific* server
(`roblox://experiences/start?placeId=…&gameInstanceId=<jobId>`). Hopping is the
same primitive pointed at a server we have not seen yet.

Roblox publishes the live server list at
`https://games.roblox.com/v1/games/<placeId>/servers/Public`, unauthenticated,
with `id` (the jobId), `playing`, `maxPlayers`, `fps` and `ping` per server. So
picking a target is a data problem, not a vision problem -- no clicking through
the in-game server browser.

**How a hop is confirmed.** Launching a URI tells us nothing; the client may
fail, queue, or land somewhere else entirely. The client log settles it: every
join writes

    ! Joining game '<jobId>' place 8737899170 at <ip>

which `parse.py` already extracts. A hop is therefore *verified* by watching for
a join line carrying the jobId we asked for -- and a hop that never produces one
is a failure the routine can retry, not a silent no-op.

**Why the visited ledger matters.** Without one, the picker walks straight back
into the server it just left: it is usually the emptiest and cheapest to join.
Visited jobIds are remembered with a timestamp and skipped for a cooldown.
"""
import json
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from . import config, db

LIST_URL = "https://games.roblox.com/v1/games/{place}/servers/Public"

# A server we left is the one most likely to have room, so it is also the one
# the picker will loop back into forever if nothing stops it.
REVISIT_COOLDOWN_S = 2 * 3600


def _get(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(place_id=config.PLACE_ID, pages=2, limit=100, order="Asc"):
    """Live public servers. `pages` bounds the walk -- the list is enormous."""
    out, cursor = [], None
    for _ in range(max(1, pages)):
        url = f"{LIST_URL.format(place=place_id)}?limit={limit}&sortOrder={order}"
        if cursor:
            url += f"&cursor={urllib.parse.quote(cursor)}"
        try:
            body = _get(url)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {"error": str(exc)[:180], "servers": out}
        out += body.get("data") or []
        cursor = body.get("nextPageCursor")
        if not cursor:
            break
    return {"servers": out}


def _visited():
    rows = db.q("SELECT job_id, seen FROM hops")
    return {r["job_id"]: r["seen"] for r in rows}


def pick(place_id=config.PLACE_ID, pages=2, min_free=1, max_ping=250,
         min_fps=30, avoid_full=True, exclude=()):
    """Choose the next server: unvisited, responsive, and with room to join.

    Sorted by ping then by emptiness. An empty server is quieter to farm in and
    is far less likely to bounce the join for being full between the list read
    and the launch.
    """
    got = fetch(place_id, pages=pages)
    if got.get("error") and not got.get("servers"):
        return {"error": got["error"], "server": None}
    now = time.time()
    seen = _visited()
    cands = []
    for s in got["servers"]:
        jid = s.get("id")
        if not jid or jid in exclude:
            continue
        prev = seen.get(jid)
        if prev:
            try:
                if now - datetime.fromisoformat(prev).timestamp() < REVISIT_COOLDOWN_S:
                    continue
            except ValueError:
                pass
        playing, cap = s.get("playing") or 0, s.get("maxPlayers") or 0
        if avoid_full and cap and cap - playing < min_free:
            continue
        if s.get("ping") and s["ping"] > max_ping:
            continue
        if s.get("fps") and s["fps"] < min_fps:
            continue
        cands.append({"job_id": jid, "playing": playing, "max": cap,
                      "ping": round(s.get("ping") or 0), "fps": round(s.get("fps") or 0)})
    cands.sort(key=lambda c: (c["ping"], c["playing"]))
    return {"server": cands[0] if cands else None, "candidates": len(cands),
            "scanned": len(got["servers"])}


def uri(job_id, place_id=config.PLACE_ID):
    if not job_id:
        return None
    return (f"roblox://experiences/start?placeId={place_id}"
            f"&gameInstanceId={job_id}")


def launch(job_id, place_id=config.PLACE_ID, dry_run=True):
    """Fire the join URI. Records the attempt whether or not it lands."""
    u = uri(job_id, place_id)
    if not u:
        return {"error": "no job id"}
    now = datetime.now(timezone.utc).isoformat()
    db.ex("INSERT INTO hops(job_id,seen,launched,confirmed) VALUES(?,?,?,0)"
          " ON CONFLICT(job_id) DO UPDATE SET seen=excluded.seen,"
          " launched=excluded.launched", (job_id, now, now))
    if dry_run:
        return {"dry_run": True, "uri": u, "job_id": job_id}
    try:
        # start via the shell so the roblox:// protocol handler resolves
        subprocess.Popen(["cmd", "/c", "start", "", u], close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        return {"error": str(exc)[:180], "uri": u}
    return {"launched": True, "uri": u, "job_id": job_id}


def confirm(job_id, timeout_s=90, poll_s=2.0, since=None):
    """Wait for the client log to report joining exactly `job_id`.

    This is the only honest confirmation available: the launcher is fire and
    forget, and the client can fail, queue or land elsewhere without telling us.
    """
    from . import supervisor
    end = time.time() + timeout_s
    while time.time() < end:
        cur = None
        try:
            sup = supervisor.SUP
            cur = sup.analyzer.job_id if sup.analyzer else None
        except Exception:
            cur = None
        if cur and job_id and cur.lower() == job_id.lower():
            db.ex("UPDATE hops SET confirmed=1 WHERE job_id=?", (job_id,))
            return {"confirmed": True, "job_id": job_id,
                    "waited_s": round(timeout_s - (end - time.time()), 1)}
        time.sleep(poll_s)
    return {"confirmed": False, "job_id": job_id, "waited_s": timeout_s,
            "reason": "no join line for this jobId within the timeout"}


def history(limit=40):
    return db.q("SELECT * FROM hops ORDER BY seen DESC LIMIT ?", (limit,))


def status():
    row = db.one("SELECT COUNT(*) c, SUM(confirmed) ok FROM hops") or {}
    return {"visited": row.get("c") or 0, "confirmed": row.get("ok") or 0,
            "cooldown_h": REVISIT_COOLDOWN_S / 3600}


import urllib.parse  # noqa: E402  (used by fetch's cursor quoting)
