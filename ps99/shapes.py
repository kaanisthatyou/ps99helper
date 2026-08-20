"""5.2 - shape normalisation, baseline subtraction and the durable catalog.

2.6: 6,160 lines collapsed to 611 shapes; the top 20 shapes are 70.3% of all
volume. Subtracting a learned baseline therefore removes ~70% of the noise
before anything else looks at it.
"""
import re
from datetime import datetime, timezone

from . import db

_BS = chr(92)

_NORMALISERS = [
    (re.compile(r"0x[0-9a-fA-F]+"), "<ADDR>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<GUID>"),
    (re.compile(r"rbxassetid://\d+"), "rbxassetid://<N>"),
    (re.compile(r"https?://\S+"), "<URL>"),
    (re.compile("[A-Za-z]:" + _BS * 2 + r"\S+"), "<PATH>"),
    (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "<IP>"),
    (re.compile(r"-?\d+\.\d+"), "<F>"),
    (re.compile(r"\b\d+\b"), "<N>"),
    (re.compile(r"'[^']*'"), "'<S>'"),
    (re.compile(r"\s+"), " "),
]


def normalise(msg: str) -> str:
    s = msg
    for pat, rep in _NORMALISERS:
        s = pat.sub(rep, s)
    return s.strip()


def shape_of(rec: dict) -> str:
    """Tag plus normalised message. The tag matters: the same words under
    CreatorWarning and Output are different events."""
    return f"[{rec.get('tag','')}] {normalise(rec.get('msg',''))}"


class ShapeCatalog:
    """Persistent. Wiping the session buffer must never touch this."""

    def __init__(self, version=""):
        self.version = version
        self._pending = {}
        self._known = None

    def known(self):
        if self._known is None:
            self._known = {r["shape"]: r for r in db.q("SELECT * FROM shapes")}
        return self._known

    def observe(self, shape: str, sample: str) -> bool:
        """Record one occurrence. Returns True if the shape is novel."""
        now = datetime.now(timezone.utc).isoformat()
        known = self.known()
        novel = shape not in known
        if novel:
            db.ex(
                "INSERT OR IGNORE INTO shapes"
                "(shape,label,first_seen,last_seen,first_version,last_version,count,baseline,sample)"
                " VALUES(?,?,?,?,?,?,0,0,?)",
                (shape, None, now, now, self.version, self.version, sample[:400]),
            )
            known[shape] = {"shape": shape, "label": None, "count": 0, "baseline": 0}
        self._pending[shape] = self._pending.get(shape, 0) + 1
        known[shape]["count"] = known[shape].get("count", 0) + 1
        return novel

    def flush(self):
        if not self._pending:
            return
        now = datetime.now(timezone.utc).isoformat()
        c = db.conn()
        for shape, n in self._pending.items():
            c.execute(
                "UPDATE shapes SET count=count+?, last_seen=?, last_version=? WHERE shape=?",
                (n, now, self.version, shape),
            )
        c.commit()
        self._pending.clear()

    def is_baseline(self, shape: str) -> bool:
        r = self.known().get(shape)
        return bool(r and r.get("baseline"))


def mark_baseline(top_n=None, shapes=None):
    """Freeze the current noise profile. Either an explicit list, or the N
    highest-volume shapes -- which by 2.6 is nearly all of the volume."""
    if shapes:
        for s in shapes:
            db.ex("UPDATE shapes SET baseline=1 WHERE shape=?", (s,))
        return len(shapes)
    n = top_n or 20
    rows = db.q("SELECT shape FROM shapes ORDER BY count DESC LIMIT ?", (n,))
    for r in rows:
        db.ex("UPDATE shapes SET baseline=1 WHERE shape=?", (r["shape"],))
    return len(rows)


def clear_baseline():
    db.ex("UPDATE shapes SET baseline=0")


def stats():
    tot = db.one("SELECT COUNT(*) c, COALESCE(SUM(count),0) n FROM shapes") or {"c": 0, "n": 0}
    base = db.one("SELECT COUNT(*) c, COALESCE(SUM(count),0) n FROM shapes WHERE baseline=1") \
        or {"c": 0, "n": 0}
    once = db.one("SELECT COUNT(*) c FROM shapes WHERE count<=1") or {"c": 0}
    top = db.q("SELECT shape,count,label,baseline FROM shapes ORDER BY count DESC LIMIT 20")
    cover = (base["n"] / tot["n"] * 100) if tot["n"] else 0.0
    return {
        "shapes": tot["c"],
        "lines": tot["n"],
        "baseline_shapes": base["c"],
        "baseline_coverage_pct": round(cover, 1),
        "singleton_pct": round(once["c"] / tot["c"] * 100, 1) if tot["c"] else 0.0,
        "top": top,
    }


# --- 5.2 auto-parser generation -------------------------------------------

_FIELD_RE = re.compile(r"(\w+)=(<[NFS]>|'<S>'|<GUID>|<ADDR>)")


def propose_parser(shape: str):
    """Turn a labelled shape into named capture groups.

    'STRAY BREAKABLE <S> ... onPath=<N> pathIndex=<N>' proposes onPath, pathIndex
    as live fields with no code written.
    """
    fields = []
    for name, token in _FIELD_RE.findall(shape):
        kind = {"<N>": "int", "<F>": "float"}.get(token, "str")
        fields.append({"name": name, "type": kind})
    pattern = re.escape(shape)
    pattern = pattern.replace(re.escape("<N>"), r"(?P<%s>-?\d+)")
    pattern = pattern.replace(re.escape("<F>"), r"(?P<%s>-?[\d.]+)")
    return {"shape": shape, "fields": fields,
            "hint": "regex skeleton with %s placeholders for the named groups",
            "skeleton": pattern}
