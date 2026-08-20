"""Desktop shell.

Three tiers, best first:

1. **Native window** via pywebview on the Edge WebView2 runtime. A real OS window
   with its own taskbar entry and no browser chrome of any kind. This is the one
   that actually looks like an application.
2. **Chromium app mode** (`--app=`) as a fallback. Note that Opera and Opera GX
   *ignore* `--app` and open an ordinary browser window, which is exactly the
   thing this module exists to avoid -- so Opera is deliberately last in the
   candidate list rather than first.
3. A plain browser tab, if nothing else exists.

pywebview must own the main thread, so `serve()` runs the HTTP server on a
background thread and hands the main thread over here.
"""
import os
import shutil
import subprocess
import webbrowser
from pathlib import Path

from . import config

WIN_W, WIN_H = 1060, 740
MIN_W, MIN_H = 820, 560

# Opera last: it silently downgrades --app to a normal window.
CANDIDATES = [
    ("Edge", [r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
              r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"]),
    ("Chrome", [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"]),
    ("Brave", [r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"]),
    ("Vivaldi", [r"%LOCALAPPDATA%\Vivaldi\Application\vivaldi.exe"]),
    ("Opera GX", [r"%LOCALAPPDATA%\Programs\Opera GX\opera.exe"]),
    ("Opera", [r"%LOCALAPPDATA%\Programs\Opera\opera.exe"]),
]


TITLE = "PS99 Helper"


def have_native():
    try:
        import webview  # noqa: F401
        return True
    except ImportError:
        return False


def focus_existing(title=TITLE):
    """Raise an already-open window instead of stacking a second one.

    Double-clicking the shortcut twice should behave like every other desktop
    app: the window you already have comes forward.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        hwnd = u32.FindWindowW(None, title)
        if not hwnd:
            return False
        SW_RESTORE = 9
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, SW_RESTORE)
        u32.SetForegroundWindow(hwnd)
        return True
    except (OSError, AttributeError):
        return False


def run_native(url, width=WIN_W, height=WIN_H):
    """Blocking. Owns the main thread until the window is closed."""
    import webview
    webview.create_window(
        "PS99 Helper", url,
        width=width, height=height,
        min_size=(MIN_W, MIN_H),
        background_color="#0b0e14",
        text_select=True,
    )
    # edgechromium = the WebView2 runtime, which ships with Windows 10/11.
    webview.start(gui="edgechromium")
    return {"mode": "native window", "backend": "WebView2"}


def find_chromium():
    for name, paths in CANDIDATES:
        for raw in paths:
            p = Path(os.path.expandvars(raw))
            if p.exists():
                return name, str(p)
    for exe in ("chrome", "msedge", "brave", "vivaldi", "chromium"):
        found = shutil.which(exe)
        if found:
            return exe, found
    return None, None


def launch_browser(url, width=WIN_W, height=WIN_H):
    """Non-blocking fallback when there is no native backend."""
    name, exe = find_chromium()
    if not exe:
        webbrowser.open(url)
        return {"mode": "browser tab", "browser": "default"}
    profile = Path(config.DATA) / "window"
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        exe, f"--app={url}",
        f"--window-size={width},{height}", "--window-position=80,60",
        # Own profile dir -> a real separate window, not a tab in a running instance.
        f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check",
        "--disable-features=Translate,MediaRouter",
    ]
    try:
        subprocess.Popen(args, close_fds=True)
        return {"mode": "app window", "browser": name}
    except OSError as exc:
        webbrowser.open(url)
        return {"mode": "browser tab", "browser": "default", "error": str(exc)}
