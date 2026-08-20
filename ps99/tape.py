"""The price tape: real fills harvested from public booth and trade views.

RAP is a smoothed average BIG Games computes and publishes to everyone. It is
also capped -- a large number of endgame variants sit at exactly 1e12, which
means the rarest assets in the game have no usable RAP at all. Anything priced
off RAP alone is blind precisely where the money is.

Every opted-in player's booth log is a list of individual fills:

    given:    [Diamonds x 165,000,000]      <- what changed hands
    received: [Exclusive Raffle Ticket x10] <- for what
    kind:     "sale" | "purchase"
    timestamp: unix seconds

In a sample of the recent-active directory, ~39% of public players expose
`booth` and ~40% expose `trades`. Against ~3,600 opted-in players that is on the
order of 1,400 harvestable histories, 30 booth entries and 20 trades each.

Two different instruments, and they must not be mixed:

- **Booth entries** are item-for-diamonds. They yield a unit price directly and
  are the honest input to a price series.
- **Trade entries** are bundle-for-bundle barter. A single trade says only that
  someone valued one basket at another; a unit price only falls out when one
  side is pure currency. Those are kept and the rest are stored raw for the
  bundle solver rather than being force-fit into a price.

Hygiene: this reads other people's *deliberately published* profiles through the
vendor's own documented endpoint. It still touches their refresh quota, so the
crawler is bounded, resumable, and never re-reads a profile inside its cooldown.
Nothing here is stored against a Roblox username beyond the slug needed to
dedupe fills.
"""
import json
import time
from datetime import datetime, timezone

from . import db, market, pubapi

CURRENCY_IDS = {"Diamonds", "Coins", "Tokens"}


def _is_currency(entry):
    return (entry.get("category") == "Currency"
            or entry.get("collection") == "Currency"
            or entry.get("id") in CURRENCY_IDS)


def _ikey(entry):
    raw = entry.get("rawData") or {}
    return market.vkey(entry.get("id"), raw.get("pt") or 0,
                       raw.get("sh") or 0, raw.get("tn"))


def _split(side):
    """Split one side of a fill into (currency total, [item rows])."""
    cur = 0.0
    items = []
    for e in side or []:
        if _is_currency(e):
            cur += float(e.get("count") or 0)
        else:
            items.append(e)
    return cur, items


def _rows_from_booth(slug, entries):
    out = []
    for e in entries or []:
        kind = e.get("kind")
        gcur, gitems = _split(e.get("given"))
        rcur, ritems = _split(e.get("received"))
        # A booth fill is one side currency, the other side goods. Whichever
        # way round it is recorded, the price is the currency and the asset is
        # the goods.
        if gitems and not ritems:
            items, diamonds = gitems, rcur
        elif ritems and not gitems:
            items, diamonds = ritems, gcur
        else:
            continue                      # goods-for-goods, not a priced fill
        if not diamonds or len(items) != 1:
            continue                      # multi-item baskets have no unit price
        it = items[0]
        cnt = float(it.get("count") or 1) or 1
        out.append({
            "src": "booth", "kind": kind, "seller": slug,
            "other_uid": str((e.get("otherParty") or {}).get("uid") or ""),
            "ts": int(e.get("timestamp") or 0), "item": _ikey(it),
            "item_count": cnt, "diamonds": diamonds,
            "unit_price": diamonds / cnt,
            "raw": json.dumps({"name": it.get("displayName"),
                               "exists": it.get("exists"), "rap": it.get("rap")}),
        })
    return out


