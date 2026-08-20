"""Local dashboard server.

Deliberately stdlib-only (http.server + SSE + sqlite3 + urllib) so the whole
thing runs with a bare Python install and no pip step. The spec's FastAPI /
WebSocket stack buys nothing at this scale -- one viewer, one machine, a 1 Hz
push -- and the vision-plane dependencies come later with their own install.
"""
import json
import mimetypes
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import (archiver, bg_api, config, db, desktop, images, loadout, market,
               notify, oauth, odds, oddsaudit, pubapi, quota, recorder, runs,
               shapes, supervisor, tape, watchdog)
from . import index as itemindex
from . import automation, econwatch, hid, rank, rehearse, screen, servers, tiers

WEB = Path(__file__).resolve().parent / "web"
SUP = supervisor.SUP


def _num(v, default=None, cast=float):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = "ps99helper"
    protocol_version = "HTTP/1.1"

    # -- plumbing ----------------------------------------------------------

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _image(self, body, ctype):
        """Asset ids are immutable, so the browser may keep these forever.

        Without this the grid re-fetches every tile on every repaint, and a
        3,000-item index turns into a scroll-speed request storm.
        """
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str).encode("utf-8"))

    def _body(self):
        # No chunked support: reading a chunked body as if it were length-framed
        # desyncs the keep-alive stream and the *next* request dies with a reset.
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True
            return {}
        n = _num(self.headers.get("Content-Length"), 0, int)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def log_message(self, *a):
        pass

    # -- static ------------------------------------------------------------

    def _static(self, path):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if not str(target).startswith(str(WEB.resolve())) or not target.exists():
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype)

    # -- SSE ---------------------------------------------------------------

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                payload = json.dumps(SUP.snapshot(), default=str)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # -- routes ------------------------------------------------------------

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        try:
            if p == "/api/stream":
                return self._stream()
            if p.startswith("/img/"):
                body, ctype, _src = images.get(p[5:])
                return self._image(body, ctype)
            if p == "/api/vision/frame.png":
                # Never cached: the whole point is that it is what is on screen
                # *now*. `_image` marks bodies immutable, so it is wrong here.
                body, _rect = screen.frame_png()
                if body is None:
                    return self._send(404, b"no Roblox window", "text/plain")
                return self._send(200, body, "image/png")
            if not p.startswith("/api/"):
                return self._static(p)
            return self._json(self._get(p, qs))
        except Exception as exc:
            return self._json({"error": f"{type(exc).__name__}: {exc}",
                               "trace": traceback.format_exc(limit=3)}, 500)

    def _get(self, p, qs):
        if p == "/api/state":
            return SUP.snapshot()
        if p == "/api/runs":
            return {"runs": SUP.run_table(_num(qs.get("limit"), 400, int))}
        if p == "/api/logs":
            return {"logs": supervisor.available_logs(), "dir": str(config.ROBLOX_LOGS)}
        if p == "/api/shapes":
            st = shapes.stats()
            st["rows"] = db.q(
                "SELECT shape,label,count,baseline,first_seen,last_seen,sample FROM shapes"
                " WHERE (? = '' OR shape LIKE ?) ORDER BY count DESC LIMIT ?",
                (qs.get("q", ""), f"%{qs.get('q','')}%", _num(qs.get("limit"), 200, int)))
            return st
        if p == "/api/shapes/parser":
            return shapes.propose_parser(qs.get("shape", ""))
        if p == "/api/marks":
            return {"marks": recorder.marks()}
        if p == "/api/odds":
            eggs = odds.eggs(qs.get("category", odds.FIESTA_CATEGORY),
                             _num(qs.get("luck"), 1.0))
            # The odds module builds the maths; the index owns the art. Stamping
            # it on here keeps both of them single-purpose.
            itemindex.add_icons(eggs, "Eggs", "name")
            for e in eggs:
                itemindex.add_icons(e.get("pets"), "Pets", "pet")
            return {"eggs": eggs, "categories": odds.categories()[:20]}
        if p == "/api/odds/cost":
            return odds.cost_calc(qs.get("egg", ""), qs.get("pet", ""),
                                  _num(qs.get("luck"), 1.0),
                                  _num(qs.get("confidence"), 0.90),
                                  _num(qs.get("budget"), None))
        if p == "/api/infer":
            return {"rows": odds.infer(qs.get("egg") or None),
                    "totals": odds.pull_totals()}
        if p == "/api/loadout":
            pots = loadout.potions(_num(qs.get("mastery"), 0, int))
            itemindex.add_icons(pots.get("potions"), "Potions", "name")
            return {
                "enchants": itemindex.add_icons(loadout.enchants(), "Enchants"),
                "advice": loadout.enchant_advice(),
                "charms": itemindex.add_icons(loadout.charms(), "Charms"),
                "boosts": itemindex.add_icons(loadout.boosts(), "Boosts"),
                "buffs": itemindex.buff_icons(
                    itemindex.add_icons(loadout.buffs(), "Buffs")),
                "potions": pots,
            }
        if p == "/api/mastery":
            return {"trees": loadout.mastery_trees()}
        if p == "/api/watcher":
            return {"status": bg_api.watcher_status(),
                    "changes": bg_api.recent_changes(),
                    "cache": bg_api.cache_state()}
        if p == "/api/quota":
            return {"state": quota.state(), "history": quota.history()}
        if p == "/api/oauth":
            return oauth.status()
        if p == "/api/oauth/progress":
            return oauth.progress()
        if p == "/api/settings":
            return {"settings": config.settings(), "defaults": config.DEFAULTS}
        if p == "/api/archive":
            return archiver.archive_status()
        if p == "/api/notify":
            return notify.status()
        # --- economy + public-player plane (no auth, no quota) ---
        if p == "/api/public":
            return pubapi.self_report()
        if p == "/api/public/status":
            return pubapi.status()
        if p == "/api/profile":
            slug = qs.get("slug") or pubapi.self_slug()
            v = pubapi.views(slug, ["profile"]).get("views", {}).get("profile") or {}
            return {"slug": slug, "available": v.get("available"),
                    "fetched_at": v.get("fetchedAt"), "data": v.get("data")}
        if p == "/api/wallet":
            slug = pubapi.self_slug()
            v = (pubapi.views(slug, ["profile"]).get("views", {}).get("profile")
                 or {}) if slug else {}
            d = v.get("data") or {}
            cur = {k: (blob.get("_am") if isinstance(blob, dict) else blob)
                   for k, blob in (d.get("Currency") or {}).items()}
            return {"fetched_at": v.get("fetchedAt"),
                    "currency": dict(sorted(cur.items(),
                                            key=lambda kv: -(kv[1] or 0))),
                    "statistics": d.get("Statistics"), "mastery": d.get("Mastery"),
                    "rank": d.get("Rank"), "rebirths": d.get("Rebirths"),
                    "eggs_hatched": d.get("EggsHatched"),
                    "booth_diamonds": d.get("BoothDiamondsEarned")}
        if p == "/api/market":
            return market.status()
        # --- automation plane (7.1 / 7.6) ---
        if p == "/api/automation":
            return automation.status()
        if p == "/api/maze/tier":
            # The ETA leans on the median run when the timestamps are thin, and
            # the log already measures that for free (2.2).
            snap = SUP.snapshot() or {}
            med = ((snap.get("stats") or {}).get("median"))
            out = tiers.eta(_num(qs.get("target"), 400_000, float), run_seconds=med)
            out["run_seconds"] = med
            out["series"] = tiers.series(int(_num(qs.get("points"), 120, int)))
            return out
        if p == "/api/automation/history":
            return {"runs": automation.history(_num(qs.get("limit"), 25, int))}
        if p == "/api/vision":
            return screen.status()
        if p == "/api/vision/probe":
            return screen.probe(qs.get("name"))
        if p == "/api/hid":
            return hid.status()
        if p == "/api/servers":
            return {"status": servers.status(),
                    "next": servers.pick(pages=_num(qs.get("pages"), 1, int)),
                    "history": servers.history(20)}
        if p == "/api/econwatch":
            return econwatch.status()
        if p == "/api/market/scarcity":
            return {"rows": market.scarcity(
                limit=_num(qs.get("limit"), 50, int),
                category=qs.get("category", "Pet"),
                min_rap=_num(qs.get("min_rap"), 1_000_000))}
        if p == "/api/market/movers":
            return market.movers(limit=_num(qs.get("limit"), 40, int))
        if p == "/api/tape":
            return tape.status()
        if p == "/api/tape/prices":
            return {"rows": tape.prices(min_fills=_num(qs.get("min_fills"), 2, int),
                                        limit=_num(qs.get("limit"), 60, int))}
        if p == "/api/tape/mispriced":
            # mispriced() already returns {rows, suspect, filters} -- wrapping it
            # again would bury the filtered list one level deeper than the UI reads.
            return tape.mispriced(min_fills=_num(qs.get("min_fills"), 3, int))
        if p == "/api/tape/recent":
            return {"rows": tape.recent(limit=_num(qs.get("limit"), 40, int))}
        if p == "/api/audit":
            return oddsaudit.audit()
        if p == "/api/audit/luck":
            return oddsaudit.luck()
        if p == "/api/audit/fflags":
            return oddsaudit.fflag_suspects()
        if p == "/api/audit/affordable":
            return oddsaudit.affordable(currency=qs.get("currency") or None,
                                        luck_mult=_num(qs.get("luck"), 1.0))
        if p == "/api/leagues":
            return pubapi.leagues(page_size=_num(qs.get("limit"), 25, int))
        # --- the item index: every published collection, with art ---
        if p == "/api/index":
            return itemindex.search(
                q=qs.get("q", ""), coll=qs.get("coll") or None,
                rarity=qs.get("rarity") or None, cat=qs.get("cat") or None,
                tag=qs.get("tag") or None, sort=qs.get("sort", "name"),
                limit=_num(qs.get("limit"), 120, int),
                offset=_num(qs.get("offset"), 0, int),
                has_icon=qs.get("icons") == "1")
        if p == "/api/index/item":
            return itemindex.item(qs.get("key", ""))
        if p == "/api/index/facets":
            return itemindex.build()["facets"]
        if p == "/api/index/status":
            return itemindex.status()
        # --- the log diagnostics plane (6.5) ---
        if p == "/api/diag":
            if not SUP.analyzer:
                return {"error": "supervisor has not attached to a log yet"}
            return {"diag": SUP.analyzer.diagnostics(),
                    "session": SUP.log_name, "runs": SUP.analyzer.stats().get("runs", 0)}
        # --- the rank plane ---
        if p == "/api/rank":
            return rank.state(force=qs.get("force") == "1")
        if p == "/api/rank/plan":
            return rank.plan(force=qs.get("force") == "1")
        if p == "/api/rank/lexicon":
            lex = rank.lexicon()
            return {"types": [lex[k] for k in sorted(lex)], "status": rank.status()}
        if p == "/api/rank/ladder":
            return {"ranks": rank.ladder()}
        if p == "/api/rank/history":
            return {"goals": db.q(
                "SELECT * FROM goal_done ORDER BY COALESCE(done,last_seen) DESC LIMIT ?",
                (_num(qs.get("limit"), 60, int),))}
        if p == "/api/health":
            return {"ok": True, "running": SUP.running()}
        return {"error": "unknown endpoint"}

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        body = self._body()
        try:
            return self._json(self._post(u.path, body))
        except Exception as exc:
            return self._json({"error": f"{type(exc).__name__}: {exc}",
                               "trace": traceback.format_exc(limit=3)}, 500)

    def _post(self, p, b):
        if p == "/api/supervisor/start":
            return SUP.start(backfill=b.get("backfill", True))
        if p == "/api/supervisor/stop":
            return SUP.stop()
        if p == "/api/alerts/ack":
            SUP.watchdog.ack_all()
            return {"ok": True}
        if p == "/api/mark":
            return recorder.save_mark(SUP.ring, b.get("note", ""),
                                      _num(b.get("minutes"), None),
                                      quota_used=_num(b.get("quota_used"), 0, int))
        if p == "/api/capture/start":
            SUP.ring.start_explicit()
            return {"capturing": True}
        if p == "/api/capture/stop":
            return recorder.save_explicit(SUP.ring, b.get("note", ""))
        if p == "/api/shapes/baseline":
            if b.get("clear"):
                shapes.clear_baseline()
                return {"cleared": True}
            return {"marked": shapes.mark_baseline(_num(b.get("top_n"), 20, int),
                                                   b.get("shapes"))}
        if p == "/api/shapes/label":
            db.ex("UPDATE shapes SET label=? WHERE shape=?", (b.get("label"), b.get("shape")))
            return {"ok": True}
        if p == "/api/shapes/wipe_session":
            return {"ok": recorder.wipe_session()}
        if p == "/api/ingest":
            path = b.get("path")
            if not path:
                return {"error": "path required"}
            a = runs.ingest_file(path)
            return {"session": a.session_id, "stats": a.stats()}
        if p == "/api/pulls":
            odds.record_pull(b.get("egg"), b.get("pet"),
                             _num(b.get("count"), 1, int), b.get("source", "manual"))
            return {"ok": True, "rows": odds.infer(b.get("egg"))}
        if p == "/api/index/refresh":
            return itemindex.refresh(force=True)
        if p == "/api/index/warm":
            return itemindex.warm_icons(coll=b.get("coll"),
                                        budget_s=_num(b.get("budget_s"), 25, int),
                                        limit=_num(b.get("limit"), 400, int))
        if p == "/api/watcher/scan":
            return bg_api.scan_hashes(force=True)
        if p == "/api/quota/spend":
            return quota.spend(_num(b.get("n"), 1, int))
        if p == "/api/oauth/start":
            return oauth.begin(port=_num(b.get("port"), 8731, int))
        if p == "/api/oauth/forget":
            return oauth.forget()
        if p == "/api/settings":
            return {"settings": config.update_settings(b)}
        if p == "/api/archive/run":
            return archiver.archive_all()
        if p == "/api/rank/snapshot":
            return rank.snapshot(force=True)
        if p == "/api/rank/discover":
            return rank.discover()
        if p == "/api/rank/label":
            if b.get("type") is None or not b.get("label"):
                return {"error": "type and label are required"}
            return rank.label_type(b["type"], b["label"], b.get("note", ""))
        if p == "/api/automation/start":
            return automation.RUN.start(b.get("routine", ""), b.get("opts") or {})
        if p == "/api/automation/stop":
            return automation.RUN.stop(b.get("reason") or "stopped from the dashboard")
        if p == "/api/automation/rehearse":
            sc = b.get("scenario")
            return {"results": [rehearse.run(sc)] if sc else rehearse.run_all()}
        if p == "/api/maze/tier":
            # A manual reading, for when the keeper is not the one looking.
            return tiers.record(b.get("tier"), confidence=b.get("confidence"),
                                source="manual")
        if p == "/api/maze/tier/clear":
            return tiers.clear()
        if p == "/api/hid/kill":
            hid.KILL.set()
            return {"kill": True, "note": "kill switch latched — clear it by starting a run"}
        if p == "/api/vision/template":
            frame, rect = screen.grab_window()
            if frame is None:
                return {"error": "Roblox window not found"}
            return screen.save_template(b["name"], frame, b["frac"])
        if p == "/api/vision/glyph":
            frame, rect = screen.grab_window()
            if frame is None:
                return {"error": "Roblox window not found"}
            return screen.save_glyph(b["glyph"], frame, b["frac"])
        if p == "/api/vision/region":
            return {"regions": screen.set_region(b["name"], b["frac"])}
        if p == "/api/vision/read":
            return screen.probe(b.get("name"), b.get("frac"))
        if p == "/api/econwatch/tick":
            return econwatch.tick(force=bool(b.get("force")))
        if p == "/api/market/snapshot":
            return market.snapshot()
        if p == "/api/tape/sweep":
            return tape.sweep(pages=int(b.get("pages", 1)),
                              page_size=int(b.get("page_size", 100)),
                              budget_s=int(b.get("budget_s", 120)))
        if p == "/api/tape/harvest":
            return {"added": tape.harvest(b.get("slug"))}
        if p == "/api/audit/persist":
            return oddsaudit.persist(force=bool(b.get("force")))
        if p == "/api/notify/test":
            return notify.post("PS99 helper: webhook test.")
        if p == "/api/rejoin":
            job = b.get("job_id") or (SUP.analyzer.job_id if SUP.analyzer else None)
            return {"uri": watchdog.rejoin_uri(job), "job_known": bool(job)}
        return {"error": "unknown endpoint"}


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass


