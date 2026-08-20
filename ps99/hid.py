"""The actuation plane: real input via Win32 SendInput. Spec 7.1 / 7.6.

Roblox reads raw input and ignores `PostMessage`/`SendMessage`, so anything that
drives the game has to go through `SendInput` on a **foregrounded** window. That
single fact sets the shape of everything here:

- one game instance at a time, and the machine is occupied while it runs;
- if the window loses focus mid-sequence, the next keystroke lands in whatever
  took focus instead -- a browser, a chat box, a terminal. That is the failure
  mode this module exists to prevent.

**Four rails, all on by default.**

1. `dry_run` is the default. Nothing reaches the OS until it is explicitly
   cleared, and every intent is still recorded so a routine can be exercised
   end to end without touching the game.
2. **Foreground guard.** Every event checks that the Roblox window is frontmost
   first. Lose focus and the run aborts rather than typing into something else.
3. **Panic key.** Scroll Lock is polled before every event and latches the kill
   switch. It is checked with `GetAsyncKeyState`, so it works even though the
   game holds focus.
4. **Budget.** A run carries a hard event ceiling and a wall-clock deadline.
   A stuck state machine stops being a stuck state machine and starts being a
   thousand keypresses; the ceiling is what makes that impossible.

Deliberately absent: anything that hides this from the game. No timing
obfuscation, no input-stack tricks, no process tampering. Delays here exist
because menus animate and the UI needs to settle -- if a click lands before a
panel has finished opening it hits the wrong element. That is a correctness
requirement, not a disguise. Roblox prohibits automation regardless of method
(7.6); this belongs on an alt, not on the account holding inventory.
"""
import ctypes
import ctypes.wintypes as wt
import random
import threading
import time

# --- Win32 -----------------------------------------------------------------

u32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_WHEEL = 0x0800

VK_SCROLL = 0x91

# Scan codes: Roblox's input layer is happier with scan codes than virtual keys,
# and scan codes are keyboard-layout independent -- a VK_W on an AZERTY layout
# is not the key labelled W.
SC = {
    "w": 0x11, "a": 0x1E, "s": 0x1F, "d": 0x20, "e": 0x12, "q": 0x10,
    "space": 0x39, "shift": 0x2A, "ctrl": 0x1D, "tab": 0x0F, "esc": 0x01,
    "enter": 0x1C, "backspace": 0x0E,
    "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06,
    "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A, "0": 0x0B,
}


