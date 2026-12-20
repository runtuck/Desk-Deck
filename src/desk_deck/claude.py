"""Claude Code sessions: every open session, what it is doing, and whether it finished while you were away.

Four sources, merged by Claude Code's session id:
  ~/.claude/sessions/<pid>.json  Claude Code's own live file per running session: title, busy / idle, app or terminal.
                                 It shows every open session at once, including ones started before Desk Deck.
  the Claude app's records       One file per Code-tab session (claude-code-sessions/*/*/local_*.json): title, folder,
                                 turn open or not, last opened. Covers sessions whose process has exited between
                                 turns, such as chats started from a Project.
  hooks (POSTed to 127.0.0.1)    UserPromptSubmit -> working, Stop -> finished (+ Claude's last line),
                                 StopFailure -> finished on an API error (Stop doesn't fire then),
                                 Notification -> needs you, SessionEnd -> gone.
  the app's claude.ai cache       Cloud sessions (Projects, claude.ai Code) as the app last saw them: see projects.py.
The hook command is a single curl with a 2 second limit that always exits 0, so a stopped Desk Deck never slows or
blocks Claude. Nothing here can approve, start or stop a session: the phone only watches and switches windows.

States shown on the phone: waiting (needs you) > unread (finished, not looked at yet) > working > idle.
"""
import json
import re
import os
import shutil
import threading
import time
from pathlib import Path

from . import mac
from .projects import CloudCache, PROJECT_TITLE, cache_root as projects_cache_root

MARK = "# desk-deck"
EVENTS = ("UserPromptSubmit", "Stop", "StopFailure", "Notification", "SessionEnd")
STALE = 12 * 3600          # a hook-only session (no live file) with no news for this long is dropped
TAIL = 96 * 1024
SCAN_EVERY = 1.0
PROJECT_ID = re.compile(r"chan_\w{6,120}")                     # same rule the app uses for project links
CLOUD_SESSION_ID = re.compile(r"session_[A-Za-z0-9]{8,64}")
APP_SESSION_ID = re.compile(r"local_[A-Za-z0-9-]{1,64}")     # the Claude app's session ids (same rule the app uses)
IDLE_SHOW = 30 * 60        # an idle session drops off the phone after this long with no activity
THREAD_RETRY = 30.0         # a Project thread whose transcript doesn't name its Project yet: look again after this
VIEW_FOR = 15.0            # Desk Deck Helper re-reports what is on screen every 10 s; older reports no longer count
CLOUD_EVERY = 3.0          # how often the app's claude.ai cache is looked at
WORKER_GRACE = 60.0        # a cloud session marked running with an idle worker this long has finished
ORDER = {"waiting": 0, "unread": 1, "working": 2, "idle": 3}
FIELDS = ("id", "title", "project", "prompt", "message", "state", "where", "alert", "updated")


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def _moved_since(path, ts: float) -> bool:
    """True when the session's transcript was written after ts (+1s): Claude is running again."""
    try:
        return bool(path) and Path(path).stat().st_mtime > ts + 1
    except OSError:
        return False


def _project(cwd) -> str:
    """The project folder's name, or "" for the home folder (where desktop sessions start, so it says nothing)."""
    if not cwd:
        return ""
    p = Path(str(cwd))
    return "" if p == Path.home() or p == Path("/") else p.name


def _clean(text, n: int) -> str:
    return " ".join(str(text or "").split())[:n]


