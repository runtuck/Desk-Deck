"""Everything that touches macOS: opening apps, URLs and Shortcuts, Dock badge counts, app icons, the LAN address.

No shell is ever involved: every command is an argument list, and targets only come from the Mac's own config file.
"""
import os
import plistlib
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import home

APP_DIRS = [Path("/Applications"), Path("/System/Applications"), Path("/System/Applications/Utilities"),
            Path.home() / "Applications", Path("/System/Library/CoreServices")]
_LABEL = re.compile(r'"label"="([^"]*)"')


FRONT_SCRIPT = """on run argv
    set appName to item 1 of argv
    tell application appName to reopen
    tell application appName to activate
end run"""


def is_running(name: str) -> bool:
    try:
        r = subprocess.run(["lsappinfo", "find", f"name={name}"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "ASN:" in r.stdout


def _bring_forward(name: str) -> None:
    """Like clicking the app in the Dock: `reopen` (shows a window if it has none) then `activate`, which also moves
    off a full-screen app to the Space the app's window is on. `open -a` alone often does not leave a full-screen
    Space when it comes from a background process like this one. Falls back to `open -a` if AppleScript fails."""
    try:
        r = subprocess.run(["osascript", "-e", FRONT_SCRIPT, name], capture_output=True, text=True, timeout=8)
        ok = r.returncode == 0
        why = r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, why = False, str(e)
    if not ok:
        print(f"[desk-deck] AppleScript could not bring {name!r} forward ({why}); using open -a", file=sys.stderr, flush=True)
        subprocess.run(["open", "-a", name], capture_output=True, timeout=8)


def open_app(name: str) -> None:
    """Bring the app to the front (switching Spaces if needed), launching it if it isn't running.
    Runs in the background so the phone gets its answer at once."""
    threading.Thread(target=_launch_and_front, args=(name,), daemon=True).start()


def _launch_and_front(name: str) -> None:
    """A launch started from a background process opens behind the current app, so wait for it, then bring it forward."""
    if not is_running(name):
        subprocess.run(["open", "-a", name], capture_output=True, timeout=15)
        for _ in range(40):
            if is_running(name):
                break
            time.sleep(0.25)
        time.sleep(0.5)                       # let its first window appear
    _bring_forward(name)


def raise_window(app: str, window: str) -> bool:
    """Bring one of the Claude app's windows forward through Desk Deck Helper.app, which picks it from Claude's
    Window menu (that also reaches windows full screen in another Space). The helper holds the Accessibility
    permission itself, so nothing else Desk Deck runs needs it. False when the helper is missing, not allowed yet,
    or has no such window: the caller then falls back."""
    import tempfile
    from .helper import APP
    if app != "Claude" or not window or not APP.exists():
        return False
    fd, result = tempfile.mkstemp(prefix="desk-deck-raise-", suffix=".txt")
    os.close(fd)
    os.unlink(result)
    try:
        subprocess.run(["open", "-n", "-g", str(APP), "--args", "raise", window, result], capture_output=True,
                       timeout=8)
        for _ in range(40):
            if os.path.exists(result):
                time.sleep(0.05)
                with open(result, encoding="utf-8") as f:
                    out = f.read().strip()
                if out != "ok":
                    print(f"[desk-deck] helper could not raise {window!r}: {out}", file=sys.stderr, flush=True)
                return out == "ok"
            time.sleep(0.1)
        print(f"[desk-deck] helper gave no answer for {window!r}", file=sys.stderr, flush=True)
        return False
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"[desk-deck] helper failed for {window!r}: {e}", file=sys.stderr, flush=True)
        return False
    finally:
        try:
            os.unlink(result)
        except OSError:
            pass


def open_in_window_or_url(app: str, window: str, url: str) -> None:
    """Raise the app's window with this title if it has one, else open the link and bring the app forward.
    In the background, so the phone gets its answer at once."""
    def run():
        if window and raise_window(app, window):
            return
        subprocess.run(["open", url], capture_output=True, timeout=8)
        _launch_and_front(app)
    threading.Thread(target=run, daemon=True).start()


def open_url(url: str) -> None:
    subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_app_file(path) -> None:
    """Open a file in the default text editor."""
    subprocess.Popen(["open", "-t", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_shortcut(name: str) -> None:
    subprocess.Popen(["shortcuts", "run", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def shortcut_names() -> list[str]:
    """The Shortcuts in the Shortcuts app, for the button editor."""
    try:
        out = subprocess.run(["shortcuts", "list"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({line.strip() for line in out.splitlines() if line.strip()}, key=str.lower)


def parse_badge(out: str) -> str | None:
    """lsappinfo prints `"StatusLabel"={ "label"="3" }` with a count, `kCFNULL` / `[ NULL ]` with none."""
    m = _LABEL.search(out or "")
    if not m:
        return None
    label = m.group(1).strip()
    return label or None


def badge(app: str) -> str | None:
    """The Dock badge of a running app ("3", "•"...), or None."""
    try:
        p = subprocess.run(["lsappinfo", "info", "-only", "StatusLabel", app], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_badge(p.stdout)


def find_app(name: str) -> Path | None:
    for d in APP_DIRS:
        p = d / f"{name}.app"
        if p.is_dir():
            return p
    return None


def icon_png(name: str) -> Path | None:
    """A 160px PNG of the app's icon, cached. None when the app or its .icns file can't be found."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    out = home() / "icons" / f"{safe}.png"
    if out.exists():
        return out
    app = find_app(name)
    if not app:
        return None
    try:
        info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return None
    icon = info.get("CFBundleIconFile") or "AppIcon"
    icns = app / "Contents" / "Resources" / (icon if icon.endswith(".icns") else icon + ".icns")
    if not icns.exists():
        return None
    out.parent.mkdir(exist_ok=True)
    try:
        subprocess.run(["sips", "-s", "format", "png", "-Z", "160", str(icns), "--out", str(out)],
                       capture_output=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out if out.exists() else None


def local_name() -> str:
    """This Mac's Bonjour name (System Settings > General > Sharing > Local hostname) plus ".local", or "". Phones
    find it on the home network by name, so it keeps working when the router hands the Mac a new address."""
    try:
        out = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    name = out.stdout.strip().lower()
    return f"{name}.local" if out.returncode == 0 and re.fullmatch(r"[a-z0-9-]{1,63}", name) else ""


def lan_ip() -> str:
    """This Mac's address on the home network (no packet is sent: a UDP connect only picks the route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


_MAC_ADDR = re.compile(r"\bat ([0-9a-f]{1,2}(?::[0-9a-f]{1,2}){5})\b", re.I)


def gateway_mac() -> str:
    """The hardware address of the current network's router: how Desk Deck tells "home" from any other Wi-Fi.
    Empty when offline or unknown."""
    try:
        r = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=3)
        gw = next((ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if ln.strip().startswith("gateway:")), "")
        if not re.fullmatch(r"[0-9.]+", gw):
            return ""
        a = subprocess.run(["arp", "-n", gw], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = _MAC_ADDR.search(a.stdout)
    return ":".join(p.zfill(2) for p in m.group(1).lower().split(":")) if m else ""


TERMINALS = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "ghostty": "Ghostty", "WarpTerminal": "Warp",
             "vscode": "Visual Studio Code", "WezTerm": "WezTerm", "Hyper": "Hyper", "Tabby": "Tabby", "kitty": "kitty"}


def terminal_app(term_program: str) -> str:
    return TERMINALS.get(term_program or "", "Terminal")
