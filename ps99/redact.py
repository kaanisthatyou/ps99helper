"""7.3 - secret redaction.

The client log carries a private-server accessCode (a join credential), the
userId, jobIds and server IPs. Anything that leaves this machine -- archives,
exported recordings, Discord posts -- goes through here first.

Pattern matching alone loses this game: the same userId appears as `userid:`,
`rbxuid=`, `"UserId"%3a` inside a URL-encoded join ticket, `/v1/users/<id>` in
API URLs and `userIds=` in query strings, and the username turns up inside
Workspace instance paths. So the module also *learns* the account's literal
identifiers from the log and scrubs those strings wherever they appear.
"""
import re

_BS = chr(92)

_PATTERNS = [
    # accessCode is the one that actually grants access to something.
    (re.compile(r"(accessCode[\"'=: ]{1,4})([0-9a-fA-F-]{8,})"), r"\1<REDACTED-ACCESSCODE>"),
    (re.compile(r"(linkCode[\"'=: ]{1,4})([0-9a-fA-F-]{8,})"), r"\1<REDACTED-LINKCODE>"),
    (re.compile(r"(userid[:=]\s*)(\d{4,})", re.I), r"\1<REDACTED-USERID>"),
    # The account id has several spellings: the RBXEventTrackerV2 cookie
    # (rbxuid=), the launchGame hybrid event's JSON ("browserTrackerId":), and
    # avatar thumbnail URLs (rbxthumb://...&id=).
    (re.compile(r"\"?\b(rbxuid|rbxid|browserid|browserTrackerId|userId)\"?\s*[=:]\s*\"?(\d{4,})\"?",
                re.I), r"\1=<REDACTED-ID>"),
    (re.compile(r"(rbxthumb://type=Avatar[A-Za-z]*&id=)(\d+)", re.I), r"\1<REDACTED-ID>"),
    (re.compile(r"(users/)(\d{5,})", re.I), r"\1<REDACTED-ID>"),
    (re.compile(r"(userIds=)(\d{5,})", re.I), r"\1<REDACTED-ID>"),
    (re.compile(r"(Players\.)([A-Za-z0-9_]{3,20})"), r"\1<PLAYER>"),
    (re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"), "<IP>"),
    (re.compile(r"(Joining game ')([0-9a-fA-F-]{36})(')"), r"\1<JOBID>\3"),
    (re.compile(r"(gameInstanceId=)([0-9a-fA-F-]{36})"), r"\1<JOBID>"),
    (re.compile(r"(sid[:=]\s*)([0-9a-fA-F-]{36})", re.I), r"\1<SID>"),
    # Home directory -> C:\Users\<USER>
    (re.compile("C:" + _BS * 2 + "Users" + _BS * 2 + r"[^" + _BS * 2 + r"\s]+", re.I),
     lambda m: "C:" + _BS + "Users" + _BS + "<USER>"),
]

# Literal identifiers learned from the log, scrubbed wherever they occur.
_LEARNED = set()

_LEARN = [
    (re.compile(r"userid[:=]\s*(\d{4,})", re.I), "id"),
    (re.compile(r"rbxuid=(\d{4,})"), "id"),
    (re.compile(r"\"UserId\"%3a(\d{4,})", re.I), "id"),
    (re.compile(r"users/(\d{6,})"), "id"),
    (re.compile(r"Players\.([A-Za-z0-9_]{3,20})"), "name"),
    (re.compile(r"\"UserName\"%3a\"([A-Za-z0-9_]{3,20})\"", re.I), "name"),
]


def learn(text: str):
    """Harvest the account's own identifiers so they can be scrubbed literally."""
    for pat, _kind in _LEARN:
        for m in pat.finditer(text or ""):
            v = m.group(1)
            if v and v not in ("Player", "LocalPlayer"):
                _LEARNED.add(v)
    return len(_LEARNED)


def learned():
    return sorted(_LEARNED)


def redact(text: str) -> str:
    if not text:
        return text
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    for lit in _LEARNED:
        if lit in text:
            text = text.replace(lit, "<REDACTED-ID>")
    return text


def redact_text(text: str) -> str:
    """Learn from the whole document first, then scrub it. Use for files."""
    learn(text)
    return redact(text)


def redact_lines(lines):
    joined = "\n".join(lines)
    return redact_text(joined).split("\n")