class Sessions:
    def __init__(self, seen_path: Path | None = None):
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}
        self._seen_path = seen_path                    # cloud sessions you have read: kept across restarts
        self._read_marks: dict[str, float] = {}
        if seen_path:
            try:
                raw = json.loads(seen_path.read_text())
                cut = time.time() - 3 * 86400
                self._read_marks = {k: float(v) for k, v in raw.items() if isinstance(v, (int, float)) and v > cut}
            except (OSError, ValueError, AttributeError):
                pass
        self.seq = 0          # bumps on every change; an alert number above what the phone has seen makes it chime
        self._scanned = 0.0
        self._rec_cache: dict[str, tuple] = {}       # app session file -> (mtime, the fields we use)
        self._threads: dict[str, tuple] = {}         # local Project thread id -> (channel, name, when looked)
        self._cloud = CloudCache()
        self._focus = FocusLog()
        self._cloud_at = 0.0
        self._cloud_last: dict[str, dict] = {}
        self._booted = False                         # the first scan is done: later first sights are news
        self._view: set[str] = set()                 # project channels / cloud session ids on screen (Helper)
        self._view_at = 0.0
        self.page_reports = 0                        # Helper reports that carried a page address, since start

    # ---------- state changes (caller holds the lock) ----------
    def _new(self, sid: str) -> dict:
        return self.items.setdefault(sid, {"id": sid, "title": "", "project": "session", "prompt": "", "message": "",
                                           "state": "idle", "where": "terminal", "alert": 0, "updated": time.time()})

    def _alert(self, s: dict) -> None:
        self.seq += 1
        s["alert"] = self.seq

    def health(self) -> list[dict]:
        """What Desk Deck can see on this Mac, for Settings and bug reports. state: ok / warn (found, but something
        looks off: often a Claude update changed a file Desk Deck reads) / off (not there, e.g. app not installed)."""
        def row(name, state, detail):
            return {"name": name, "state": state, "detail": detail}
        self.scan()           # the phone may not have asked lately: look now, so this shows what is there
        out = []
        out.append(row("Claude Code sessions", "ok" if (claude_home() / "sessions").is_dir() else "off",
                       "Reads ~/.claude/sessions" if (claude_home() / "sessions").is_dir()
                       else "No ~/.claude/sessions folder: Claude Code not used on this Mac yet"))
        out.append(row("Claude Code hooks", "ok" if hooks_installed() else "warn",
                       "Installed" if hooks_installed() else "Not installed: run desk-deck install"))
        app_dir = app_sessions_root()
        out.append(row("Claude app sessions", "ok" if app_dir.is_dir() else "off",
                       "Reads the Claude app's session list" if app_dir.is_dir() else "Claude desktop app not found"))
        cache = projects_cache_root()
        if not cache.is_dir():
            out.append(row("Project chats", "off", "No Claude app cache: app not installed or not signed in"))
        elif self._cloud.failed and not self._cloud.decoded:
            out.append(row("Project chats", "warn", "Can't read the Claude app's cache: a Claude update may have changed it"))
        elif self._cloud_last:
            n = len(self._cloud_last)
            out.append(row("Project chats", "ok", f"Reads the Claude app's cache: {n} recent chat{'' if n == 1 else 's'}"))
        elif self._cloud.decoded:
            out.append(row("Project chats", "ok", "Reads the Claude app's cache"))
        else:
            out.append(row("Project chats", "ok", "Nothing recent to show"))
        log = app_log_path()
        if not log.is_file():
            out.append(row("Seen in the Claude app", "off", "No Claude app log found"))
        elif self._focus.seen_line:
            out.append(row("Seen in the Claude app", "ok", "Reads the Claude app's log"))
        elif self.page_reports:
            out.append(row("Seen in the Claude app", "ok", "Desk Deck Helper reports which chat is on screen"))
        else:
            # Claude apps since mid-December 2026 no longer log which chat is on screen. Desk Deck Helper's report of
            # the window in front covers it, so this is not a fault: the row below says when the Helper isn't reporting.
            out.append(row("Seen in the Claude app", "off", "Comes from Desk Deck Helper once Claude is in front"))
        out.append(row("Project pages on screen", "ok" if self.page_reports else "warn",
                       "Desk Deck Helper reports which page Claude shows" if self.page_reports else
                       "No reports yet: Desk Deck Helper needs Accessibility, and Claude must be in front once"))
        return out

    def _mark_read(self, s: dict) -> None:
        """A cloud session counts as read up to now, also after Desk Deck restarts. (Caller holds the lock.)"""
        s["opened_at"] = self._read_marks[s["id"]] = time.time() + 1
        if self._seen_path:
            try:
                tmp = self._seen_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._read_marks))
                tmp.replace(self._seen_path)
            except OSError:
                pass

    def _on_screen(self, s: dict) -> bool:
        """Desk Deck Helper's report of the window in front decides once it reports at all. The app's focus log only
        changes when you pick another chat in the main window: it keeps naming that chat while you work in a Project
        window or another app, so it is the fallback when the Helper isn't reporting."""
        f = self._focus.focused
        if f and not self.page_reports and (s.get("host_session") == f or s["id"] == f):
            return True
        return bool(self._view and time.time() - self._view_at < VIEW_FOR
                    and (s["id"] in self._view or s.get("channel") in self._view or s.get("host_session") in self._view))

    def _group(self, s: dict) -> list[dict]:
        """A Project's coordinator chat and every task it started: one row on the phone, read or cleared together."""
        ch = s.get("channel", "")
        if not ch:
            return [s]
        return [v for v in self.items.values() if v.get("channel") == ch]

    @staticmethod
    def _finished_unseen(r: dict | None, now: float) -> bool:
        """An app record whose last turn ended recently and was never opened since: a session that started and
        finished on its own (scheduled task, started by a Project or another session) before Desk Deck saw it."""
        return bool(r and not r["turn"] and r.get("edge") and r["edge"] > (r["focused"] or 0) + 1
                    and now - r["edge"] < IDLE_SHOW)

    def _first_unread(self, s: dict, r: dict) -> None:
        if self._booted:
            self._set(s, "unread")                      # new since Desk Deck started: chime
        else:
            s.update(state="unread", updated=r["edge"])  # was there before Desk Deck looked: flag, no chime
            self.seq += 1

    def _set(self, s: dict, state: str, message: str | None = None) -> None:
        if message is not None:
            s["message"] = message
        if state in ("waiting", "unread") and self._on_screen(s):
            s["seen_live"] = s.get("live")                     # you are looking at it: no chime, no flag
            if s.get("from_cloud"):
                self._mark_read(s)
            state = "idle"
        if state != s["state"]:
            if state in ("waiting", "unread"):
                self._alert(s)
            s["state"] = state
            s["updated"] = time.time()
            s.pop("hidden", None)              # news brings a cleared session back
        self.seq += 1

    # ---------- hooks ----------
    def handle(self, payload: dict, entry: str = "", term: str = "", host_session: str = "") -> None:
        sid = str(payload.get("session_id") or "")[:64]
        event = payload.get("hook_event_name")
        if not sid or event not in EVENTS:
            return
        if event == "Notification" and not needs_you(payload):
            return            # idle reminders, auth notices...: not a reason to call you over
        self._focus.read()    # which session is on screen right now
        with self._lock:
            if event == "SessionEnd":
                if self.items.pop(sid, None) is not None:
                    self.seq += 1
                return
            s = self._new(sid)
            name = _project(payload.get("cwd"))
            if name:
                s["project"] = name
            s["where"] = "desktop" if entry == "claude-desktop" else "terminal"
            if term:
                s["term"] = term[:40]
            if host_session:
                s["host_session"] = host_session[:80]
            tp = payload.get("transcript_path")
            if isinstance(tp, str) and tp.endswith(".jsonl"):
                s["transcript"] = tp
            if event == "UserPromptSubmit":
                s["prompt"] = _clean(payload.get("prompt"), 140)
                self._set(s, "working", "")
            elif event == "Stop":
                self._set(s, "unread", _clean(last_reply(payload), 220))
            elif event == "StopFailure":                     # the turn ended on an API error: Stop never comes
                err = payload.get("error")
                err = err.get("message") if isinstance(err, dict) else err
                self._set(s, "unread", _clean(f"Stopped on an error: {err}" if err else "Stopped on an error", 220))
            elif event == "Notification":
                self._set(s, "waiting", _clean(payload.get("message") or "Needs your input", 200))
                s["waiting_at"] = time.time()

    # ---------- Claude Code's live session files ----------
    def scan(self, root: Path | None = None) -> None:
        now = time.time()
        if root is None and now - self._scanned < SCAN_EVERY:
            return
        self._scanned = now
        root = root or claude_home() / "sessions"
        live: dict[str, dict] = {}
        try:
            files = list(root.glob("*.json"))
        except OSError:
            files = []
        for f in files:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("sessionId") and _alive(d.get("pid")):
                live[str(d["sessionId"])[:64]] = d
        recs = self._app_records(now)
        if root is not None or now - self._cloud_at >= CLOUD_EVERY:
            self._cloud_at = now
            self._cloud_last = self._cloud.read(now)
        cloud = self._cloud_last
        focused = self._focus.read()
        with self._lock:
            for sid, d in live.items():
                fresh = sid not in self.items
                s = self._new(sid)
                s["from_file"] = True
                s["title"] = _clean(d.get("name"), 60)
                name = _project(d.get("cwd"))
                if name and s["project"] == "session":
                    s["project"] = name
                s["where"] = "desktop" if d.get("entrypoint") == "claude-desktop" else "terminal"
                if isinstance(d.get("hostSessionId"), str):
                    s["host_session"] = d["hostSessionId"][:80]
                status = str(d.get("status") or "")
                prev = s.get("live")
                s["live"] = status
                if status != prev:
                    s.pop("seen_live", None)                              # a new status is news again
                if prev is None and isinstance(d.get("statusUpdatedAt"), (int, float)):
                    s["updated"] = min(time.time(), d["statusUpdatedAt"] / 1000)     # "idle · 3h", not "now"
                if status == "busy":
                    if prev not in (None, "busy") or s["state"] == "idle":
                        self._set(s, "working")                          # a new turn started
                    elif s["state"] == "waiting" and _moved_since(s.get("transcript"), s.get("waiting_at", now)):
                        self._set(s, "working")                          # you answered; Claude carried on
                elif status == "idle":
                    if prev == "busy" and s["state"] in ("working", "waiting"):
                        self._set(s, "unread", s["message"] or None)     # finished while we watched
                    elif prev is None and s["state"] == "working":
                        self._set(s, "idle")
                    elif fresh and self._finished_unseen(recs.get(sid), now):
                        self._first_unread(s, recs[sid])
                elif status and s.get("seen_live") != status:             # any other status: it is asking you something
                    self._set(s, "waiting", s["message"] or "Needs your input")
                if sid in recs:
                    s["turn"] = bool(recs[sid]["turn"])                  # kept for when its process exits
            for sid, r in recs.items():
                if sid in live:
                    continue
                fresh = sid not in self.items
                s = self._new(sid)
                s.pop("from_file", None)                                 # its process exited: the app record takes over
                s.pop("live", None)
                s["from_app"] = True
                s["where"] = "desktop"
                s["host_session"] = r["host"]
                if r["title"]:
                    s["title"] = r["title"]
                if r["project"]:
                    s["project"] = r["project"]
                prev = s.get("turn")
                s["turn"] = r["turn"]
                if fresh:
                    s["updated"] = min(now, r["active"] or now)
                if r["turn"]:
                    if s["state"] in ("idle", "unread"):
                        self._set(s, "working")                          # a turn is running
                    elif s["state"] == "waiting" and _moved_since(s.get("transcript"), s.get("waiting_at", now)):
                        self._set(s, "working")
                elif prev and s["state"] in ("working", "waiting"):
                    self._set(s, "unread", s["message"] or None)         # the turn ended while we watched
                elif prev is None and s["state"] == "working":
                    self._set(s, "idle")
                elif fresh and self._finished_unseen(r, now):
                    self._first_unread(s, r)
            for sid, s in self.items.items():
                r = recs.get(sid)
                if not r:
                    continue
                if r["active"]:
                    s["active"] = r["active"]
                if s["state"] == "unread" and r["focused"] and r["focused"] > s["updated"] + 1:
                    self._set(s, "idle")                                 # you opened it in the Claude app since
            for sid, r in recs.items():
                s = self.items.get(sid)
                if not s or not r.get("thread") or s.get("channel"):
                    continue
                ch, name, at = self._threads.get(sid, ("", "", 0.0))
                if not ch and now - at > THREAD_RETRY:
                    ch, name = thread_project(sid)
                    self._threads[sid] = (ch, name, now)
                if ch:
                    s["channel"], s["project_name"] = ch, name           # one row with its Project on the phone
            self._merge_cloud(cloud, now)
            for s in self.items.values():
                if (s.get("host_session") or s["id"] == focused) and self._on_screen(s):
                    self._seen(s)                                # it is on screen in the Claude app right now
            for sid in [k for k, v in self.items.items() if v.get("from_file") and k not in live]:
                del self.items[sid]                                      # the session was closed
                self.seq += 1
            for sid in [k for k, v in self.items.items() if v.get("from_app") and not v.get("from_file") and k not in recs]:
                del self.items[sid]                                      # archived, or nothing for half a day
                self.seq += 1
            for sid in [k for k, v in self.items.items() if not v.get("from_file") and not v.get("from_app")
                        and time.time() - v["updated"] > STALE]:
                del self.items[sid]
            self._booted = True

    def _merge_cloud(self, cloud: dict[str, dict], now: float) -> None:
        """Cloud sessions take the app's own status: working, needs you, idle. Unread is the app's flag, or a turn we
        watched finish: the app clears its own flag when the project's window is open, even if you never looked, so
        a finish Desk Deck saw stays unread until you open, clear or look at it (see _seen)."""
        for sid, c in cloud.items():
            fresh = sid not in self.items
            s = self._new(sid)
            if fresh and sid in self._read_marks:
                s["opened_at"] = self._read_marks[sid]
            s["from_cloud"] = True
            s["where"] = "cloud"
            s["channel"], s["window"] = c.get("channel", ""), c.get("window", "")
            m = PROJECT_TITLE.match(c["title"])
            s["coordinator"] = bool(m)
            s["title"] = m.group(1) if m else c["title"]        # a project's own coordinator chat: show the project
            s["project"] = "project" if m else (c["project"] or "cloud")
            was_busy = s.get("cloud_busy", False) and not fresh
            s["cloud_busy"] = (c["status"] == "running" or c["bucket"] == "working") and not \
                (c.get("worker") == "idle" and now - c["updated"] > WORKER_GRACE)   # finished; the app never saved it
            if s["cloud_busy"]:
                s["busy_updated"] = c["updated"]
            elif was_busy:
                # finished while we watched. The app can save the finish long after it happened (often only when you
                # open the Project), so use the finish time it saved, not when we noticed: a Project you opened in the
                # meantime stays read. Only when the record kept its running-time stamp is "now" the best guess.
                done = c["updated"] if c["updated"] > s.get("busy_updated", 0) else now
                s["finished_at"] = done
            seen_after = s.get("opened_at", 0)
            if s["cloud_busy"]:
                state, msg = "working", c["summary"]
            elif c["bucket"] in ("blocked", "needs_input", "needs_action", "waiting") and c["updated"] > s.get("opened_at", 0):
                state, msg = "waiting", c["needs"] or c["summary"] or "Needs your input"
            elif ((c["unread"] or c["bucket"] == "review_ready") and c["updated"] > seen_after) or \
                    s.get("finished_at", 0) > seen_after:
                state, msg = "unread", c["summary"]
            else:
                state, msg = "idle", c["summary"]
            if fresh:                                  # first sight: no chime for what happened before Desk Deck looked
                s.update(state=state, message=msg, updated=min(now, c["updated"] or now))
                self.seq += 1
            elif state != s["state"] or msg != s["message"]:
                self._set(s, state, msg)
            s["active"] = c["updated"]
        for sid in [k for k, v in self.items.items() if v.get("from_cloud") and k not in cloud]:
            del self.items[sid]                        # archived, or nothing for half a day
            self.seq += 1

    def _app_records(self, now: float) -> dict[str, dict]:
        """The Claude app's unarchived Code-tab sessions touched in the last STALE seconds, keyed by Claude Code's
        session id. Only files that changed since the last look are read again."""
        root = app_sessions_root()
        try:
            files = list(root.glob("*/*/local_*.json")) if root.is_dir() else []
        except OSError:
            files = []
        out: dict[str, dict] = {}
        seen = set()
        for f in files:
            key = str(f)
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if now - mtime > STALE:
                continue
            seen.add(key)
            hit = self._rec_cache.get(key)
            if hit and hit[0] == mtime:
                r = hit[1]
            else:
                r = _read_app_record(f)
                self._rec_cache[key] = (mtime, r)
            if r:
                out[r["cli"]] = r
        for key in [k for k in self._rec_cache if k not in seen]:
            del self._rec_cache[key]
        return out

    # ---------- what the phone sees and does ----------
    def public(self) -> list[dict]:
        self.scan()
        with self._lock:
            now = time.time()
            shown = [v for v in self.items.values() if not v.get("hidden")
                     and not (v["state"] == "idle" and now - max(v["updated"], v.get("active") or 0) > IDLE_SHOW)]
            rows, projects = [], {}
            for v in shown:
                ch = v.get("channel", "")
                if ch:
                    projects.setdefault(ch, []).append(v)
                else:
                    rows.append({k: v.get(k) for k in FIELDS})
            rows += [self._project_row(ch, members) for ch, members in projects.items()]
        return sorted(rows, key=lambda s: (ORDER.get(s["state"], 9), -(s["updated"] or 0)))

    def _project_row(self, ch: str, members: list[dict]) -> dict:
        """One row per Project, named after it and showing its newest news (most urgent on a tie): a task that
        needs you or finished shows its own title on the second line. Opening or clearing the row covers the whole Project."""
        lead = next((v for v in self.items.values()
                     if v.get("from_cloud") and v.get("channel") == ch and v.get("coordinator")), None)
        # the newest news wins: a chat you just messaged shows working even if an older task still needs you
        top = min(members, key=lambda v: (v["state"] == "idle", -int(v["updated"] or 0), ORDER.get(v["state"], 9)))
        row = {k: top.get(k) for k in FIELDS}
        if lead:
            row["id"], row["title"] = lead["id"], lead["title"]
        else:
            row["title"] = next((v["project_name"] for v in members if v.get("project_name")), "") or \
                (top["project"] if top.get("project") not in ("", "cloud", "project") else row["title"])
        row["project"] = "project"
        if top is not lead:                              # a task: say which one on the second line
            label = top["title"] or "Task on this Mac"
            row["prompt"] = label
            row["message"] = _clean(f'{label}: {top["message"]}' if top["message"] else label, 220)
        row["alert"] = max(v.get("alert") or 0 for v in members)
        return row

    def _seen(self, s: dict) -> bool:
        """On screen in the Claude app: a session that needed you or had an unread reply goes back to idle and is not
        raised again until something new happens. A working session stays working. (Caller holds the lock.)"""
        if s["state"] not in ("waiting", "unread"):
            return False
        s["seen_live"] = s.get("live")                         # its "asking you" status no longer counts as news
        if s.get("from_cloud"):
            self._mark_read(s)                   # the cache may still say unread / blocked
        busy = s.get("live") == "busy" or s.get("turn") or (s.get("from_cloud") and s.get("cloud_busy"))
        self._set(s, "working" if busy else "idle")
        return True

    def viewing(self, title: str, window: str = "", url: str = "") -> int:
        """Desk Deck Helper, every few seconds while Claude is in front: the focused window's title and the address of
        the page it shows. A Project (by its id in the address, or its own window titled with its name) counts as
        read with every task it started; a cloud session's own page counts for that session. Code-tab sessions come
        from the app's focus log instead (see FocusLog). The page title is ignored: it can lag behind the screen.
        An empty report (Claude went to the background) means nothing is on screen."""
        window, url = window.strip(), url.strip()
        if url:
            self.page_reports += 1
        with self._lock:
            keys: set[str] = set()
            m = PROJECT_ID.search(url)
            if m:
                keys.add(m.group(0))
            m = APP_SESSION_ID.search(url)
            if m:
                keys.add(m.group(0))                 # a Code-tab chat on screen in the main window
            m = CLOUD_SESSION_ID.search(url)
            if m and m.group(0) in self.items:
                s = self.items[m.group(0)]
                keys.add(s["channel"] if s.get("coordinator") and s.get("channel") else s["id"])
            if window and window != "Claude":
                keys |= {s.get("channel") or s["id"] for s in self.items.values()
                         if s.get("from_cloud") and s.get("window") == window and s["title"] == window}
            keys.discard("")
            self._view, self._view_at = keys, time.time()
            return sum(self._seen(s) for s in list(self.items.values())
                       if s.get("host_session") in keys or ((s.get("from_cloud") or s.get("channel"))
                                                            and (s["id"] in keys or s.get("channel") in keys)))

    def dismiss(self, sid: str) -> bool:
        """Clear a session from the phone: finished ones count as read; it comes back when something new happens."""
        with self._lock:
            s = self.items.get(sid)
            if not s:
                return False
            for g in self._group(s):
                if g["state"] == "unread" or (g["state"] == "waiting" and g.get("from_cloud")):
                    self._set(g, "idle")     # a Project row clears as a whole; the cache may still say blocked
                if g.get("from_cloud"):
                    self._mark_read(g)       # cleared here counts as read, whatever the cache says
                if g.get("from_file") or g.get("from_cloud") or g.get("from_app"):
                    g["hidden"] = True
                else:
                    del self.items[g["id"]]
            self.seq += 1
            return True

    def open(self, sid: str) -> bool:
        """Bring the session's window forward (the Claude app, its waiting list when it needs you, or the terminal)
        and count a finished session as read."""
        with self._lock:
            s = self.items.get(sid)
            if not s:
                return False
            where, state, term, host = s.get("where"), s["state"], s.get("term", ""), s.get("host_session", "")
            channel, window = s.get("channel", ""), s.get("window", "")
            for g in self._group(s):
                if g["state"] == "unread":
                    self._set(g, "idle")
                if where == "cloud":
                    self._mark_read(g)   # the cache still says unread until the app syncs
        if where == "cloud":
            # A project session opens its project (the coordinator chat), in the project's own window when it has one;
            # any other cloud session opens by its own id. The app's links always load in its main window.
            if PROJECT_ID.fullmatch(channel):
                url = f"claude://code/project/{channel}"
            elif CLOUD_SESSION_ID.fullmatch(sid):
                url = f"claude://code/{sid}"
            else:
                url = "claude://code/new"
            mac.open_in_window_or_url("Claude", window, url)
        elif where == "desktop":
            if APP_SESSION_ID.fullmatch(host):
                mac.open_url(f"claude://code/continue?session={host}")   # the Claude app's own link to one session
            elif state == "waiting":
                mac.open_url("claude://code/needs-input")
            mac.open_app("Claude")                                       # and bring it forward, even over full screen
        else:
            mac.open_app(mac.terminal_app(term))
        return True


