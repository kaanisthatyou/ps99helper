"""Paths, constants and the persisted settings blob."""
import json
import os
from pathlib import Path

PLACE_ID = 8737899170
UNIVERSE_ID = 3317771874

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
ARCHIVE = DATA / "archive"
RECORDINGS = DATA / "recordings"
CACHE = DATA / "cache"
DB_PATH = DATA / "ps99.sqlite3"
SETTINGS_PATH = DATA / "settings.json"

ROBLOX_LOGS = Path(os.environ.get("LOCALAPPDATA", "")) / "Roblox" / "logs"

API_BASE = "https://biggamesapi.io/api"
OAUTH_AUTHORIZE = "https://db.biggames.io/oauth/authorize"
OAUTH_TOKEN = "https://db.biggames.io/oauth/token"
OAUTH_SCOPES = [
    "player-data:pet-simulator-99:inventory:read",
    "player-data:pet-simulator-99:profile:read",
    "player-data:pet-simulator-99:itemIndex:read",
]
USER_AGENT = "ps99helper/0.1 (personal supervisor tool)"

# 2.2: p10 of a 309-run sample is the "no waste" floor a run is measured against.
DEFAULT_FLOOR_S = 53.1

DEFAULTS = {
    "hang_threshold_s": 90,        # 5.1 — no maze load in this long => hang
    "stuck_room2_threshold": 3,    # consecutive room-2 stalls before alerting
    "floor_s": DEFAULT_FLOOR_S,
    "ring_minutes": 10,            # 5.2 — always-on ring buffer window
    "archive_enabled": True,
    "redact_exports": True,        # 7.3 — non-negotiable for anything leaving the box
    "discord_webhook": "",
    "discord_digest_minutes": 15,  # 7.4 — batch, never per-event
    "quota_tier": "standard",      # 3.3 — 48/day standard, 96/day VIP
    "oauth_client_id": "",
    "oauth_client_secret": "",
    # Must match the registered redirect character for character. Blank = the
    # loopback default; set it if the provider only accepted a different form
    # (localhost vs 127.0.0.1, another port, a trailing slash).
    "oauth_redirect": "",
    "watchdog_actions": False,     # actuation stays opt-in (7.6)
    "config_watch_hours": 6,       # 6.1 — collection hash poll cadence
    # The rank plane. Polling at the upstream cooldown is what turns goal types
    # from guesses into confirmations; it is read-only and costs 1 request/30min.
    "rank_watch": True,
    "hatch_key": "e",
}


def _load():
    if SETTINGS_PATH.exists():
        try:
            return {**DEFAULTS, **json.loads(SETTINGS_PATH.read_text("utf-8"))}
        except (OSError, ValueError):
            pass
    return dict(DEFAULTS)


_settings = None


def settings():
    global _settings
    if _settings is None:
        _settings = _load()
    return _settings


def update_settings(patch: dict) -> dict:
    s = settings()
    for k, v in patch.items():
        if k in DEFAULTS:
            s[k] = v
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(s, indent=2), "utf-8")
    return s


def ensure_dirs():
    for p in (DATA, ARCHIVE, RECORDINGS, CACHE):
        p.mkdir(parents=True, exist_ok=True)
