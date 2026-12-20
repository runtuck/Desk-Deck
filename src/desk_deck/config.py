"""Paths, the button config file and the paired-device store.

Everything lives in ~/Library/Application Support/DeskDeck (override with DESK_DECK_HOME for tests):
  config.json  the buttons, the port. Edited in Desk Deck Helper > Settings or by hand; reloaded when it changes.
  state.json   paired phones (token hashes only). Written by the server.
"""
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

PORT_DEFAULT = 8770
BUTTON_TYPES = ("app", "url", "shortcut")

DEFAULT_CONFIG = {
    "port": PORT_DEFAULT,
    "buttons": [
        {"label": "Teams", "type": "app", "app": "Microsoft Teams", "badge": True},
        {"label": "Outlook", "type": "app", "app": "Microsoft Outlook", "badge": True},
        {"label": "Claude", "type": "app", "app": "Claude"},
        {"label": "Safari", "type": "app", "app": "Safari"},
        {"label": "Finder", "type": "app", "app": "Finder"},
        {"label": "Settings", "type": "app", "app": "System Settings"},
    ],
}


def home() -> Path:
    p = Path(os.environ.get("DESK_DECK_HOME") or Path.home() / "Library" / "Application Support" / "DeskDeck")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def clean_buttons(raw) -> tuple[list[dict], list[str]]:
    """Validated buttons plus a list of problems (shown in Desk Deck Helper's Settings window). Bad entries are skipped, not fatal.
    Ids come from what a button does, not its position, so reordering config.json never makes a stale phone press
    (or show the icon of) a different button."""
    out, problems, seen = [], [], set()
    for i, b in enumerate(raw if isinstance(raw, list) else []):
        where = f"button {i + 1}"
        if not isinstance(b, dict):
            problems.append(f"{where}: not an object")
            continue
        kind = b.get("type")
        if kind not in BUTTON_TYPES:
            problems.append(f"{where}: type must be one of {', '.join(BUTTON_TYPES)}")
            continue
        target = str(b.get({"app": "app", "url": "url", "shortcut": "shortcut"}[kind]) or "").strip()
        if not target:
            problems.append(f"{where}: missing \"{kind}\"")
            continue
        if kind == "url" and not target.lower().startswith(("https://", "http://")):
            problems.append(f"{where}: url must start with https:// or http://")
            continue
        label = str(b.get("label") or target)[:24]
        bid = "b" + hashlib.sha256(f"{kind}\n{target}\n{label}".encode()).hexdigest()[:10]
        while bid in seen:
            bid += "x"
        seen.add(bid)
        out.append({"id": bid, "label": label, "type": kind, "target": target,
                    "badge": bool(b.get("badge")) and kind == "app"})
    return out, problems


