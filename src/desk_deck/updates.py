"""Update check and one-click update.

Check: asks GitHub for the repo's latest release (one HTTPS request, no account, nothing about this Mac besides the
request itself) and compares its version with this one. Automatic checks run at most once a day and can be switched
off in Desk Deck Helper > Settings; "Check Now" asks right away.

Update: runs `desk-deck update` (git pull, uv sync, rebuild the helper, restart Desk Deck) as its own process, so it
keeps going while Desk Deck restarts. It only starts when the copy is a clean git checkout of a branch that tracks the
public repo; anything else (local edits, another branch) is left alone and Settings says how to update by hand.
State lives in updates.json; the last update's outcome in update-result.json; its output in update.log.
"""
import json
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import __version__
from .config import home

REPO = Path(__file__).resolve().parents[2]          # the git checkout Desk Deck runs from
DAY = 86400
RETRY = 3600
BLOCK_CACHE = 60.0
_spawn = subprocess.Popen                            # tests swap this out


def repo_slug() -> str:
    """owner/name of the GitHub repo, from pyproject.toml's [project.urls]."""
    try:
        from importlib.metadata import metadata
        for entry in metadata("desk-deck").get_all("Project-URL") or []:
            m = re.search(r"github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/|$)", entry.partition(",")[2].strip())
            if m and m.group(1) != "OWNER":
                return f"{m.group(1)}/{m.group(2)}"
    except Exception:
        pass
    return ""