def already_running(host="127.0.0.1", port=8730):
    """A second launch should raise the existing window, not fight for the port."""
    import socket
    with socket.socket() as sk:
        sk.settimeout(0.4)
        try:
            sk.connect((host, port))
            return True
        except OSError:
            return False


def serve(host="127.0.0.1", port=8730, autostart=True, open_window=True):
    url = f"http://{host}:{port}/"

    # Launched twice (double-clicked shortcut): raise the window we already have,
    # and only open a new one if there is nothing to raise.
    if already_running(host, port):
        print(f"ps99helper already running -> {url}")
        if not open_window or desktop.focus_existing():
            return
        if desktop.have_native():
            return desktop.run_native(url)
        desktop.launch_browser(url)
        return

    config.ensure_dirs()
    db.conn()
    if autostart:
        SUP.start()
    # Building the index cold means fetching 35 collections; warm it off the
    # main thread so the first visit to the Index tab is a cache read, not an
    # 18-second wait. Failure here is not fatal -- the tab rebuilds on demand.
    threading.Thread(target=lambda: _quiet(itemindex.build), daemon=True).start()
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"ps99helper -> {url}")

    if open_window and desktop.have_native():
        # pywebview owns the main thread, so the server moves to a daemon thread
        # and the process exits with the window.
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            desktop.run_native(url)
        finally:
            SUP.stop()
            httpd.shutdown()
            httpd.server_close()
        return

    if open_window:
        threading.Timer(0.8, lambda: print("  window:", desktop.launch_browser(url))).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopping")
    finally:
        SUP.stop()
        httpd.server_close()
