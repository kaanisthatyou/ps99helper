"""3.1 / 6.1 - the public BIG Games API and the config change watcher.

No auth, no quota: /collections and /collection/<name> are free. Every item
carries dateModified and hashShort, so diffing hashes detects new eggs, changed
odds and new pets as they ship -- before any wiki.

6.1's bonus: a config change moves hashShort; an FFlag change (4.2) does not.
Seeing one without the other tells you which of the two happened.
"""
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config, db

CACHE_TTL = 6 * 3600


def _get(url, timeout=45):
    req = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collection(name, max_age=CACHE_TTL, force=False):
    """Disk-cached. The collections are large and change on the order of days."""
    config.ensure_dirs()
    path = Path(config.CACHE) / f"collection_{name}.json"
    if not force and path.exists() and time.time() - path.stat().st_mtime < max_age:
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            pass
    data = _get(f"{config.API_BASE}/collection/{name}")
    items = data.get("data", data)
    path.write_text(json.dumps(items), "utf-8")
    return items


def collections(force=False):
    path = Path(config.CACHE) / "collections.json"
    config.ensure_dirs()
    if not force and path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL:
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            pass
    data = _get(f"{config.API_BASE}/collections")
    items = data.get("data", data)
    path.write_text(json.dumps(items), "utf-8")
    return items


def cache_state():
    p = Path(config.CACHE)
    out = []
    if p.exists():
        for f in sorted(p.glob("collection_*.json")):
            out.append({"name": f.stem.replace("collection_", ""),
                        "age_h": round((time.time() - f.stat().st_mtime) / 3600, 1),
                        "kb": round(f.stat().st_size / 1024)})
    return out


# --- 6.1 config change watcher --------------------------------------------

WATCHED = ["Eggs", "Pets", "Enchants", "Charms", "Potions", "Buffs", "Boosts",
           "Mastery", "Lootboxes", "Upgrades"]


def scan_hashes(names=None, force=True):
    """Diff hashShort per item and record every add/change."""
    names = names or WATCHED
    now = datetime.now(timezone.utc).isoformat()
    changes = []
    for coll in names:
        try:
            items = collection(coll, force=force)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            changes.append({"collection": coll, "name": "*", "kind": "error",
                            "old_hash": None, "new_hash": str(exc)[:120]})
            continue
        prev = {r["name"]: r for r in db.q(
            "SELECT * FROM config_hashes WHERE collection=?", (coll,))}
        for it in items:
            name = it.get("configName") or it.get("category") or "?"
            h = it.get("hashShort")
            mod = it.get("dateModified")
            old = prev.get(name)
            if old is None:
                kind = "new"
            elif old["hash_short"] != h:
                kind = "changed"
            else:
                kind = None
            if kind:
                changes.append({"collection": coll, "name": name, "kind": kind,
                                "old_hash": old["hash_short"] if old else None,
                                "new_hash": h})
                db.ex("INSERT INTO config_changes(detected,collection,name,old_hash,new_hash,kind)"
                      " VALUES(?,?,?,?,?,?)",
                      (now, coll, name, old["hash_short"] if old else None, h, kind))
            db.ex("INSERT INTO config_hashes(collection,name,hash_short,modified,seen)"
                  " VALUES(?,?,?,?,?) ON CONFLICT(collection,name) DO UPDATE SET"
                  " hash_short=excluded.hash_short, modified=excluded.modified, seen=excluded.seen",
                  (coll, name, h, mod, now))
    db.kv_set("hash_scan_at", now)
    # The first scan is a seed, not a change report.
    seeded = db.kv_get("hash_seeded", False)
    if not seeded:
        db.kv_set("hash_seeded", True)
        db.ex("DELETE FROM config_changes WHERE kind='new'")
        return {"seeded": True, "tracked": db.one("SELECT COUNT(*) c FROM config_hashes")["c"],
                "changes": [c for c in changes if c["kind"] != "new"], "at": now}
    return {"seeded": False, "changes": changes, "at": now,
            "tracked": db.one("SELECT COUNT(*) c FROM config_hashes")["c"]}


def recent_changes(limit=50):
    return db.q("SELECT * FROM config_changes ORDER BY id DESC LIMIT ?", (limit,))


def watcher_status():
    return {
        "last_scan": db.kv_get("hash_scan_at"),
        "seeded": db.kv_get("hash_seeded", False),
        "tracked": (db.one("SELECT COUNT(*) c FROM config_hashes") or {"c": 0})["c"],
        "changes": (db.one("SELECT COUNT(*) c FROM config_changes") or {"c": 0})["c"],
        "watched": WATCHED,
    }