def _ms(v):
    return v / 1000 if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _read_app_record(f: Path) -> dict | None:
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("isArchived"):
        return None
    host, cli = str(d.get("sessionId") or ""), str(d.get("cliSessionId") or "")[:64]
    if not cli or not APP_SESSION_ID.fullmatch(host):
        return None
    title = _clean(d.get("title"), 60)
    if title.startswith("Local session"):
        title = ""                         # the app's placeholder before a session is named; show the folder instead
    return {"cli": cli, "host": host, "title": title, "project": _project(d.get("cwd")),
            "turn": bool(d.get("turnOpenAt")), "focused": _ms(d.get("lastFocusedAt")), "edge": _ms(d.get("lastTurnEdgeAt")),
            "active": _ms(d.get("lastActivityAt")),
            "thread": bool((d.get("remoteControlSpawn") or {}).get("projectThreadChild"))
            if isinstance(d.get("remoteControlSpawn"), dict) else False}


THREAD_PROJECT = re.compile(rb'Project: \\?"(.{1,120}?)\\?" \(id: `(chan_\w{6,120})`\)|<project id=\\?"(chan_\w{6,120})\\?"')


def thread_project(cli: str) -> tuple[str, str]:
    """(channel, Project name) for a Project thread running on this Mac, from the head of its transcript, where the
    app writes "Project: "<name>" (id: `chan_...`)". ("", "") if the transcript isn't there or doesn't say."""
    try:
        files = list((claude_home() / "projects").glob(f"*/{cli}.jsonl"))
        with open(files[0], "rb") as f:
            head = f.read(1024 * 1024)
    except (OSError, IndexError):
        return "", ""
    m = THREAD_PROJECT.search(head)
    if not m:
        return "", ""
    if m.group(2):
        return m.group(2).decode(), _clean(m.group(1).decode("utf-8", "replace"), 60)
    return m.group(3).decode(), ""


