"""Cloud sessions (Projects, claude.ai Code) from the Claude app's own local cache.

The app keeps a copy of what claude.ai shows it in its IndexedDB folder. Large values sit in blob files, each one
Snappy-compressed V8-serialized data (Chromium's own format). Nothing here signs in or calls claude.ai: it only reads
those files, read-only, and only the fields below. If the app changes its cache format the reader finds nothing and
the phone simply shows no cloud sessions; local sessions are unaffected.

Status fields as the app stores them on each session:
  session_status   running / idle / archived
  worker_status    running / idle: whether anything is working on it now (the app can leave session_status at
                   running after a finish it never saved)
  status_bucket    working / completed / blocked / review_ready / ...
  post_turn_summary.recent_action / needs_action   the one-line summary shown under a session
"""
import calendar
import json
import os
import re
import struct
import time
from pathlib import Path

STALE = 12 * 3600
MAX_BLOB = 40 * 1024 * 1024
PROJECT_TITLE = re.compile(r'^Project coordinator \("(.+)"\)$')


def cache_root() -> Path:
    return Path(os.environ.get("DESK_DECK_CLAUDE_APP_CACHE")
                or Path.home() / "Library/Application Support/Claude/IndexedDB/https_claude.ai_0.indexeddb.blob")


def popouts_path() -> Path:
    return Path(os.environ.get("DESK_DECK_CLAUDE_POPOUTS")
                or Path.home() / "Library/Application Support/Claude/session-popouts.json")


# ---------- Snappy (raw block format) ----------

def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = sh = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << sh
        sh += 7
        if not c & 0x80:
            return r, i


def snappy(b: bytes) -> bytes:
    size, i = _varint(b, 0)
    if size > MAX_BLOB:
        raise ValueError("too big")
    out = bytearray()
    n = len(b)
    while i < n:
        t = b[i]
        i += 1
        kind = t & 3
        if kind == 0:
            ln = t >> 2
            if ln >= 60:
                nb = ln - 59
                ln = int.from_bytes(b[i:i + nb], "little")
                i += nb
            ln += 1
            out += b[i:i + ln]
            i += ln
            continue
        if kind == 1:
            ln = ((t >> 2) & 7) + 4
            off = ((t >> 5) << 8) | b[i]
            i += 1
        elif kind == 2:
            ln = (t >> 2) + 1
            off = int.from_bytes(b[i:i + 2], "little")
            i += 2
        else:
            ln = (t >> 2) + 1
            off = int.from_bytes(b[i:i + 4], "little")
            i += 4
        if not 0 < off <= len(out):
            raise ValueError("bad snappy offset")
        start = len(out) - off
        if off >= ln:
            out += out[start:start + ln]
        else:
            for k in range(ln):
                out.append(out[start + k])
    return bytes(out)


# ---------- V8 value deserializer (the subset plain JSON-like data uses) ----------

class _V8:
    def __init__(self, b: bytes, i: int):
        self.b, self.i, self.objs = b, i, []

    def varint(self) -> int:
        v, self.i = _varint(self.b, self.i)
        return v

    def value(self):
        b = self.b
        while True:
            t = b[self.i]
            self.i += 1
            if t == 0xFF:                      # version
                self.varint()
                continue
            if t == 0x00:                      # padding
                continue
            break
        c = chr(t)
        if c == "_" or c == "0":
            return None
        if c == "T":
            return True
        if c == "F":
            return False
        if c == "I":
            v = self.varint()
            return (v >> 1) ^ -(v & 1)
        if c == "U":
            return self.varint()
        if c == "N" or c == "D":
            v = struct.unpack_from("<d", b, self.i)[0]
            self.i += 8
            if c == "D":
                self.objs.append(v)
            return v
        if c in '"cS':
            ln = self.varint()
            raw = b[self.i:self.i + ln]
            self.i += ln
            return raw.decode("latin-1" if c == '"' else "utf-16-le" if c == "c" else "utf-8", "replace")
        if c == "o":
            d: dict = {}
            self.objs.append(d)
            while b[self.i] != ord("{"):
                k = self.value()
                d[str(k)] = self.value()
            self.i += 1
            self.varint()
            return d
        if c == "A":
            n = self.varint()
            arr: list = []
            self.objs.append(arr)
            for _ in range(n):
                if b[self.i] == ord("-"):      # hole
                    self.i += 1
                    arr.append(None)
                else:
                    arr.append(self.value())
            while b[self.i] != ord("$"):       # extra named properties: read and drop
                self.value()
                self.value()
            self.i += 1
            self.varint()
            self.varint()
            return arr
        if c == "a":
            self.varint()
            sparse: dict = {}
            self.objs.append(sparse)
            while b[self.i] != ord("@"):
                k = self.value()
                sparse[k] = self.value()
            self.i += 1
            self.varint()
            self.varint()
            return [sparse[k] for k in sorted(k for k in sparse if isinstance(k, int))]
        if c == "^":
            ref = self.varint()
            return self.objs[ref] if ref < len(self.objs) else None
        if c in "yx":                          # Boolean / Number wrapper objects
            return c == "y"
        raise ValueError(f"unsupported V8 tag {t:#x}")


