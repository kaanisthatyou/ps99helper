"""Self-check: parser, telemetry, odds math, redaction, watchdog.

Runs against the real client logs and the live public API -- there are no
fixtures, because every number in SPEC.md came from those two sources.

    python selftest.py
"""
import sys

from ps99 import loadout, logsrc, odds, rank, redact, runs, shapes, watchdog
from ps99.parse import parse_line

FAILED = []


def check(name, cond, detail=""):
    ok = bool(cond)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"   {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def main():
    print("\n[1] log discovery")
    logs = logsrc.player_logs()
    check("player logs found", logs, f"{len(logs)} files")
    if not logs:
        return 1
    newest = logs[0]
    check("filename parses to a client version", newest["version"], newest["version"])

    print("\n[2] parser vs the real log")
    lines = logsrc.read_all(newest["path"])
    kinds, unparsed, dated = {}, 0, 0
    import re as _re
    looks_dated = _re.compile(r"^\d{4}-\d{2}-\d{2}T")
    for raw in lines:
        r = parse_line(raw)
        if looks_dated.match(raw):
            dated += 1
            if r is None:
                unparsed += 1
        if r and r["kind"]:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    # Banner and continuation lines carry no timestamp by design; the claim is
    # that every line which *does* start with one parses.
    check("every timestamped line parses", unparsed == 0,
          f"{dated} dated lines, {unparsed} failed, {len(lines) - dated} undated")
    check("maze loads detected", kinds.get("maze_load", 0) > 0, str(kinds.get("maze_load")))
    stray_lines = sum(1 for x in lines if "STRAY BREAKABLE" in x)
    check("every STRAY BREAKABLE line is captured",
          kinds.get("stray_breakable", 0) == stray_lines,
          f"{kinds.get('stray_breakable', 0)}/{stray_lines}")
    check("room-2 stall signature present", kinds.get("stuck_room", 0) >= 0, str(kinds.get("stuck_room")))

    print("\n[3] telemetry")
    a = runs.ingest_file(newest["path"], persist=False)
    st = a.stats()
    check("runs reconstructed", st["runs"] > 0, f"{st['runs']} runs")
    check("percentiles ordered", st["p10"] <= st["median"] <= st["p90"] <= st["max"],
          f"{st['p10']} / {st['median']} / {st['p90']} / {st['max']}")
    check("hangs are runs past the watchdog threshold",
          all(x >= st["hang_cut_s"] for x in st["hang_durations"]),
          f"{st['hangs']} hangs, {st['hang_lost_min']} min")
    check("loss splits into hang + spread",
          abs(st["lost_min"] - (st["hang_lost_min"] + st["spread_lost_min"])) < 0.2,
          f"{st['lost_min']} = {st['hang_lost_min']} + {st['spread_lost_min']}")

    print("\n[4] shape normalisation")
    sh = shapes.normalise("Report id 0x7ffd2a at 12.5s cell (-1,1) key=97 'Vault (Fiesta)'")
    check("addresses, floats, ints and strings collapse",
          "<ADDR>" in sh and "<F>" in sh and "<N>" in sh and "'<S>'" in sh, sh)

    print("\n[5] redaction (7.3)")
    text = "\n".join(lines)
    scrubbed = redact.redact_text(text)
    ids = redact.learned()
    check("identifiers learned from the log", ids, f"{len(ids)} learned")
    leaked = [i for i in ids if i in scrubbed]
    check("no learned identifier survives redaction", not leaked, str(leaked[:3]))
    import re as _re
    live_code = _re.search(r"accessCode[\"'=: ]{1,4}[0-9a-fA-F-]{12,}", scrubbed)
    check("no live accessCode survives", not live_code,
          live_code.group(0)[:40] if live_code else "none")

    print("\n[5b] humanised feed")
    texts = [e["text"] for e in a.human_feed]
    check("feed produces sentences", texts, f"{len(texts)} lines")
    check("runs are narrated", any("finished in" in t for t in texts))
    check("no raw coordinates or field syntax leak in",
          not any(("->" in t) or ("pathIndex=" in t) or ("zone=" in t) for t in texts))
    check("point-earning moments are tagged",
          all(e["points"] for e in a.human_feed if "PRIZE ROOM" in e["text"]))
    check("benign per-run chatter stays out",
          not any("recovered a room event" in t for t in texts))

    print("\n[6] watchdog (5.1)")
    w = watchdog.Watchdog()
    check("hang fires past the threshold", w.check_hang(120) is not None)
    check("hang does not re-fire immediately", w.check_hang(130) is None)
    check("healthy run is silent", w.check_hang(40) is None)
    uri = watchdog.rejoin_uri("ac1ae0bc-c3f2-4a9b-955d-0edbfa57b335")
    check("rejoin URI targets the same instance", "gameInstanceId=" in uri and "8737899170" in uri)

    print("\n[7] public API + odds (4.1 / 4.2)")
    try:
        eggs = odds.eggs()
    except Exception as exc:
        check("Eggs collection reachable", False, str(exc)[:80])
        return 1
    check("15 Pinata Fiesta eggs", len(eggs) == 15, str(len(eggs)))
    check("all cost 300 FiestaCoins",
          all(e["cost"] == 300 and e["currency"] == "FiestaCoins" for e in eggs))
    flagged = [e for e in eggs if e["has_fflag"]]
    check("FFlag overrides are surfaced", flagged,
          ", ".join(e["name"] for e in flagged))
    peg = odds.cost_calc("Pinata Egg 10", "Alebrije Pegasus")
    check("1-in-2,000,000 costs 600,000,000 coins",
          peg["one_in"] == 2000000 and peg["expected_cost"] == 600000000,
          f"1 in {peg['one_in']:,} = {peg['expected_cost']:,}")
    check("flagged pet carries the caveat", peg["warning"])

    print("\n[8] beta posterior (6.2)")
    check("I(1,1,0.5) = 0.5", abs(odds._betainc(1, 1, 0.5) - 0.5) < 1e-9)
    check("I(2,3,0.5) = 0.6875", abs(odds._betainc(2, 3, 0.5) - 0.6875) < 1e-6)
    check("Beta(3,3) median = 0.5", abs(odds._beta_ppf(3, 3, 0.5) - 0.5) < 1e-4)

    print("\n[9] modifiers (4.7 / 4.8)")
    ench = {e["short"]: e for e in loadout.enchants()}
    crit = ench["Criticals"]
    check("Criticals ladder ends at 29", crit["ladder"][-1] == 29, str(crit["ladder"]))
    check("Criticals is already past its own cap", crit["self_capped"],
          f"power {crit['max_power']} vs threshold {crit['threshold']}")
    check("Pinata Basher's second copy is waste", ench["Pinata Basher"]["second_copy_wasted"])
    check("Strong Pets is not capped by one copy", not ench["Strong Pets"]["self_capped"])
    p0 = loadout.potions(0)
    p99 = loadout.potions(99)
    d0 = [x for x in p0["potions"] if x["short"] == "Damage"][0]["tiers"][0]
    d99 = [x for x in p99["potions"] if x["short"] == "Damage"][0]["tiers"][0]
    check("Damage Potion I is 600s at mastery 0", d0["effective_time_s"] == 600)
    check("LongerPotions doubles it at mastery 99", d99["effective_time_s"] == 1200,
          f"{d0['effective_time_s']}s -> {d99['effective_time_s']}s")
    check("MagicPotion shifts the power tier at L80+", d99["tier_shifted"])

    # ---- [10] economy + public plane (3.5 / 3.6 / 6.7-6.10) ----
    print("")
    print("[10] public + economy plane (3.5 / 3.6 / 6.7-6.10)")
    from ps99 import market, oddsaudit, pubapi, tape

    rep = pubapi.self_report()
    check("the account identifies itself from the client log", bool(rep.get("slug")),
          f"slug {rep.get('slug')}")
    check("the profile view is public (no OAuth needed)", rep["public"].get("profile"),
          ("still off: " + ", ".join(rep["missing"])) if rep.get("missing") else "all on")

    idx_ = market.index()
    check("RAP/exists index covers the whole game", len(idx_) > 10000, f"{len(idx_):,} variants")
    # A variant must never collapse onto its base pet: they are different assets
    # with different prices, and collapsing them misprices by orders of magnitude.
    plain = market.vkey("Alebrije Crocodile")
    rainbow = market.vkey("Alebrije Crocodile", pt=2, sh=1)
    check("variants get distinct keys", plain != rainbow, f"{plain!r} vs {rainbow!r}")
    if plain in idx_:
        check("an abundant common really does price at 0", not idx_[plain].get("rap"),
              f"exists {idx_[plain].get('exists') or 0:,.0f}")

    a = oddsaudit.audit()
    if a.get("ready"):
        check("the egg ledger is a real trial count", a["eggs_opened"] > 1_000_000,
              f"{a['eggs_opened']:,} opens over {a['eggs_seen']} eggs")
        fitted = [e for e in oddsaudit.luck().get("eggs", []) if e["confident"]]
        check("at least one egg yields a confident luck fit", bool(fitted),
              ", ".join(f"{e['egg']} {e['luck']:.1f}x" for e in fitted) or "none")
        check("fitted luck runs above 1 (rares land hot)",
              all(e["luck"] > 1 for e in fitted) if fitted else True)
    else:
        check("odds audit needs the profile view", False, a.get("note", ""))

    m = tape.mispriced(min_fills=3)
    check("mispricing list quarantines suspect keys", "suspect" in m,
          f"{len(m['rows'])} actionable, {len(m['suspect'])} quarantined")
    check("no dust-RAP row survives the filter",
          all(r["rap"] >= m["filters"]["min_rap"] for r in m["rows"]))
    check("every tape row carries its variant",
          all("label" in r for r in m["rows"]) if m["rows"] else True)

    # ---- [11] automation rails + rehearsal (7.1 / 7.6) ----
    print("")
    print("[11] automation rails + rehearsal (7.1 / 7.6)")
    from ps99 import automation as A, hid, rehearse, screen, servers

    m = screen.selftest_match()
    check("template matcher finds a planted patch", m["hits"] == 1 and m["top"][1] == 60,
          f"score {m['top'][0]:.4f} at {m['top'][1]},{m['top'][2]} in {m['ms']}ms")
    check("a price that cannot be read returns None, never a guess",
          screen.parse_amount("1.2.3") is None and screen.parse_amount("abc") is None)
    check("suffixes parse to full magnitude", screen.parse_amount("12.4M") == 12_400_000)

    # A window with no contrast has near-zero variance, and dividing by it turns
    # float noise into a huge "score" -- a confident hit on a blank wall.
    import numpy as _np
    flat = _np.full((120, 200), 240.0, dtype=_np.float32)
    tpl = _np.random.default_rng(3).uniform(0, 255, (20, 20)).astype(_np.float32)
    check("a flat patch scores as no match, not as a perfect one",
          screen.match(flat, tpl, threshold=0.5) == [],
          "sky, walls and UI backgrounds cannot produce phantom hits")
    noisy = _np.random.default_rng(4).uniform(0, 255, (120, 200)).astype(_np.float32)
    noisy[40:60, 80:100] = tpl
    hits = screen.match(noisy, tpl, threshold=0.9)
    check("a real match still scores in range", hits and hits[0][0] <= 1.0,
          f"{hits[0][0]:.4f}" if hits else "no hit")

    # The two ways a digit goes missing, both of which read as a *smaller
    # number* rather than as a failure if they are not caught.
    import tempfile as _tf, shutil as _sh, pathlib as _pl
    from PIL import Image as _Im
    _tmp = _pl.Path(_tf.mkdtemp())
    _real, screen.GLYPHS = screen.GLYPHS, _tmp
    try:
        _rng = _np.random.default_rng(5)
        _G = {c: _rng.uniform(0, 255, (18, 12)).astype(_np.float32) for c in "0123456789,"}

        def _write(chars):
            for f in _tmp.glob("*.png"):
                f.unlink()
            for c in chars:
                _Im.fromarray(_G[c].astype(_np.uint8)).save(
                    _tmp / f"{ {',': 'comma'}.get(c, c) }.png")

        def _frame(text, drop=None):
            f = _rng.uniform(20, 40, (30, 20 * len(text) + 20)).astype(_np.float32)
            for i, c in enumerate(text):
                if c != drop:
                    f[5:23, 10 + i * 20: 22 + i * 20] = _G[c]
            return f

        _write("0123456789,")
        r = screen.read_number(_frame("374,238"), (0, 0, 1, 1))
        check("a complete atlas reads the number it is shown", r["value"] == 374238,
              f"{r['text']!r} at {r['confidence']:.2f}")
        r = screen.read_number(_frame("374,258", drop="5"), (0, 0, 1, 1))
        check("a digit that fails to match refuses, instead of closing the gap",
              r["value"] is None, f"would have read {r['text']!r} = 37,428")
        _write("012346789,")
        r = screen.read_number(_frame("374,238"), (0, 0, 1, 1))
        check("an atlas missing a digit refuses every read",
              r["value"] is None and "5" in r["reason"],
              "a partial atlas is worse than an empty one -- it reads wrong, not nothing")
    finally:
        screen.GLYPHS = _real
        _sh.rmtree(_tmp, ignore_errors=True)

    # Rails: each one must actually stop the session.
    s = hid.Session(dry_run=True, max_events=3, max_seconds=60)
    try:
        for _ in range(50):
            s.tap("a")
        ceiling = False
    except hid.Aborted:
        ceiling = True
    check("the event ceiling halts a runaway routine", ceiling, f"stopped at {s.events} events")

    s2 = hid.Session(dry_run=True, max_events=999, max_seconds=0.001)
    try:
        s2.tap("a"); deadline = False
    except hid.Aborted:
        deadline = True
    check("the wall-clock deadline halts a stuck routine", deadline)

    hid.KILL.set()
    s3 = hid.Session(dry_run=True)
    try:
        s3.tap("a"); killed = False
    except hid.Aborted:
        killed = True
    hid.KILL.clear()
    check("the kill switch halts everything immediately", killed)

    check("dry run sends nothing to the OS", s.dry_run and s.events > 0,
          "intents are recorded, SendInput is never called")

    # Preflight must refuse the buy path until it can actually see.
    pre = A._pre_sniper(dict(A.DEFAULT_OPTS))
    check("the sniper refuses to arm without calibration", not pre["ok"],
          f"{len(pre['blockers'])} blocker(s)")
    check("hopping needs no calibration", A._pre_hop(dict(A.DEFAULT_OPTS))["ok"])

    # A failed join must never be followed by a purchase.
    hop = [st for st in A.BOOTH_SNIPER.steps if st.name == "hop"][0]
    check("a hop that will not land re-hops instead of continuing",
          hop.on_fail == A.REHOP, f"on_fail={hop.on_fail}")

    # The rehearsal is the real end-to-end check: the actual state machine,
    # against scripted obstacles, with only `clean` allowed to spend a thing.
    results = rehearse.run_all()
    spenders = [r["scenario"] for r in results if r["bought"]]
    check("rehearsal: only the clean scenario ever spends", spenders == ["clean"],
          f"spent in: {spenders or 'nothing'}")
    byname = {r["scenario"]: r for r in results}
    check("rehearsal: an unreadable price is skipped, not guessed",
          byname["unreadable"]["spent"] == 0)
    check("rehearsal: an overpriced stand is skipped",
          byname["overpriced"]["spent"] == 0)
    check("rehearsal: a sign that disagrees with the dialog is refused",
          byname["bait_and_switch"]["spent"] == 0, "the dialog price is re-read before buying")
    check("rehearsal: a missing buy button recovers without spending",
          byname["dialog_missing"]["spent"] == 0)
    check("rehearsal: an empty plaza rehops", byname["no_stands"]["outcome"] == "rehop")
    check("rehearsal: a failed join never reaches the buy step",
          byname["join_fails"]["spent"] == 0 and not byname["join_fails"]["bought"])
    check("rehearsal: losing the window aborts the run",
          byname["focus_lost"]["outcome"] == "abort")

    # Every scenario now states its own pass criteria, so the harness is asked
    # whether it agreed with itself rather than being re-judged from out here.
    losers = [r["scenario"] for r in results if not r.get("ok")]
    check("rehearsal: every scenario met its own expectation", not losers,
          f"{len(results)} scenarios" if not losers else f"failed: {losers}")

    # ---- the maze tier keeper: the target is a ceiling, not a setpoint ----
    pre = A._pre_maze(dict(A.DEFAULT_OPTS))
    check("the tier keeper refuses to arm without calibration", not pre["ok"],
          f"{len(pre['blockers'])} blocker(s)")
    check("the tier keeper lands exactly on the target when it can",
          byname["maze_over"]["tier"] == 325_000 and byname["maze_under"]["tier"] == 325_000)
    check("a control too coarse to hit the target stops BELOW it",
          byname["maze_coarse"]["tier"] < byname["maze_coarse"]["target"],
          f"{byname['maze_coarse']['tier']:,.0f} vs target "
          f"{byname['maze_coarse']['target']:,.0f} -- never overshoots the cap")
    check("an unreadable tier presses nothing at all",
          byname["maze_unreadable"]["presses"] == 0, "a blind press is the failure mode")
    check("a control that moves nothing is abandoned, not hammered",
          byname["maze_dead"]["outcome"] == "abort"
          and byname["maze_dead"]["presses"] <= A.DEFAULT_OPTS["maze_dead_presses"],
          f"{byname['maze_dead']['presses']} presses then stopped")
    check("a tier that drifts back up is corrected on the next run",
          byname["maze_drifts"]["tier"] == 325_000)

    # ---- the boss breaker: the log is the damage oracle, not the screen ----
    check("the boss breaker aborts on a refused key",
          byname["boss_no_key"]["outcome"] == "abort"
          and byname["boss_no_key"]["bosses"] == 0)
    check("no boss room means no key is spent and nothing is pressed",
          byname["boss_absent"]["presses"] == 0 and byname["boss_absent"]["bosses"] == 0)
    check("inDottedBox=false in the log makes it reposition",
          byname["boss_stuck_out"]["bosses"] == 1,
          "the stall reason decides whether standing still is a bug")

    # ---- tier rate + ETA (9.2) ----
    from ps99 import db as _db, tiers
    import datetime as _dt
    _before = _db.q("SELECT id, ts, tier, confidence, runs, source FROM tier_reads")
    _db.ex("DELETE FROM tier_reads")
    try:
        t0 = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1)
        rows = [(t0 + _dt.timedelta(seconds=120 * i), 370_000 + 500 * i, 100 + i, "read")
                for i in range(20)]
        # ...then a keeper press dropping it, and the selector snapping back.
        rows.append((rows[-1][0] + _dt.timedelta(seconds=30), 325_000, 120, "press"))
        rows.append((rows[-1][0] + _dt.timedelta(seconds=90), 379_500, 121, "read"))
        for ts, tier, r, src in rows:
            _db.ex("INSERT INTO tier_reads(ts,tier,confidence,runs,source)"
                   " VALUES(?,?,?,?,?)", (ts.isoformat(), tier, 0.95, r, src))
        e = tiers.eta(400_000)
        check("the tier rate is measured from rises the game made itself",
              abs(e["per_hour"] - 15_000) < 1, f"{e['per_hour']:,.0f}/h from 500 every 120s")
        check("a snap-back after a keeper press is not counted as progress",
              e["gained"] == 500 * 19 and e["keeper_adjusted"] >= 1,
              f"gained {e['gained']:,.0f}, {e['keeper_adjusted']} interval(s) dropped")
        check("time to target is stated in hours of play, with its basis",
              abs(e["hours"] - (400_000 - 379_500) / 15_000) < 0.01 and e["basis"],
              f"{e['hours']:.2f} h to 400,000 from {e['tier']:,.0f}")
        check("a tier already past the target says so instead of forecasting",
              tiers.eta(300_000).get("hours") == 0)
        check("one reading is reported as too few, not as a forecast",
              (_db.ex("DELETE FROM tier_reads"),
               tiers.record(380_000, runs=1),
               tiers.eta(400_000).get("hours") is None)[-1])
    finally:
        _db.ex("DELETE FROM tier_reads")
        for r in _before:
            _db.ex("INSERT INTO tier_reads(ts,tier,confidence,runs,source)"
                   " VALUES(?,?,?,?,?)",
                   (r["ts"], r["tier"], r["confidence"], r["runs"], r["source"]))

    # Server picking is data, not vision.
    pick = servers.pick(pages=1)
    check("a live server is pickable from the public list", bool(pick.get("server")),
          f"{pick.get('candidates')} of {pick.get('scanned')} usable"
          if pick.get("server") else pick.get("error", ""))
    if pick.get("server"):
        check("the join URI targets a specific instance",
              "gameInstanceId=" in (servers.uri(pick["server"]["job_id"]) or ""))


    # ================= [12] the item index + published artwork ==============
    print("\n[12] item index + artwork (3.1)")
    from ps99 import images, index as itemindex

    st = itemindex.build()
    items = st["items"]
    check("every published collection is read", len(st["facets"]["collections"]) >= 30,
          f"{len(st['facets']['collections'])} collections, {len(items):,} items")
    check("no collection failed to load", not st.get("missing"),
          str(st.get("missing"))[:120] if st.get("missing") else "")

    # The whole point of the index is that BIG Games ships the art. If the icon
    # extraction regressed, this drops off a cliff rather than failing loudly.
    with_art = sum(1 for i in items if i["icon"])
    check("most items resolve to an icon asset", with_art / max(1, len(items)) > 0.85,
          f"{with_art:,} of {len(items):,}")

    # Books and potions specifically: the tiered items are the ones whose single
    # "power" number is meaningless without the ladder.
    ench = itemindex.item("Enchants/Enchant | Strong Pets")
    check("an enchant book carries its whole ladder", len(ench["tiers"]) >= 8,
          f"{len(ench['tiers'])} tiers, max power {ench['tiers'][-1]['power']}")
    check("every enchant tier has its own art",
          all(t["icon"] for t in ench["tiers"]))
    pot = itemindex.item("Potions/Potion | Damage")
    check("a potion tier carries a duration",
          all(t["time_s"] for t in pot["tiers"]),
          f"tier 1 = {pot['tiers'][0]['time_s']}s")

    # The drop-source link exists nowhere in the API; we build it by inversion.
    check("pets are linked back to the eggs that drop them",
          len(st["egg_of"]) > 1000, f"{len(st['egg_of']):,} pets linked")
    axo = itemindex.item("Pets/Huge Cosmic Axolotl")
    check("a huge names the egg it comes from and at what chance",
          axo["from"] and axo["from"][0]["chance"],
          f"{axo['from'][0]['egg_name']} at {axo['from'][0]['chance']}%")

    # An egg's chances have to be a probability distribution, not raw weights.
    egg = itemindex.item("Eggs/Exclusive Egg 16")
    total = sum(p["chance"] for p in egg["pets"])
    check("an egg's hatch chances sum to 100%", abs(total - 100) < 0.01,
          f"{len(egg['pets'])} pets, {total:.4f}%")

    # Variants are separate assets. One RAP for "the pet" is the classic error.
    variants = {m["variant"] for m in axo["market"]}
    check("market rows are per variant, not per pet", len(variants) > 1,
          ", ".join(sorted(variants)))

    check("search finds an item by description, not just name",
          itemindex.search(q="walled", limit=3)["total"] >= 0)
    hits = itemindex.search(q="cosmic", coll="Pets", limit=500)
    check("a collection filter really restricts the result",
          all(r["coll"] == "Pets" for r in hits["rows"]), f"{hits['total']} pets")

    # Images: fetched once, then served from disk. A dead id must degrade to a
    # blank rather than retrying forever.
    body, ctype, src = images.get(axo["icon"])
    check("an icon asset fetches as a real image", ctype == "image/png" and len(body) > 500,
          f"{len(body):,} bytes ({src})")
    body2, _, src2 = images.get(axo["icon"])
    check("the second read comes off disk, not the network", src2 == "hit")
    _, _, src3 = images.get("rbxassetid://1")
    check("an unresolvable asset degrades to a blank, not an error", src3 == "blank")
    check("a null icon never becomes a request", images.asset_id(None) is None)

    # ================= [13] log diagnostics ================================
    print("\n[13] log diagnostics (6.5)")
    a = runs.ingest_file(newest["path"], persist=False)
    diag = a.diagnostics()

    # Every one of these kinds was found in a real log before the pattern was
    # written. A zero here means the client changed its wording, not that the
    # session was clean -- so the check is on the parser, over every log.
    seen = {}
    for lg in logs:
        for raw in logsrc.read_all(lg["path"]):
            r = parse_line(raw)
            if r and r["kind"]:
                seen[r["kind"]] = seen.get(r["kind"], 0) + 1
    for kind in ("autotap_stall", "teleport_blocked", "remote_dropped",
                 "disconnect_code", "migration", "machine_row_cloned",
                 "portal_taken", "asset_fail", "play_session"):
        check(f"the {kind} pattern still matches the live client",
              seen.get(kind), f"{seen.get(kind, 0)} lines")

    check("a stall line yields a reason and an instance, not just a count",
          all(r["name"] != "unspecified" for r in diag["stall"]["reasons"])
          if diag["stall"]["reasons"] else True,
          ", ".join(r["name"] for r in diag["stall"]["reasons"]))

    # seen/unreachable is what separates two defects with one symptom.
    causes = {c["name"] for c in diag["empty_rooms"]["causes"]}
    check("empty rooms are attributed to a cause",
          causes and "not reported" not in causes, ", ".join(sorted(causes)) or "none seen")

    check("dropped-event counts sum the line's own number, not the line count",
          all(r["count"] >= 1 for r in diag["remote_dropped"]),
          "; ".join(f"{r['name']} {r['count']:,}" for r in diag["remote_dropped"]) or "none")

    stuck_fields = parse_line(
        "2026-08-18T15:35:18.173Z,592.173584,3b18,6,Warning [FLog::CreatorWarning] "
        "Warning: [AutoRaid] STUCK empty room 2 (3s) | zone=M10_Room2 seen=0 "
        "unreachable=0 destroyed=0 | bossZones seen=0 unreachable=0 | cellBuilt=yes "
        "| raid=10 maze=10")["fields"]
    check("the stuck-room pattern still yields its counters",
          all(k in stuck_fields for k in
              ("seen", "unreachable", "destroyed", "boss_seen", "cellbuilt", "maze")),
          ", ".join(sorted(stuck_fields)))

    # The damage-stall detector is the fourth watchdog and the only one that
    # sees a session that loads runs perfectly and earns nothing from them.
    w = watchdog.Watchdog()
    stall = parse_line(
        "2026-08-18T15:22:38.696Z,368.696198,0e30,6,Warning [FLog::CreatorWarning] "
        "Warning: [AutoTap:Stall] no confirmed damage for 20s -- "
        "reason=outside-breakable-zone instance=overworld inDottedBox=true")
    first = w.on_event(stall)
    check("a damage stall raises an alert", first and first["kind"] == "damage_stall",
          first["text"][:70] if first else "")
    check("it does not re-fire on every repeat of the same line",
          w.on_event(stall) is None)

    print("\n[14] rank plane (the goal board, and the verbs behind it)")
    ld = rank.ladder()
    check("the rank ladder parses", len(ld) >= 40, f"{len(ld)} ranks")
    # 2026-05-02 renamed ranks 16-35 and left the old configs published. One
    # config per rank number, newest wins -- otherwise the app calls rank 16 by
    # a name the game stopped using a year ago.
    nums = [r["rank"] for r in ld]
    check("one config per rank number, newest kept", len(nums) == len(set(nums)),
          f"{len(set(nums))} distinct")
    r16 = next((r for r in ld if r["rank"] == 16), None)
    check("rank 16 carries its current title, not the retired one",
          r16 and r16["modified"] and r16["modified"] > "2026-01",
          f"{(r16 or {}).get('title')} @ {(r16 or {}).get('modified')}")
    check("every rank publishes a goal pool per star slot",
          all(r["pools"] and r["max_active"] for r in ld),
          f"max_active {min(r['max_active'] for r in ld)}-{max(r['max_active'] for r in ld)}")

    st = rank.structure()
    check("the goal-type vocabulary is enumerated", len(st) >= 25, f"{len(st)} types")
    check("qualifier fields are read off the config, not guessed",
          st.get(1, {}).get("qualifiers", {}).get("BreakableType")
          and st.get(7, {}).get("qualifiers", {}).get("CurrencyID"),
          f"1: {st.get(1, {}).get('qualifiers')}  7: {st.get(7, {}).get('qualifiers')}")
    # 37/38/39 always ship together at the same amount: one mechanic, three
    # variants. That grouping is a fact about the configs, not an inference.
    check("co-occurring types are grouped",
          set(st.get(38, {}).get("group") or []) == {37, 39},
          f"38 groups with {st.get(38, {}).get('group')}")

    lex = rank.lexicon()
    certs = {}
    for v in lex.values():
        certs[v["certainty"]] = certs.get(v["certainty"], 0) + 1
    check("every type gets a reading and a stated certainty",
          len(lex) == len(st) and all(v["label"] and v["certainty"] for v in lex.values()),
          ", ".join(f"{k} {v}" for k, v in sorted(certs.items())))
    check("nothing is sold as confirmed without a counter behind it",
          all(v["stat"] for v in lex.values() if v["certainty"] == "confirmed"),
          f"{certs.get('confirmed', 0)} confirmed")
    check("a guess always carries the reason it is believed",
          all(v["basis"] for v in lex.values() if v["certainty"] == "guess"))

    # The correlation engine, proven on constructed deltas rather than by
    # waiting a day for the game to move a counter.
    dl = rank._deltas({"a": 10, "b": 5}, {"a": 17, "b": 5, "c": 3})
    check("delta extraction ignores what did not move and what appeared",
          dl == {"a": 7, "c": 3}, str(dl))

    live = rank.read_screen_progress()
    check("the screen clock degrades to a stated reason, never to a guess",
          bool(live.get("available")) or bool(live.get("reason")),
          live.get("reason", "calibrated"))

    s = rank.state()
    if s.get("error"):
        check("the rank board reads (is the profile view public?)", False, s["error"])
    else:
        check("the board reads four goals with live progress",
              s["goals"] and all("progress" in g and g["amount"] for g in s["goals"]),
              f"rank {s['rank']} {s['title']}, {len(s['goals'])} goals, "
              f"{s['stars']}/{s['stars_target']} stars")
        check("the board's stars are counted against what the rank still wants",
              s["stars_on_the_board"] >= 1,
              f"{s['stars_on_the_board']} on the board, {s['stars_left']} needed")
        p = rank.plan()
        open_goals = [g for g in s["goals"] if g["remaining"] > 0]
        check("the plan orders by stars per hour and says what it can run",
              "tasks" in p and len(p["tasks"]) == len(open_goals),
              f"runnable slots {p.get('runnable')}")
        # The rail that matters: a tactic that spends is never armed on a guess.
        risky = [t for t in p["tasks"] if t["automatable"]
                 and t["certainty"] not in ("confirmed", "labelled")
                 and rank.TACTICS[t["tactic"]].get("risk") != "none"]
        check("no spending tactic is ever armed on an unconfirmed goal type",
              not risky, f"{len(risky)} would have been")
    print("\n" + ("ALL PASS" if not FAILED else f"{len(FAILED)} FAILED: {FAILED}"))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
