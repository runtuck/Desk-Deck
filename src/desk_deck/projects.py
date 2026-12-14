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


def db_root() -> Path:
    """The app's database itself. Small values (a Project with few chats) live here, not in the blob files."""
    return Path(os.environ.get("DESK_DECK_CLAUDE_APP_DB")
                or Path.home() / "Library/Application Support/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb")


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


# ---------- the app's LevelDB database (values too small for a blob file) ----------

def log_values(b: bytes, pos: int = 0) -> tuple[list[bytes], int]:
    """Values in a LevelDB log file from pos on, and where the last whole write batch ended (the place to go on from
    when the file grows: the log is only ever appended to). 32 KB blocks of records (7-byte header: crc, length,
    type) that join into write batches (8-byte sequence + 4-byte count, then per entry: tag, key, value)."""
    out, batch, done = [], b"", pos
    while pos + 7 <= len(b):
        left = 32768 - pos % 32768
        if left < 7:
            pos += left
            continue
        n, kind = struct.unpack_from("<HB", b, pos + 4)
        if n == 0 and kind == 0:                     # zero padding to the end of the block
            pos += left
            continue
        if pos + 7 + n > len(b):                     # a record still being written
            break
        data = b[pos + 7:pos + 7 + n]
        pos += 7 + n
        if kind in (1, 2):                           # full / first fragment
            batch = data
        elif kind in (3, 4):                         # middle / last fragment
            batch += data
        if kind in (1, 4):
            out += _batch_values(batch)
            batch, done = b"", pos
    return out, done


def _batch_values(rec: bytes):
    i = 12
    try:
        while i < len(rec):
            tag = rec[i]
            n, i = _varint(rec, i + 1)
            i += n                                   # the key
            if tag == 1:
                n, i = _varint(rec, i)
                yield rec[i:i + n]
                i += n
            elif tag != 0:                           # 0 = deletion (key only); anything else: not a batch we know
                return
    except IndexError:
        return


def _table_block(b: bytes, off: int, size: int) -> bytes:
    data = b[off:off + size]
    return snappy(data) if b[off + size] == 1 else data


def _block_entries(blk: bytes):
    restarts = struct.unpack_from("<I", blk, len(blk) - 4)[0]
    end, i, key = len(blk) - 4 - 4 * restarts, 0, b""
    while i < end:
        shared, i = _varint(blk, i)
        own, i = _varint(blk, i)
        vlen, i = _varint(blk, i)
        key = key[:shared] + blk[i:i + own]
        i += own
        yield key, blk[i:i + vlen]
        i += vlen


def table_values(b: bytes):
    """Values in a LevelDB table (.ldb): the footer points at the index block, which points at the data blocks."""
    foot = b[-48:]
    _, i = _varint(foot, 0)                          # metaindex handle (unused)
    _, i = _varint(foot, i)
    off, i = _varint(foot, i)
    size, i = _varint(foot, i)
    for _, handle in _block_entries(_table_block(b, off, size)):
        o, j = _varint(handle, 0)
        s, j = _varint(handle, j)
        for key, value in _block_entries(_table_block(b, o, s)):
            if key[-8:-7] == b"\x01":               # internal key ends in sequence + type; 1 = a value, 0 = deleted
                yield value


def db_sessions(values, names: dict[str, str]) -> list[dict]:
    """The cloud sessions in database values. Each is IndexedDB's own prefix + the same envelope a blob has."""
    out = []
    for v in values:
        j = v.find(b"\xff\x11\x02")
        if j < 0:
            continue
        try:
            out += sessions_in(decode_blob(v[j:]), names)
        except Exception:                            # a value that isn't one we can read is skipped, never fatal
            continue
    return out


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
        self._logs: dict[str, tuple[int, int]] = {}  # database log -> (inode, where the read stopped)
        self.decoded = 0          # blobs with sessions in them that decoded fine, since start
        self.failed = 0           # blobs that looked like sessions but would not decode

    def read(self, now: float | None = None) -> dict[str, dict]:
        now = now or time.time()
        root = cache_root()
        names = project_names()
        seen = set()
        db = db_root()
        try:
            files = [f for f in root.glob("*/*/*") if f.is_file()] if root.is_dir() else []
            tables = [f for f in db.iterdir() if f.suffix in (".log", ".ldb")] if db.is_dir() else []
        except OSError:
            files, tables = [], []
        for f in files + tables:
            try:
                st = f.stat()
            except OSError:
                continue
            in_db = f.parent == db
            if (now - st.st_mtime > STALE and not in_db) or st.st_size > MAX_BLOB:
                continue
            key = str(f)
            seen.add(key)
            hit = self._files.get(key)
            if hit and hit[0] == st.st_mtime:
                continue
            found: list[dict] = []
            raw = b""
            try:
                if in_db and f.suffix == ".log":
                    found = self._read_log(f, st, key, hit, names)
                elif in_db:
                    found = db_sessions(table_values(f.read_bytes()), names)
                else:
                    raw = f.read_bytes()
                    if b"session_status" in raw or raw[:3] == b"\xff\x11\x02":
                        found = sessions_in(decode_blob(raw), names)
                if found:
                    self.decoded += 1
            except Exception:                                # an unreadable file is skipped, never fatal
                found = []
                if b"session_status" in raw and not in_db:
                    self.failed += 1
            self._files[key] = (st.st_mtime, found)
        for key in [k for k in self._files if k not in seen]:
            del self._files[key]
            self._logs.pop(key, None)
        best: dict[str, dict] = {}
        for _, found in self._files.values():
            for s in found:
                if s["id"] not in best or s["updated"] >= best[s["id"]]["updated"]:
                    best[s["id"]] = s
        return {k: v for k, v in best.items() if not v["archived"] and now - v["updated"] <= STALE}

    def _read_log(self, f: Path, st, key: str, hit, names: dict[str, str]) -> list[dict]:
        """Only what was appended since the last look (the whole log takes a quarter second; it changes every few)."""
        ino, pos = self._logs.get(key, (None, 0))
        if ino != st.st_ino or st.st_size < pos or not hit:
            pos, old = 0, []
        else:
            old = hit[1]
        with open(f, "rb") as fh:
            fh.seek(pos - pos % 32768)               # records are found by their place in a 32 KB block
            raw = fh.read()
        values, done = log_values(raw, pos % 32768)
        self._logs[key] = (st.st_ino, pos - pos % 32768 + done)
        newest: dict[str, dict] = {s["id"]: s for s in old}
        for s in db_sessions(values, names):
            if s["id"] not in newest or s["updated"] >= newest[s["id"]]["updated"]:
                newest[s["id"]] = s
        return list(newest.values())