FOCUS_LINE = re.compile(rb"setFocusedSession: sessionId=([A-Za-z0-9_-]{1,80}|null)")


def app_log_path() -> Path:
    return Path(os.environ.get("DESK_DECK_CLAUDE_LOG") or Path.home() / "Library/Logs/Claude/main.log")


class FocusLog:
    """Which session the Claude app has on screen, from its own log ("setFocusedSession: sessionId=local_... /
    session_... / null"). null = the app lost focus. Reads only what was appended since the last look; starts from
    the file's last 256 KB; follows the log when the app rotates it."""

    def __init__(self):
        self._ino = None
        self._pos = 0
        self.focused: str | None = None
        self.seen_line = False                          # found at least one focus line: the log format still matches

    def read(self) -> str | None:
        p = app_log_path()
        try:
            st = p.stat()
            if st.st_ino != self._ino or st.st_size < self._pos:
                self._ino, self._pos = st.st_ino, max(0, st.st_size - 256 * 1024)
                self.focused = None
            if st.st_size > self._pos:
                with open(p, "rb") as f:
                    f.seek(self._pos)
                    chunk = f.read(min(st.st_size - self._pos, 4 * 1024 * 1024))
                cut = chunk.rfind(b"\n") + 1                    # only whole lines; the rest next time
                self._pos += cut
                found = FOCUS_LINE.findall(chunk[:cut])
                if found:
                    self.seen_line = True
                    last = found[-1].decode()
                    self.focused = None if last == "null" else last
        except OSError:
            pass
        return self.focused