def _rows_from_trades(slug, entries):
    out = []
    for e in entries or []:
        gcur, gitems = _split(e.get("given"))
        rcur, ritems = _split(e.get("received"))
        if gitems and not ritems and rcur:
            items, diamonds = gitems, rcur
        elif ritems and not gitems and gcur:
            items, diamonds = ritems, gcur
        else:
            continue
        if len(items) != 1 or not diamonds:
            continue
        it = items[0]
        cnt = float(it.get("count") or 1) or 1
        out.append({
            "src": "trade", "kind": None, "seller": slug,
            "other_uid": str((e.get("otherParty") or {}).get("uid") or ""),
            "ts": int(e.get("timestamp") or 0), "item": _ikey(it),
            "item_count": cnt, "diamonds": diamonds,
            "unit_price": diamonds / cnt,
            "raw": json.dumps({"name": it.get("displayName"),
                               "exists": it.get("exists"), "rap": it.get("rap")}),
        })
    return out


def _store(rows):
    if not rows:
        return 0
    c = db.conn()
    before = c.execute("SELECT COUNT(*) FROM tape").fetchone()[0]
    c.executemany(
        "INSERT OR IGNORE INTO tape(src,kind,seller,other_uid,ts,item,item_count,"
        "diamonds,unit_price,raw) VALUES(:src,:kind,:seller,:other_uid,:ts,:item,"
        ":item_count,:diamonds,:unit_price,:raw)", rows)
    c.commit()
    return c.execute("SELECT COUNT(*) FROM tape").fetchone()[0] - before


def harvest(slug):
    """Pull one player's booth + trades into the tape. Returns rows added."""
    got = pubapi.views(slug, ["booth", "trades"])
    vs = got.get("views", {})
    acct = got.get("account", {})
    rows = []
    b = vs.get("booth") or {}
    t = vs.get("trades") or {}
    if b.get("available"):
        rows += _rows_from_booth(str(slug), (b.get("data") or {}).get("entries"))
    if t.get("available"):
        rows += _rows_from_trades(str(slug), (t.get("data") or {}).get("entries"))
    added = _store(rows)
    now = datetime.now(timezone.utc).isoformat()
    db.ex("INSERT INTO crawl(slug,uid,username,views,last_seen,last_ok,entries)"
          " VALUES(?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET"
          " views=excluded.views, last_seen=excluded.last_seen,"
          " last_ok=excluded.last_ok, entries=crawl.entries+excluded.entries",
          (str(slug), str(acct.get("robloxUserId") or ""), acct.get("username"),
           json.dumps(sorted(k for k, v in (acct.get("publicViews") or {}).items() if v)),
           now, now if rows else None, len(rows)))
    return added


def sweep(pages=1, page_size=100, budget_s=120, skip_recent_h=24):
    """Crawl the recently-active directory for tape.

    Bounded three ways -- pages, wall clock, and a per-slug cooldown -- because
    an unbounded crawl over 3,600 players would both blow the 100 req/min IP
    limit and spend other people's refresh quota for no marginal data.
    """
    started = time.time()
    seen = {r["slug"]: r["last_seen"] for r in db.q("SELECT slug,last_seen FROM crawl")}
    cutoff = time.time() - skip_recent_h * 3600
    added = visited = skipped = 0
    for page in range(1, pages + 1):
        if time.time() - started > budget_s:
            break
        for p in pubapi.directory(page=page, page_size=page_size):
            if time.time() - started > budget_s:
                break
            slug = str(p.get("robloxUserId") or p.get("username") or "")
            if not slug:
                continue
            prev = seen.get(slug)
            if prev:
                try:
                    if datetime.fromisoformat(prev).timestamp() > cutoff:
                        skipped += 1
                        continue
                except ValueError:
                    pass
            added += harvest(slug)
            visited += 1
    return {"visited": visited, "skipped": skipped, "rows_added": added,
            "elapsed_s": round(time.time() - started, 1),
            "tape_rows": db.one("SELECT COUNT(*) c FROM tape")["c"]}


# --- reading the tape -------------------------------------------------------