class Config:
    """The config file, re-read when its modification time changes."""

    def __init__(self):
        self.path = home() / "config.json"
        if not self.path.exists():
            _write_json(self.path, DEFAULT_CONFIG)
        self._mtime = None
        self.port = PORT_DEFAULT
        self.home_router = ""
        self.buttons: list[dict] = []
        self.problems: list[str] = []
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        """Re-read config.json when it changed. A broken file keeps the last good settings and shows the problem."""
        try:
            m = self.path.stat().st_mtime
        except OSError:
            return
        if m == self._mtime:
            return
        self._mtime = m
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the file must be one JSON object { ... }")
            port = int(data.get("port") or PORT_DEFAULT)
            if not 1024 <= port <= 65535:
                raise ValueError(f"port {port} is out of range")
            router = str(data.get("home_router") or "").lower()
        except (OSError, ValueError, TypeError) as e:
            self.problems = [f"config.json could not be used (still running the last good version): {e}"]
            return
        self.port, self.home_router = port, router
        self.buttons, self.problems = clean_buttons(data.get("buttons"))

    def set_home_router(self, mac_addr: str) -> None:
        """Remember this network's router as home. Keeps everything else in the file as it is."""
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["home_router"] = mac_addr.lower()
        _write_json(self.path, data)
        self._mtime = None
        self.reload_if_changed()

    MAX_BUTTONS = 30

    def raw_buttons(self) -> list:
        """The buttons as written in config.json, for the editor in Desk Deck Helper's Settings."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        raw = data.get("buttons") if isinstance(data, dict) else None
        return raw if isinstance(raw, list) else []

    def save_buttons(self, raw) -> list[str]:
        """Replace the buttons from the editor. Every entry must be valid (the same rules as the file); nothing is
        written if any is not. Other settings in the file stay as they are. Returns the problems, empty when saved."""
        if not isinstance(raw, list):
            return ["buttons must be a list"]
        if len(raw) > self.MAX_BUTTONS:
            return [f"at most {self.MAX_BUTTONS} buttons"]
        keep = []
        for b in raw:
            if not isinstance(b, dict):
                return ["each button must be an object"]
            kind = b.get("type")
            entry = {"label": str(b.get("label") or "").strip()[:24], "type": kind}
            if kind in BUTTON_TYPES:
                entry[kind] = str(b.get(kind) or "").strip()[:500]
            if kind == "app" and b.get("badge"):
                entry["badge"] = True
            if not entry["label"]:
                entry.pop("label")
            keep.append(entry)
        _, problems = clean_buttons(keep)
        if problems:
            return problems
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data["buttons"] = keep
        _write_json(self.path, data)
        self._mtime = None
        self.reload_if_changed()
        return []

    def button(self, button_id: str) -> dict | None:
        self.reload_if_changed()
        return next((b for b in self.buttons if b["id"] == button_id), None)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Devices:
    """Paired phones. Only token hashes are stored. A pairing code is 6 digits, works once, for 10 minutes."""
    CODE_TTL = 600
    MAX_FAILS = 5          # wrong codes per client per CODE_TTL before it is locked out
    MAX_TOTAL_FAILS = 20   # wrong codes from anyone before the live code is thrown away
    SEEN_SAVE = 3600       # how stale the saved "last seen" may get before a phone's visit writes it again

    def __init__(self):
        self.path = home() / "state.json"
        self._lock = threading.Lock()
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("devices", [])
        self.code: tuple[str, float] | None = None
        self.fails: dict[str, list[float]] = {}
        self.total_fails = 0
        self._seen_saved: dict[str, float] = {}

    def _save(self) -> None:
        _write_json(self.path, self.data)
        os.chmod(self.path, 0o600)

    def new_code(self) -> str:
        code = f"{secrets.randbelow(10**6):06d}"
        self.code = (code, time.time() + self.CODE_TTL)
        self.total_fails = 0
        return code

    def current_code(self) -> str | None:
        if self.code and time.time() < self.code[1]:
            return self.code[0]
        return None

    def claim(self, code: str, client: str, name: str) -> str | None:
        """Exchange a pairing code for a device token. None when wrong, expired or rate limited."""
        now = time.time()
        with self._lock:
            recent = [t for t in self.fails.get(client, []) if now - t < self.CODE_TTL]
            self.fails[client] = recent
            if len(recent) >= self.MAX_FAILS:
                return None
            live = self.current_code()
            if not live or not secrets.compare_digest(str(code).strip(), live):
                recent.append(now)
                self.total_fails += 1
                if self.total_fails >= self.MAX_TOTAL_FAILS:
                    self.code = None              # someone is guessing from many addresses: make a new code
                return None
            self.code = None                      # one use only
            token = secrets.token_urlsafe(32)
            self.data["devices"].append({"id": secrets.token_hex(4), "name": name[:40] or "Phone", "hash": _hash(token),
                                         "created": now, "last_seen": now})
            self._save()
            return token

    def check(self, token: str | None) -> dict | None:
        if not token:
            return None
        h = _hash(token)
        for d in self.data["devices"]:
            if secrets.compare_digest(d["hash"], h):
                now = d["last_seen"] = time.time()
                if now - self._seen_saved.get(d["id"], 0) > self.SEEN_SAVE:   # kept across restarts, written hourly
                    self._seen_saved[d["id"]] = now
                    with self._lock:
                        self._save()
                return d
        return None

    def remove(self, device_id: str) -> bool:
        with self._lock:
            before = len(self.data["devices"])
            self.data["devices"] = [d for d in self.data["devices"] if d["id"] != device_id]
            if len(self.data["devices"]) != before:
                self._save()
                return True
        return False

    def public(self) -> list[dict]:
        return [{"id": d["id"], "name": d["name"], "created": d["created"], "last_seen": d["last_seen"]} for d in self.data["devices"]]
