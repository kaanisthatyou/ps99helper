"""3.2 - OAuth 2.0 + PKCE against db.biggames.io.

Read-only by design: BIG Games ships no write scopes (5.7). Access tokens last
30 days and there is no refresh endpoint, so expiry means a full re-auth -- the
UI shows the countdown rather than pretending it can renew.

Blocked on question 9.5: the app has to be registered at
db.biggames.io/settings/developer-apps first. Everything here is exercised the
moment a client id and secret land in settings.
"""
import base64
import hashlib
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import config, db, quota

TOKEN_TTL_DAYS = 30
_pending = {}
_flow = {"running": False, "result": None, "started": None}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def make_challenge():
    verifier = _b64(secrets.token_bytes(64))
    # code_challenge_method must be exactly S256 (3.2)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def redirect_uri(port=8731):
    """Whatever the provider actually accepted at registration wins.

    OAuth compares this string exactly, so a mismatch anywhere -- host, port,
    trailing slash -- is a 400 with no further explanation.
    """
    return (config.settings().get("oauth_redirect") or "").strip()         or f"http://127.0.0.1:{port}/callback"


def redirect_port(port=8731):
    """The port the loopback listener must bind, taken from the redirect."""
    uri = redirect_uri(port)
    try:
        parsed = urllib.parse.urlparse(uri)
        return parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return port


def authorize_url(port=8731):
    s = config.settings()
    if not s["oauth_client_id"]:
        return {"error": "no client_id configured -- register the app first (9.5)"}
    verifier, challenge = make_challenge()
    state = _b64(secrets.token_bytes(16))
    _pending[state] = {"verifier": verifier, "port": port,
                       "created": datetime.now(timezone.utc)}
    redirect = redirect_uri(port)
    params = {
        "response_type": "code",
        "client_id": s["oauth_client_id"],
        "redirect_uri": redirect,
        "scope": " ".join(config.OAUTH_SCOPES),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return {"url": f"{config.OAUTH_AUTHORIZE}?{urllib.parse.urlencode(params)}",
            "state": state, "redirect_uri": redirect}


class _CallbackHandler(BaseHTTPRequestHandler):
    result = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        qs = urllib.parse.parse_qs(parsed.query)
        _CallbackHandler.result = {k: v[0] for k, v in qs.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<body style='background:#0b0d10;color:#dfe4ea;"
                         b"font:14px system-ui;padding:40px'>Authorised. "
                         b"You can close this tab.</body>")

    def log_message(self, *a):
        pass


def run_flow(port=8731, timeout=300, open_browser=True):
    """Blocking: opens the browser, waits on the loopback listener, exchanges."""
    info = authorize_url(port)
    if "error" in info:
        return info
    srv = HTTPServer(("127.0.0.1", redirect_port(port)), _CallbackHandler)
    srv.timeout = timeout
    _CallbackHandler.result = None
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    if open_browser:
        webbrowser.open(info["url"])
    t.join(timeout)
    srv.server_close()
    res = _CallbackHandler.result
    if not res:
        return {"error": "timed out waiting for the callback"}
    if res.get("state") not in _pending:
        return {"error": "state mismatch -- refusing the callback"}   # 3.2
    pend = _pending.pop(res["state"])
    if "code" not in res:
        return {"error": res.get("error", "no code returned")}
    return exchange(res["code"], pend["verifier"], redirect_uri(port))


def exchange(code, verifier, redirect_uri):
    s = config.settings()
    basic = base64.b64encode(
        f"{s['oauth_client_id']}:{s['oauth_client_secret']}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }).encode()
    req = urllib.request.Request(config.OAUTH_TOKEN, data=body, headers={
        "Authorization": f"Basic {basic}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": config.USER_AGENT,
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        return {"error": f"token exchange failed: {exc.code} {exc.read()[:200]!r}"}
    except urllib.error.URLError as exc:
        return {"error": f"token exchange failed: {exc}"}
    tok["obtained"] = datetime.now(timezone.utc).isoformat()
    db.kv_set("oauth_token", tok)
    return {"ok": True, "scopes": tok.get("scope"), "expires_days": TOKEN_TTL_DAYS}


def begin(port=8731):
    """Validate first, then run the flow on a thread.

    The old version fired the thread unconditionally and reported success, so a
    missing client id looked exactly like a working button that did nothing.
    """
    s = config.settings()
    missing = [k for k in ("oauth_client_id", "oauth_client_secret") if not s[k]]
    if missing:
        return {"error": "not registered yet: " + ", ".join(missing) +
                " are empty. Register the app at db.biggames.io/settings/developer-apps,"
                " then paste the id and secret into Settings and Save (9.5).",
                "needs_registration": True}
    if _flow["running"]:
        return {"error": "an authorisation is already in progress -- "
                         "finish or close that browser tab first"}
    import socket
    with socket.socket() as sk:
        try:
            sk.bind(("127.0.0.1", redirect_port(port)))
        except OSError:
            return {"error": f"loopback port {port} is busy; close whatever is using it"}

    _flow.update({"running": True, "result": None,
                  "started": datetime.now(timezone.utc).isoformat()})

    def go():
        try:
            _flow["result"] = run_flow(port=port)
        except Exception as exc:                      # never strand the UI
            _flow["result"] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            _flow["running"] = False

    threading.Thread(target=go, daemon=True).start()
    return {"started": True, "redirect_uri": redirect_uri(port),
            "note": "approve in the browser tab that just opened"}


def progress():
    return dict(_flow)


def token():
    return db.kv_get("oauth_token")


def status():
    s = config.settings()
    tok = token()
    out = {
        "registered": bool(s["oauth_client_id"]),
        "authorised": bool(tok),
        "scopes": config.OAUTH_SCOPES,
        "note": "read-only: BIG Games publishes no write scopes",
        "quota": quota.state(),
        "flow": dict(_flow),
    }
    if tok and tok.get("obtained"):
        try:
            exp = datetime.fromisoformat(tok["obtained"]) + timedelta(days=TOKEN_TTL_DAYS)
            left = exp - datetime.now(timezone.utc)
            out["expires"] = exp.isoformat()
            out["days_left"] = round(left.total_seconds() / 86400, 1)
            out["expired"] = left.total_seconds() <= 0
            # no refresh endpoint exists (3.2)
            out["renewal"] = "full re-auth -- there is no refresh endpoint"
        except ValueError:
            pass
    return out


def forget():
    db.kv_set("oauth_token", None)
    return {"ok": True}