def version_tuple(v: str) -> tuple[int, ...]:
    m = re.match(r"^v?(\d+(?:\.\d+)*)", str(v or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def newer(latest: str, current: str) -> bool:
    a, b = version_tuple(latest), version_tuple(current)
    n = max(len(a), len(b))
    return bool(a) and a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def fetch_latest(slug: str) -> dict:
    """The latest release: {"version", "url"}. Raises on any network or format problem."""
    req = urllib.request.Request(f"https://api.github.com/repos/{slug}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "Desk-Deck-update-check"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read(256 * 1024))
    tag = str(d.get("tag_name") or "")
    if not version_tuple(tag):
        raise ValueError("the latest release has no version number")
    url = str(d.get("html_url") or "")
    return {"version": tag.lstrip("v"), "url": url if url.startswith("https://github.com/") else ""}


def _git(*args) -> subprocess.CompletedProcess:
    import os
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, timeout=15,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def upstream_remote() -> str:
    """The remote the checked-out branch pulls from ("" when none)."""
    branch = _git("symbolic-ref", "--short", "HEAD").stdout.strip()
    return _git("config", f"branch.{branch}.remote").stdout.strip() if branch else ""


def blocker(slug: str | None = None) -> str:
    """Why a one-click update can't run here ("" when it can)."""
    slug = repo_slug() if slug is None else slug
    if not (REPO / ".git").exists():
        return "This copy isn't a git checkout. Download the latest version and run ./install.sh again."
    try:
        if _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").returncode != 0:
            return "This copy is on a branch that doesn't follow GitHub. Update it with git yourself."
        url = _git("remote", "get-url", upstream_remote()).stdout.strip().lower()
        if slug and f"github.com/{slug.lower()}" not in url.replace("github.com:", "github.com/"):
            return f"This copy doesn't come from github.com/{slug}. Update it with git yourself."
        if _git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            return "This copy has local changes. Commit or undo them, then update again."
    except (OSError, subprocess.SubprocessError):
        return "git isn't working here, so Desk Deck can't update itself."
    return ""


class Updates:
    def __init__(self, path: Path | None = None, fetch=None, slug: str | None = None):
        self.path = path or home() / "updates.json"
        self.result_path = self.path.with_name("update-result.json")
        self.log_path = self.path.with_name("update.log")
        self.fetch = fetch or fetch_latest
        self.slug = repo_slug() if slug is None else slug
        self._lock = threading.Lock()
        self._checking = False
        self._proc: subprocess.Popen | None = None
        self._block = ("", 0.0)
        self.data = {"auto": True, "checked": 0.0, "latest": "", "url": "", "error": ""}
        try:
            raw = json.loads(self.path.read_text())
            if isinstance(raw, dict):
                self.data.update({k: raw[k] for k in self.data if k in raw})
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)
        except OSError:
            pass

    def _blocked(self) -> str:
        msg, at = self._block
        if time.time() - at > BLOCK_CACHE:
            msg = blocker(self.slug)
            self._block = (msg, time.time())
        return msg

    def status(self) -> dict:
        d = self.data
        try:
            result = json.loads(self.result_path.read_text())
            result = result if isinstance(result, dict) else None
        except (OSError, ValueError):
            result = None
        latest = d["latest"]
        available = newer(latest, __version__)
        return {"current": __version__, "latest": latest, "available": available, "url": d["url"],
                "checked": d["checked"], "auto": bool(d["auto"]), "error": d["error"], "checking": self._checking,
                "running": bool(self._proc and self._proc.poll() is None),
                "blocked": self._blocked() if available else "", "result": result}

    def check(self) -> dict:
        """Ask GitHub now. A failure keeps the last good answer and says what went wrong."""
        with self._lock:
            if self._checking:
                return self.status()
            self._checking = True
        try:
            if not self.slug:
                raise ValueError("no GitHub repo in pyproject.toml")
            got = self.fetch(self.slug)
            self.data.update(latest=got["version"], url=got.get("url", ""), error="")
            self.data["checked"] = time.time()
        except Exception as e:                                  # offline, rate limited, GitHub changed...
            self.data["error"] = "Couldn't reach GitHub." if isinstance(e, OSError) else f"Couldn't check: {e}"[:200]
            self.data["checked"] = time.time() - DAY + RETRY    # the daily check tries again in an hour
        finally:
            self._checking = False
            self._save()
        return self.status()

    def maybe_check(self) -> bool:
        """The daily automatic check, in the background. True when one was started."""
        if not self.data["auto"] or self._checking or time.time() - self.data["checked"] < DAY:
            return False
        threading.Thread(target=self.check, daemon=True, name="update-check").start()
        return True

    def set_auto(self, on: bool) -> dict:
        self.data["auto"] = bool(on)
        self._save()
        return self.status()

    def install(self) -> str:
        """Start the update to the latest release in its own process (it survives Desk Deck's restart).
        Returns why not, or "". One at a time: a double click can't start two."""
        with self._lock:
            s = self.status()
            if s["running"]:
                return "An update is already running."
            if not s["available"]:
                return "Desk Deck is up to date."
            self._block = ("", 0.0)
            why = self._blocked()
            if why:
                return why
            try:
                self.result_path.unlink(missing_ok=True)
                with open(self.log_path, "w") as log:
                    self._proc = _spawn([sys.executable, "-m", "desk_deck", "update", "--from-app", "--to",
                                         self.data["latest"]], cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                return f"Couldn't start the update: {e}"
            return ""


def find_uv() -> str:
    """uv, also where its own installer and Homebrew put it (the login item's PATH is short)."""
    import os
    import shutil
    extra = [Path.home() / ".local/bin", Path.home() / ".cargo/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    return shutil.which("uv", path=os.pathsep.join([os.environ.get("PATH", "")] + [str(d) for d in extra])) or ""


def write_result(ok: bool, message: str, version: str = "") -> None:
    """The last update's outcome, for Settings (written by `desk-deck update`)."""
    p = home() / "update-result.json"
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ok": ok, "message": message[:300], "version": version, "at": time.time()}))
        tmp.replace(p)
    except OSError:
        pass


def checkout_version() -> str:
    """The version in the checkout's files right now (after a pull it can be newer than the running code)."""
    try:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', (REPO / "src/desk_deck/__init__.py").read_text())
        return m.group(1) if m else ""
    except OSError:
        return ""
