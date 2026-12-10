"""desk-deck run | install | update | uninstall [--all] | status | on | off | helper | cert

  run        serve in this terminal (Ctrl+C stops)
  install    add the Claude Code hooks and a login item (LaunchAgent) that keeps Desk Deck running, then start it
  update     get the latest version (git pull), then restart Desk Deck and rebuild the helper
  uninstall  remove the hooks, the login item, Desk Deck Helper and its signing certificate; your config and paired
             phones stay in ~/Library/Application Support/DeskDeck (`uninstall --all` removes those too)
  status     is it running, are the hooks in place
  on         start Desk Deck (and at login again)
  off        stop it and keep it off, even after a restart, until `on` (pairing and hooks stay)
  helper     build and open Desk Deck Helper.app (~/Applications): menu bar on/off switch, Settings (pairing,
             phones, home network), and what lets a tap bring up a project's own window (needs Accessibility)
  cert       make a local code signing certificate so helper rebuilds keep their Accessibility permission
"""
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import claude, mac
from .config import Config, home

LABEL = "com.deskdeck.agent"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def run() -> None:
    import uvicorn

    from .server import create_app
    cfg = Config()
    uvicorn.run(create_app(), host="0.0.0.0", port=cfg.port, log_level="warning")


def _launchctl(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _stop(uid: int) -> None:
    """Stop the login item and wait until launchd has really let go of it (bootout returns before it is gone)."""
    _launchctl("bootout", f"gui/{uid}/{LABEL}")
    for _ in range(50):
        if _launchctl("print", f"gui/{uid}/{LABEL}").returncode != 0:
            return
        time.sleep(0.2)


def install() -> None:
    cfg = Config()
    if not cfg.home_router:
        router = mac.gateway_mac()
        if router:
            cfg.set_home_router(router)
            print("This Wi-Fi is now home: phones are served only here (change it in Desk Deck Helper > Settings).")
        else:
            print("No network found, so no home network is set yet: set it in Desk Deck Helper > Settings when you are home.")
    backup = claude.install_hooks(cfg.port)
    print(f"Claude Code hooks added to {claude.settings_path()}" + (f" (backup: {backup.name})" if backup else ""))
    log = home() / "desk-deck.log"
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "desk_deck", "run"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"},
    }
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    uid = os.getuid()
    _stop(uid)
    PLIST.write_bytes(plistlib.dumps(plist))
    _launchctl("enable", f"gui/{uid}/{LABEL}")
    r = _launchctl("bootstrap", f"gui/{uid}", str(PLIST))
    if r.returncode != 0:
        print(f"launchctl could not start it: {r.stderr.strip()}")
        sys.exit(1)
    print("Running, and starts at login. To pair your iPhone: run `desk-deck helper`, then menu bar phone icon > Settings.")


def on() -> None:
    """Start Desk Deck, and start it at login again."""
    if not PLIST.exists():
        print("Not installed yet: run `install` first.")
        sys.exit(1)
    uid = os.getuid()
    _launchctl("enable", f"gui/{uid}/{LABEL}")
    if _launchctl("print", f"gui/{uid}/{LABEL}").returncode != 0:
        r = _launchctl("bootstrap", f"gui/{uid}", str(PLIST))
        if r.returncode != 0:
            print(f"launchctl could not start it: {r.stderr.strip()}")
            sys.exit(1)
    print("Desk Deck is on. Open it on your phone.")


def off() -> None:
    """Stop Desk Deck and keep it off (also after restarts) until `on`. Pairing and hooks stay as they are."""
    uid = os.getuid()
    _launchctl("disable", f"gui/{uid}/{LABEL}")
    _stop(uid)
    print("Desk Deck is off. Your phone shows it can't reach the Mac. Run `on` to start it again.")


REPO = Path(__file__).resolve().parents[2]


