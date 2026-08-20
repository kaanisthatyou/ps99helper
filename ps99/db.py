"""SQLite store.

Two lifetimes (5.2): the session buffer is disposable, the shape catalog is the
durable asset. They live in separate tables and are deleted separately.
"""
import json
import sqlite3
import threading

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    session_id    TEXT NOT NULL,
    maze_index    INTEGER,
    started_iso   TEXT,
    started_rel   REAL,
    duration_s    REAL,
    ended_rel     REAL,
    stuck_room2   INTEGER DEFAULT 0,
    unreachable   INTEGER DEFAULT 0,
    recovered     INTEGER DEFAULT 0,
    prize_room    INTEGER DEFAULT 0,
    eternal_restart INTEGER DEFAULT 0,
    hang          INTEGER DEFAULT 0,
    log_file      TEXT
);
CREATE INDEX IF NOT EXISTS runs_session ON runs(session_id, maze_index);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    session_id  TEXT,
    ts_iso      TEXT,
    ts_rel      REAL,
    kind        TEXT,
    detail      TEXT,
    run_id      INTEGER
);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, ts_iso);

-- durable asset: survives session wipes, deleted only on explicit request
CREATE TABLE IF NOT EXISTS shapes (
    shape        TEXT PRIMARY KEY,
    label        TEXT,
    first_seen   TEXT,
    last_seen    TEXT,
    first_version TEXT,
    last_version TEXT,
    count        INTEGER DEFAULT 0,
    baseline     INTEGER DEFAULT 0,
    sample       TEXT
);

