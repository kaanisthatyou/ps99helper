"""Create Desktop and Start Menu shortcuts for PS99 Helper.

    python tools/install_shortcut.py            # Desktop + Start Menu
    python tools/install_shortcut.py --remove   # take them away again

Targets `pythonw.exe` so there is no console window behind the app, and points
at the generated icon so the taskbar button matches the window.
"""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / "run.py"
ICON = ROOT / "ps99" / "web" / "icon.ico"
NAME = "PS99 Helper.lnk"

PS_CREATE = r"""
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut('{path}')
$lnk.TargetPath = '{target}'
$lnk.Arguments = '"{script}"'
$lnk.WorkingDirectory = '{cwd}'
$lnk.IconLocation = '{icon},0'
$lnk.Description = 'PS99 Helper - supervisor and data tool for Pet Simulator 99'
$lnk.WindowStyle = 1
$lnk.Save()
Write-Output 'ok'
"""


def pythonw():
    """The windowed interpreter next to the running one."""
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def _ps(script):
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout.strip()


def targets():
    desktop = _ps("[Environment]::GetFolderPath('Desktop')")
    programs = _ps("[Environment]::GetFolderPath('Programs')")
    return [Path(desktop) / NAME, Path(programs) / NAME]


def install():
    if not ICON.exists():
        print("icon missing -- generating it first")
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_icon.py")], check=True)
    made = []
    for dest in targets():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _ps(PS_CREATE.format(path=dest, target=pythonw(), script=RUN, cwd=ROOT, icon=ICON))
        made.append(dest)
        print(f"created {dest}")
    return made


def remove():
    for dest in targets():
        if dest.exists():
            dest.unlink()
            print(f"removed {dest}")
        else:
            print(f"absent  {dest}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--remove", action="store_true")
    a = ap.parse_args()
    remove() if a.remove else install()