class _MI(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class _KI(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class _U(ctypes.Union):
    _fields_ = [("mi", _MI), ("ki", _KI)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _U)]


# --- state -----------------------------------------------------------------

class Aborted(Exception):
    """Raised the moment a rail trips. Routines let it propagate."""


class Session:
    """One actuation budget. Nothing sends input without one."""

    def __init__(self, dry_run=True, max_events=4000, max_seconds=1800,
                 require_foreground=True, window_match="Roblox"):
        self.dry_run = dry_run
        self.max_events = max_events
        self.deadline = time.time() + max_seconds
        self.require_foreground = require_foreground
        self.window_match = window_match
        self.events = 0
        self.log = []
        self.aborted = None
        self._lock = threading.Lock()

    # -- rails --
    def check(self):
        if self.aborted:
            raise Aborted(self.aborted)
        if KILL.is_set():
            self.abort("kill switch set")
        if panic_pressed():
            KILL.set()
            self.abort("panic key (Scroll Lock)")
        if self.events >= self.max_events:
            self.abort(f"event ceiling reached ({self.max_events})")
        if time.time() > self.deadline:
            self.abort("wall-clock deadline reached")
        if self.require_foreground and not self.dry_run and not roblox_foreground(self.window_match):
            self.abort("Roblox is no longer the foreground window")

    def abort(self, why):
        self.aborted = why
        raise Aborted(why)

    def _record(self, kind, detail):
        with self._lock:
            self.events += 1
            self.log.append({"t": round(time.time(), 3), "kind": kind,
                             "detail": detail, "dry": self.dry_run})
            if len(self.log) > 500:
                del self.log[:200]

    def _send(self, *inputs):
        self.check()
        if self.dry_run:
            return 0
        n = len(inputs)
        arr = (INPUT * n)(*inputs)
        sent = u32.SendInput(n, ctypes.byref(arr), ctypes.sizeof(INPUT))
        if sent != n:
            self.abort(f"SendInput rejected ({sent}/{n}, err "
                       f"{ctypes.get_last_error()})")
        return sent

    # -- settle --
    def settle(self, seconds, jitter=0.15):
        """Wait for the UI to finish animating, polling the rails while we do.

        Jitter is small and exists so a fixed cadence does not line up with an
        animation's frame boundary and read the same half-drawn panel forever.
        """
        end = time.time() + seconds * (1 + random.uniform(-jitter, jitter))
        while time.time() < end:
            self.check()
            time.sleep(min(0.05, max(0.0, end - time.time())))

    # -- keyboard --
    def key_down(self, name):
        sc = SC[name]
        self._record("key_down", name)
        ki = _KI(0, sc, KEYEVENTF_SCANCODE, 0, None)
        return self._send(INPUT(INPUT_KEYBOARD, _U(ki=ki)))

    def key_up(self, name):
        sc = SC[name]
        self._record("key_up", name)
        ki = _KI(0, sc, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, None)
        return self._send(INPUT(INPUT_KEYBOARD, _U(ki=ki)))

    def tap(self, name, hold=0.05):
        self.key_down(name)
        self.settle(hold, jitter=0.3)
        self.key_up(name)

    def hold(self, name, seconds):
        """Hold a key for a duration, releasing it even if a rail trips."""
        self.key_down(name)
        try:
            self.settle(seconds, jitter=0.05)
        finally:
            # A movement key left stuck down walks the character into a wall
            # forever. Release is not optional.
            try:
                self.key_up(name)
            except Aborted:
                if not self.dry_run:
                    ki = _KI(0, SC[name], KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, None)
                    arr = (INPUT * 1)(INPUT(INPUT_KEYBOARD, _U(ki=ki)))
                    u32.SendInput(1, ctypes.byref(arr), ctypes.sizeof(INPUT))
                raise

    def type_text(self, text):
        """Unicode path -- used for search boxes, never for movement."""
        for ch in str(text):
            self._record("type", ch)
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                ki = _KI(0, ord(ch), flags, 0, None)
                self._send(INPUT(INPUT_KEYBOARD, _U(ki=ki)))
            self.settle(0.02, jitter=0.4)

    # -- mouse --
    def move_to(self, x, y):
        """Absolute move in virtual-desktop coordinates."""
        sw = u32.GetSystemMetrics(0) or 1
        sh = u32.GetSystemMetrics(1) or 1
        ax = int(x * 65535 / sw)
        ay = int(y * 65535 / sh)
        self._record("move", f"{x},{y}")
        mi = _MI(ax, ay, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, None)
        return self._send(INPUT(INPUT_MOUSE, _U(mi=mi)))

    def click(self, x=None, y=None, button="left", settle=0.12):
        if x is not None:
            self.move_to(x, y)
            self.settle(0.05, jitter=0.4)
        down, up = ((MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if button == "left"
                    else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP))
        self._record("click", f"{button}@{x},{y}")
        self._send(INPUT(INPUT_MOUSE, _U(mi=_MI(0, 0, 0, down, 0, None))))
        self.settle(0.04, jitter=0.5)
        self._send(INPUT(INPUT_MOUSE, _U(mi=_MI(0, 0, 0, up, 0, None))))
        self.settle(settle)

    def look(self, dx, dy=0):
        """Relative camera drag. Roblox turns the camera on right-drag."""
        self._record("look", f"{dx},{dy}")
        self._send(INPUT(INPUT_MOUSE, _U(mi=_MI(0, 0, 0, MOUSEEVENTF_RIGHTDOWN, 0, None))))
        steps = max(1, int(abs(dx) / 40) + 1)
        for i in range(steps):
            self._send(INPUT(INPUT_MOUSE, _U(mi=_MI(
                int(dx / steps), int(dy / steps), 0, MOUSEEVENTF_MOVE, 0, None))))
            self.settle(0.015, jitter=0.3)
        self._send(INPUT(INPUT_MOUSE, _U(mi=_MI(0, 0, 0, MOUSEEVENTF_RIGHTUP, 0, None))))
        self.settle(0.08)

    def status(self):
        return {"dry_run": self.dry_run, "events": self.events,
                "max_events": self.max_events,
                "seconds_left": round(max(0, self.deadline - time.time())),
                "aborted": self.aborted, "recent": self.log[-12:]}


# --- module-level rails ----------------------------------------------------

KILL = threading.Event()


def panic_pressed():
    """Scroll Lock as a latching panic key.

    `GetAsyncKeyState` reads the physical key state, so this still works while
    the game holds focus and swallows normal hotkeys.
    """
    try:
        return bool(u32.GetAsyncKeyState(VK_SCROLL) & 0x0001) or bool(
            u32.GetKeyState(VK_SCROLL) & 0x0001)
    except OSError:
        return False


def foreground_title():
    try:
        h = u32.GetForegroundWindow()
        if not h:
            return ""
        n = u32.GetWindowTextLengthW(h)
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(h, buf, n + 1)
        return buf.value or ""
    except OSError:
        return ""


def roblox_foreground(match="Roblox"):
    return match.lower() in foreground_title().lower()


def find_roblox_window(match="Roblox"):
    """(hwnd, title, rect) for the game window, or None."""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        if not u32.IsWindowVisible(h):
            return True
        n = u32.GetWindowTextLengthW(h)
        if not n:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(h, buf, n + 1)
        if match.lower() in (buf.value or "").lower():
            r = wt.RECT()
            u32.GetWindowRect(h, ctypes.byref(r))
            found.append((h, buf.value, (r.left, r.top, r.right, r.bottom)))
        return True

    try:
        u32.EnumWindows(cb, 0)
    except OSError:
        return None
    return found[0] if found else None


def focus_roblox(match="Roblox"):
    w = find_roblox_window(match)
    if not w:
        return False
    try:
        u32.ShowWindow(w[0], 9)          # SW_RESTORE
        u32.SetForegroundWindow(w[0])
        time.sleep(0.25)
    except OSError:
        return False
    return roblox_foreground(match)


def status():
    w = find_roblox_window()
    return {
        "kill": KILL.is_set(),
        "panic_latched": panic_pressed(),
        "foreground": foreground_title(),
        "roblox_foreground": roblox_foreground(),
        "roblox_window": {"title": w[1], "rect": w[2]} if w else None,
    }