CREATE TABLE IF NOT EXISTS marks (
    id         INTEGER PRIMARY KEY,
    created    TEXT,
    note       TEXT,
    path       TEXT,
    lines      INTEGER,
    quota_used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS config_hashes (
    collection TEXT,
    name       TEXT,
    hash_short TEXT,
    modified   TEXT,
    seen       TEXT,
    PRIMARY KEY (collection, name)
);

CREATE TABLE IF NOT EXISTS config_changes (
    id         INTEGER PRIMARY KEY,
    detected   TEXT,
    collection TEXT,
    name       TEXT,
    old_hash   TEXT,
    new_hash   TEXT,
    kind       TEXT
);

-- 6.2: observed pulls per (egg, pet) feed the Bayesian posterior over live odds
CREATE TABLE IF NOT EXISTS pulls (
    id       INTEGER PRIMARY KEY,
    created  TEXT,
    egg      TEXT,
    pet      TEXT,
    count    INTEGER DEFAULT 1,
    source   TEXT
);

-- 3.3: per-UTC-day quota ledger, shared across every consumer of the account
CREATE TABLE IF NOT EXISTS quota (
    day       TEXT PRIMARY KEY,
    consumed  INTEGER DEFAULT 0,
    last_call TEXT
);

-- ==== economy plane (public, no auth, no quota) ====

-- /api/rap + /api/exists snapshots. Upstream caches RAP for 4h and publishes no
-- history at all, so the time series only exists if we keep it. Price *moves*
-- are the tradeable signal; the current level is public to everyone.
CREATE TABLE IF NOT EXISTS market (
    taken      TEXT NOT NULL,
    vkey       TEXT NOT NULL,      -- canonical variant key, see market.vkey()
    category   TEXT,
    name       TEXT,
    pt         INTEGER DEFAULT 0,  -- 1 golden, 2 rainbow
    sh         INTEGER DEFAULT 0,  -- shiny
    tn         INTEGER,            -- tier (enchants/potions)
    rap        REAL,
    exists_n   REAL,
    PRIMARY KEY (taken, vkey)
);
CREATE INDEX IF NOT EXISTS market_vkey ON market(vkey, taken);

-- observed transactions harvested from public booth/trade views. This is the
-- only real price tape in the game: RAP is a smoothed average BIG Games
-- publishes, these are individual fills with timestamps.
CREATE TABLE IF NOT EXISTS tape (
    id         INTEGER PRIMARY KEY,
    src        TEXT,               -- 'booth' | 'trade'
    kind       TEXT,               -- 'sale' | 'purchase' | NULL for trades
    seller     TEXT,               -- slug we harvested it from
    other_uid  TEXT,
    ts         INTEGER,
    item       TEXT,               -- the non-currency side, canonical vkey
    item_count REAL,
    diamonds   REAL,               -- currency side, 0 when item-for-item
    unit_price REAL,               -- diamonds / item_count
    raw        TEXT,
    UNIQUE(src, seller, ts, item, item_count, diamonds)
);
CREATE INDEX IF NOT EXISTS tape_item ON tape(item, ts);

-- crawler bookkeeping so a sweep can resume and we never re-hammer a profile
CREATE TABLE IF NOT EXISTS crawl (
    slug       TEXT PRIMARY KEY,
    uid        TEXT,
    username   TEXT,
    views      TEXT,
    last_seen  TEXT,
    last_ok    TEXT,
    entries    INTEGER DEFAULT 0,
    net_worth  REAL
);

-- snapshots of our own public profile: the gain tracker's spine (5.5) without
-- any OAuth, because a public read refreshes itself on the 30 min cooldown.
CREATE TABLE IF NOT EXISTS selfsnap (
    taken      TEXT PRIMARY KEY,
    fetched_at TEXT,
    profile    TEXT,
    inventory  TEXT,
    net_worth  REAL
);

-- 6.2 / 4.3: per-egg luck + odds inference from the lifetime ledger
CREATE TABLE IF NOT EXISTS oddsfit (
    computed   TEXT,
    egg        TEXT,
    pet        TEXT,
    trials     REAL,
    observed   REAL,
    stated     REAL,
    ratio      REAL,
    z          REAL,
    fflag      TEXT,
    PRIMARY KEY (egg, pet)
);

-- server hop ledger: without it the picker walks straight back into the
-- server it just left, which is usually the emptiest and cheapest to join.
CREATE TABLE IF NOT EXISTS hops (
    job_id    TEXT PRIMARY KEY,
    seen      TEXT,
    launched  TEXT,
    confirmed INTEGER DEFAULT 0
);

-- every automation run and every step it took, for the monitor tab
CREATE TABLE IF NOT EXISTS runs_auto (
    id        INTEGER PRIMARY KEY,
    routine   TEXT,
    started   TEXT,
    ended     TEXT,
    dry_run   INTEGER DEFAULT 1,
    outcome   TEXT,
    detail    TEXT,
    spent     REAL DEFAULT 0,
    acquired  TEXT
);

CREATE TABLE IF NOT EXISTS steps_auto (
    id        INTEGER PRIMARY KEY,
    run_id    INTEGER,
    ts        TEXT,
    step      TEXT,
    state     TEXT,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS steps_auto_run ON steps_auto(run_id, id);

-- ==== the rank plane ====

-- Goals beside Statistics beside Currency, one row per upstream refresh. This
-- is the substrate the goal-type verbs are learned from: without the three
-- side by side there is nothing to correlate a progress move against.
CREATE TABLE IF NOT EXISTS rank_snap (
    taken      TEXT PRIMARY KEY,
    fetched_at TEXT,               -- upstream's own timestamp; dedupes the cooldown
    rank       INTEGER,
    stars      INTEGER,
    completed  INTEGER,
    goals      TEXT,
    stats      TEXT,
    currency   TEXT
);

-- what a goal `Type` turns out to mean. `source` is the whole point:
-- 'confirmed' was proven by correlation, 'labelled' was typed in by a human,
-- anything else is absent and the UI says so rather than guessing out loud.
CREATE TABLE IF NOT EXISTS goal_types (
    type       INTEGER PRIMARY KEY,
    stat       TEXT,
    label      TEXT,
    source     TEXT,
    hits       INTEGER DEFAULT 0,
    candidates TEXT,               -- the surviving intersection, as JSON
    updated    TEXT,
    note       TEXT
);

-- per-UID goal lifetimes. A UID that stops being served after reaching its
-- amount was completed; one that stops short was rerolled. Measured durations
-- beat any rate model built out of lifetime counters.
CREATE TABLE IF NOT EXISTS goal_done (
    uid           TEXT PRIMARY KEY,
    type          INTEGER,
    amount        REAL,
    stars         INTEGER,
    rank          INTEGER,
    first_seen    TEXT,
    last_seen     TEXT,
    last_progress REAL DEFAULT 0,
    done          TEXT,
    outcome       TEXT
);
CREATE INDEX IF NOT EXISTS goal_done_type ON goal_done(type, done);

-- 9.2 -- the maze tier is vision-only, so every row here is an OCR reading of
-- the HUD banner rather than anything published. `runs` is the log's run count
-- at the moment of the read, which is what makes tiers-per-run measurable.
CREATE TABLE IF NOT EXISTS tier_reads (
    id         INTEGER PRIMARY KEY,
    ts         TEXT,
    tier       REAL,
    confidence REAL,
    runs       INTEGER,
    source     TEXT
);
CREATE INDEX IF NOT EXISTS tier_reads_ts ON tier_reads(ts);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        config.ensure_dirs()
        c = sqlite3.connect(config.DB_PATH, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        _local.conn = c
    return c


def q(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def ex(sql, args=()):
    c = conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur


def kv_get(key, default=None):
    r = one("SELECT v FROM kv WHERE k=?", (key,))
    return json.loads(r["v"]) if r else default


def kv_set(key, value):
    ex("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
       (key, json.dumps(value)))