def update() -> None:
    """Pull the latest code, refresh dependencies, restart the login item and rebuild the helper if it is installed."""
    if not (REPO / ".git").exists():
        print(f"{REPO} is not a git checkout: download the latest version, then run install again.")
        sys.exit(1)
    before = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["git", "-C", str(REPO), "pull", "--ff-only"], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"git pull did not work, nothing changed:\n{(r.stderr or r.stdout).strip()}")
        sys.exit(1)
    after = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if before == after:
        print("Already up to date.")
        return
    subprocess.run(["uv", "sync", "--python", "3.12", "--project", str(REPO)], check=False)
    if PLIST.exists():
        _launchctl("kickstart", "-k", f"gui/{os.getuid()}/{LABEL}")
        print("Desk Deck restarted.")
    from .helper import APP, build
    if APP.exists():
        build()
        subprocess.run(["open", "-g", str(APP)])
        print("Desk Deck Helper rebuilt.")
    print(f"Updated to {after[:7]}.")


def uninstall() -> None:
    wipe = "--all" in sys.argv[2:]
    if claude.remove_hooks():
        print("Claude Code hooks removed.")
    _stop(os.getuid())
    if PLIST.exists():
        PLIST.unlink()
        print("Login item removed. Desk Deck stopped.")
    from .helper import APP, SIGN_NAME, signing_identity
    if APP.exists():
        subprocess.run(["pkill", "-f", str(APP / "Contents/MacOS/DeskDeckHelper")], capture_output=True)
        subprocess.run(["rm", "-rf", str(APP)], check=False)
        print("Desk Deck Helper removed. (If it is still listed under Accessibility, remove it there.)")
    if signing_identity() == SIGN_NAME and not os.environ.get("DESK_DECK_SIGN_IDENTITY"):
        if subprocess.run(["security", "delete-identity", "-c", SIGN_NAME], capture_output=True).returncode == 0:
            print(f'Signing certificate "{SIGN_NAME}" removed from your keychain.')
    data = home()
    if wipe:
        subprocess.run(["rm", "-rf", str(data)], check=False)
        print(f"Removed {data} (config, paired phones, read marks, log).")
    else:
        print(f"Kept your config and paired phones in {data}. `uninstall --all` removes them too.")


def helper() -> None:
    from .helper import build, signing_identity
    app = build()
    subprocess.run(["open", str(app), "--args", "settings"])
    print(f"Built {app} and opened its Settings window. It lives in the menu bar (phone icon).")
    print("To let a tap open project windows: Settings > Claude Code > Allow, then switch on Desk Deck Helper in")
    print("System Settings > Privacy & Security > Accessibility.")
    if signing_identity() == "-":
        print("Signed ad hoc, so each rebuild needs that switch again. Run `desk-deck cert` once to keep it.")


def cert() -> None:
    from .helper import SIGN_NAME, make_cert
    if make_cert():
        print(f'Made "{SIGN_NAME}" in your login keychain (signs Desk Deck Helper on this Mac only; delete it any')
        print("time in Keychain Access). Run `desk-deck helper` now, then allow Accessibility one last time.")
    else:
        print(f'"{SIGN_NAME}" is already in your keychain.')


def status() -> None:
    cfg = Config()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg.port}/admin/api/status", timeout=2) as r:
            s = json.loads(r.read())
        print(f"Running on port {cfg.port}. Phones paired: {len(s['devices'])}. Hooks: {'on' if s['hooks'] else 'off'}.")
        for p in s["problems"]:
            print(f"  config problem: {p}")
    except OSError:
        print(f"Not running (nothing answers on port {cfg.port}). Hooks: {'on' if claude.hooks_installed() else 'off'}.")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    actions = {"run": run, "install": install, "uninstall": uninstall, "status": status, "on": on, "off": off, "helper": helper,
               "cert": cert, "update": update}
    if cmd not in actions:
        print(__doc__)
        sys.exit(2)
    actions[cmd]()