def app_sessions_root() -> Path:
    """The Claude desktop app's own per-session records (title, last opened...)."""
    return Path(os.environ.get("DESK_DECK_CLAUDE_APP_SESSIONS")
                or Path.home() / "Library/Application Support/Claude/claude-code-sessions")


def claude_home() -> Path:
    return Path(os.environ.get("DESK_DECK_CLAUDE_HOME") or Path.home() / ".claude")


def needs_you(payload: dict) -> bool:
    """A Notification that means Claude is blocked on you (a permission prompt or a question), not an idle reminder."""
    kind = str(payload.get("notification_type") or "")
    if kind:
        return kind in ("permission_prompt", "elicitation_dialog")
    msg = str(payload.get("message") or "").lower()
    return "permission" in msg or "needs your" in msg


def last_reply(payload: dict) -> str:
    """Claude's last words in this turn: from the hook payload when given, else the transcript's tail."""
    text = payload.get("last_assistant_message")
    if not text:
        text = _transcript_tail(payload.get("transcript_path"))
    return " ".join(str(text or "").split())[:220]


def _transcript_tail(path) -> str:
    if not path:
        return ""
    p = Path(path).expanduser()
    if p.suffix != ".jsonl" or not p.is_file():
        return ""
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant" or d.get("isSidechain"):
            continue
        content = (d.get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        texts = [b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
        if any(t.strip() for t in texts):
            return " ".join(texts)
    return ""


# ---------- the hook entries in ~/.claude/settings.json ----------

def settings_path() -> Path:
    return claude_home() / "settings.json"


def hook_command(port: int) -> str:
    return (f'curl -s -m 2 -o /dev/null -X POST -H "Content-Type: application/json" '
            f'-H "X-Entry: ${{CLAUDE_CODE_ENTRYPOINT:-}}" -H "X-Term: ${{TERM_PROGRAM:-}}" '
            f'-H "X-Host-Session: ${{CLAUDE_CODE_HOST_SESSION_ID:-}}" '
            f'--data-binary @- http://127.0.0.1:{port}/hook/claude || true {MARK}')


def _is_ours(h) -> bool:
    return isinstance(h, dict) and MARK in str(h.get("command", ""))


def _without_ours(entries: list) -> list:
    """The event's entries with our hook commands taken out. Other commands, even in the same entry, stay; an entry
    left with no commands is dropped."""
    out = []
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("hooks"), list) and any(_is_ours(h) for h in e["hooks"]):
            rest = [h for h in e["hooks"] if not _is_ours(h)]
            if rest:
                out.append({**e, "hooks": rest})
        else:
            out.append(e)
    return out


def _load() -> dict:
    p = settings_path()
    if not p.exists():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("settings.json is not a JSON object")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or any(not isinstance(hooks.get(ev, []), list) for ev in EVENTS):
        raise ValueError("settings.json has a \"hooks\" layout Desk Deck does not recognise; left it untouched")
    return data


def _save(data: dict) -> None:
    p = settings_path().resolve()                       # write through a symlink (dotfile managers), not over it
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".desk-deck-tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if p.exists():
        shutil.copymode(p, tmp)
    os.replace(tmp, p)


def hooks_installed() -> bool:
    try:
        hooks = _load().get("hooks", {})
    except (OSError, ValueError):
        return False
    return all(any(isinstance(e, dict) and any(_is_ours(h) for h in e.get("hooks") or []) for e in hooks.get(ev) or [])
               for ev in EVENTS)


def refresh_hooks(port: int) -> bool:
    """After an update that listens for more events: add the missing ones, but only where our hooks are already in
    (you ran desk-deck install). Never adds hooks you removed. True if settings.json changed."""
    try:
        hooks = _load().get("hooks", {})
    except (OSError, ValueError):
        return False
    ours = any(any(isinstance(e, dict) and any(_is_ours(h) for h in e.get("hooks") or []) for e in hooks.get(ev) or [])
               for ev in EVENTS)
    if not ours or hooks_installed():
        return False
    install_hooks(port)
    return True


def install_hooks(port: int) -> Path | None:
    """Add (or refresh) our one entry per event. Backs settings.json up first. Returns the backup path."""
    data = _load()
    backup = None
    p = settings_path()
    if p.exists():
        backup = p.with_name(f"settings.json.desk-deck-backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(p, backup)
    hooks = data.setdefault("hooks", {})
    for ev in EVENTS:
        kept = _without_ours(hooks.get(ev) or [])
        kept.append({"hooks": [{"type": "command", "command": hook_command(port), "timeout": 5}]})
        hooks[ev] = kept
    _save(data)
    return backup


def remove_hooks() -> bool:
    data = _load()
    hooks = data.get("hooks", {})
    changed = False
    for ev in EVENTS:
        entries = hooks.get(ev) or []
        kept = _without_ours(entries)
        if kept != entries:
            changed = True
            if kept:
                hooks[ev] = kept
            else:
                hooks.pop(ev, None)
    if changed:
        if not hooks:
            data.pop("hooks", None)
        _save(data)
    return changed