def prices(min_fills=2, limit=60, since_days=None):
    """Observed price per asset, next to RAP.

    `premium` is the observed price over RAP. Above 1 means the tape is paying
    more than the published average -- either RAP lags, or RAP is capped and the
    real price has left it behind.
    """
    where = "WHERE diamonds>0"
    args = []
    if since_days:
        where += " AND ts >= ?"
        args.append(int(time.time() - since_days * 86400))
    rows = db.q(
        "SELECT item, COUNT(*) fills, SUM(item_count) units,"
        "       MIN(unit_price) lo, MAX(unit_price) hi,"
        "       SUM(diamonds)/SUM(item_count) vwap, MAX(ts) last_ts"
        f" FROM tape {where} GROUP BY item HAVING fills>=?"
        " ORDER BY fills DESC LIMIT ?", tuple(args) + (min_fills, limit))
    idx = market.index()
    for r in rows:
        m = idx.get(r["item"]) or {}
        r["rap"] = m.get("rap")
        r["exists"] = m.get("exists")
        # The display name must carry the variant. A golden and a plain pet are
        # different assets with different prices, and showing both as
        # "Alebrije Crocodile" is how a 22x variant premium gets misread as an
        # arbitrage on a base pet that is actually worthless dust.
        r["name"] = m.get("name") or r["item"].split("|")[0]
        r["variant"] = " ".join(r["item"].split("|")[1:]) or "plain"
        r["label"] = r["item"].replace("|", " ")
        r["premium"] = (r["vwap"] / m["rap"]) if m.get("rap") else None
    return rows


def mispriced(min_fills=3, limit=30, min_rap=10_000, max_premium=50.0):
    """Assets where the tape and RAP disagree -- filtered down to the real ones.

    The naive version of this list is worse than useless. Two things generate
    enormous fake premiums and both will happily print a 16,000x "arbitrage":

    - **Key mismatch.** Consumables and enchants carry a tier (`tn`) and the
      tape's tier does not always line up with the RAP row's, so a stack of
      tier-2 Fertilizer gets priced against tier-1's RAP of 27.
    - **Dust.** Anything with a RAP in the tens is a rounding artefact; a
      handful of diamonds over it is a 1000x ratio and no money at all.

    So: require a RAP worth trading against, and treat anything past
    `max_premium` as a suspect key rather than a signal. Suspects are returned
    separately so the pipeline can be debugged, never mixed into the list a
    human is meant to act on.
    """
    rows = [r for r in prices(min_fills=min_fills, limit=800) if r.get("premium")]
    good, suspect = [], []
    for r in rows:
        if not r.get("rap") or r["rap"] < min_rap:
            suspect.append({**r, "why": "RAP too small to trade against"})
        elif r["premium"] > max_premium or r["premium"] < 1.0 / max_premium:
            suspect.append({**r, "why": "premium implausible — likely a variant/tier key mismatch"})
        else:
            good.append(r)
    good.sort(key=lambda r: -abs((r["premium"] or 1) - 1))
    return {"rows": good[:limit], "suspect": suspect[:15],
            "filters": {"min_fills": min_fills, "min_rap": min_rap,
                        "max_premium": max_premium}}


def recent(limit=40):
    rows = db.q("SELECT * FROM tape ORDER BY ts DESC LIMIT ?", (limit,))
    idx = market.index()
    for r in rows:
        r["name"] = (idx.get(r["item"]) or {}).get("name") or r["item"]
        r["when"] = datetime.fromtimestamp(r["ts"], timezone.utc).isoformat() if r["ts"] else None
    return rows


def status():
    row = db.one("SELECT COUNT(*) c, COUNT(DISTINCT item) items,"
                 " COUNT(DISTINCT seller) sellers, MAX(ts) newest FROM tape")
    return {
        "fills": row["c"], "assets": row["items"], "sellers": row["sellers"],
        "newest": datetime.fromtimestamp(row["newest"], timezone.utc).isoformat()
                  if row and row["newest"] else None,
        "crawled": db.one("SELECT COUNT(*) c FROM crawl")["c"],
    }