def decode_blob(raw: bytes):
    """One cache blob -> its value. Blink envelope (0xFF 0x11 0x02) + Snappy, then Blink/V8 headers + the value."""
    if raw[:3] == b"\xff\x11\x02":
        raw = snappy(raw[3:])
    i = 0
    if raw[:1] == b"\xff":
        i = 2
        if raw[i:i + 1] == b"\xfe":                # Blink trailer offset: tag + 8 + 4 bytes
            i += 13
    return _V8(raw, i).value()


# ---------- finding the sessions ----------

def _walk(v, depth=0):
    if depth > 60:
        return
    if isinstance(v, dict):
        yield v
        for x in v.values():
            yield from _walk(x, depth + 1)
    elif isinstance(v, list):
        for x in v:
            yield from _walk(x, depth + 1)


def _utc(s) -> float | None:
    if not isinstance(s, str) or len(s) < 19:
        return None
    try:
        return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def _clean(text, n: int) -> str:
    return " ".join(str(text or "").split())[:n]


def project_names() -> dict[str, str]:
    """Project channel id -> its name, from the app's popped-out windows."""
    try:
        d = json.loads(popouts_path().read_text(encoding="utf-8"))
        out = {}
        for w in d.get("windows") or []:
            if isinstance(w, dict) and w.get("kind") == "project" and isinstance(w.get("key"), str):
                title = json.loads(w.get("view") or "{}").get("title")
                if title:
                    out[w["key"]] = _clean(title, 60)
        return out
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def sessions_in(value, names: dict[str, str]) -> list[dict]:
    """The cloud sessions in one decoded blob."""
    channel = ""
    if isinstance(value, dict):
        m = re.match(r"project:(chan_\w+)", str(value.get("conversationUuid") or ""))
        channel = m.group(1) if m else ""
    found = [d for d in _walk(value)
             if d.get("type") == "session" and isinstance(d.get("id"), str) and d["id"].startswith("session_")
             and "session_status" in d]
    project = names.get(channel, "")
    if not project:
        for d in found:
            m = PROJECT_TITLE.match(str(d.get("title") or ""))
            if m:
                project = _clean(m.group(1), 60)
                break
    out = []
    for d in found:
        if d.get("environment_kind") not in (None, "anthropic_cloud"):
            continue                                   # "bridge" = a session on this Mac: tracked from its own files
        summary = d.get("post_turn_summary") if isinstance(d.get("post_turn_summary"), dict) else {}
        out.append({
            "id": d["id"][:64],
            "title": _clean(d.get("title"), 60),
            "project": project,
            "channel": channel,
            "window": names.get(channel, ""),          # its own popped-out window's title, if it has one
            "status": str(d.get("session_status") or ""),
            "worker": str(d.get("worker_status") or ""),
            "bucket": str(d.get("status_bucket") or summary.get("status_category") or ""),
            "unread": d.get("unread") is True,
            "needs": _clean(summary.get("needs_action"), 200),
            "summary": _clean(summary.get("recent_action") or summary.get("status_detail"), 220),
            "updated": _utc(d.get("updated_at")) or 0.0,
            "archived": d.get("session_status") == "archived" or d.get("lifecycle_status") == "archived",
        })
    return out


class CloudCache:
    """Reads only blob files that changed since the last look (decoding is the slow part)."""

    def __init__(self):
        self._files: dict[str, tuple[float, list[dict]]] = {}
        self.decoded = 0          # blobs with sessions in them that decoded fine, since start
        self.failed = 0           # blobs that looked like sessions but would not decode

    def read(self, now: float | None = None) -> dict[str, dict]:
        now = now or time.time()
        root = cache_root()
        names = project_names()
        seen = set()
        try:
            files = [f for f in root.glob("*/*/*") if f.is_file()] if root.is_dir() else []
        except OSError:
            files = []
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            if now - st.st_mtime > STALE or st.st_size > MAX_BLOB:
                continue
            key = str(f)
            seen.add(key)
            hit = self._files.get(key)
            if hit and hit[0] == st.st_mtime:
                continue
            found: list[dict] = []
            try:
                raw = f.read_bytes()
                if b"session_status" in raw or raw[:3] == b"\xff\x11\x02":
                    found = sessions_in(decode_blob(raw), names)
                    if found:
                        self.decoded += 1
            except Exception:                                # an unreadable blob is skipped, never fatal
                found = []
                if b"session_status" in raw:
                    self.failed += 1
            self._files[key] = (st.st_mtime, found)
        for key in [k for k in self._files if k not in seen]:
            del self._files[key]
        best: dict[str, dict] = {}
        for _, found in self._files.values():
            for s in found:
                if s["id"] not in best or s["updated"] >= best[s["id"]]["updated"]:
                    best[s["id"]] = s
        return {k: v for k, v in best.items() if not v["archived"] and now - v["updated"] <= STALE}
