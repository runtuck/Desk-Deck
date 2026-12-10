"""The Desk Deck web server.

Phone routes (/, /api/*) need a paired-device token in the X-Token header (except pairing itself).
Mac-only routes (/admin/api for Desk Deck Helper's Settings window, /hook/claude) answer only to requests from this Mac (127.0.0.1) with a local Host header,
so another device on the Wi-Fi, or a web page using DNS rebinding, cannot reach them.
"""
import io
import platform
import json
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__, claude, mac
from .updates import Updates
from .config import Config, Devices, home

WEB = Path(__file__).parent / "web"
LOCAL = {"127.0.0.1", "::1"}
BADGE_EVERY = 3.0
NETWORK_EVERY = 15.0


class State:
    def __init__(self):
        self.cfg = Config()
        self.devices = Devices()
        self.sessions = claude.Sessions(home() / "seen.json")
        self.updates = Updates()
        self.badges: dict[str, str | None] = {}
        self.started = time.time()
        self.router = mac.gateway_mac()
        self.lan = mac.lan_ip()
        self.local = mac.local_name()
        self.hostname = socket.gethostname().lower()

    def at_home(self) -> bool:
        """Phones are served only on the home network (its router's hardware address), never at an office or cafe."""
        return not self.cfg.home_router or self.router == self.cfg.home_router

    def phone_hosts(self) -> set[str]:
        name = self.hostname if self.hostname.endswith(".local") else self.hostname + ".local"
        return {self.lan, "127.0.0.1", "localhost", name} | ({self.local} if self.local else set())

    def poll_network(self) -> None:
        self.router = mac.gateway_mac()
        self.lan = mac.lan_ip()
        self.local = mac.local_name() or self.local

    def phone_url(self) -> str:
        """The address phones use: the Mac's .local name, which survives the router changing its IP; else the IP."""
        return f"http://{self.local or self.lan}:{self.cfg.port}/"

    def poll_badges(self) -> None:
        self.cfg.reload_if_changed()
        apps = {b["target"] for b in self.cfg.buttons if b["badge"]}
        self.badges = {a: mac.badge(a) for a in apps}



def web_version() -> str:
    """Fingerprint of the phone page's files; when it changes the open phone page reloads itself."""
    import hashlib
    h = hashlib.sha256()
    for f in sorted(WEB.rglob("*")):
        if f.is_file() and f.suffix in (".html", ".js", ".css", ".webmanifest"):
            h.update(f.name.encode()); h.update(f.read_bytes())
    return h.hexdigest()[:12]

def create_app(state: State | None = None, poll: bool = True) -> FastAPI:
    st = state or State()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.st = st

    if poll:
        def loop():
            last_net = time.time()
            while True:
                try:
                    st.poll_badges()
                    st.updates.maybe_check()                       # at most once a day, when switched on
                    if time.time() - last_net > NETWORK_EVERY:
                        st.poll_network()
                        last_net = time.time()
                except Exception:
                    pass
                time.sleep(BADGE_EVERY)
        threading.Thread(target=loop, daemon=True, name="badges").start()

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        path = request.url.path
        if path.startswith(("/api/", "/admin")):
            resp.headers["Cache-Control"] = "no-store"
        elif path in ("/", "/manifest.webmanifest") or path.startswith("/static/"):
            resp.headers.setdefault("Cache-Control", "no-cache")      # phone checks for a newer page every load
        return resp

    def phone_gate(request: Request) -> None:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
        if host not in st.phone_hosts():
            raise HTTPException(403, "unknown host")               # DNS rebinding
        if not st.at_home():
            raise HTTPException(403, "away")                       # not on the home network

    def device(request: Request) -> dict:
        phone_gate(request)
        d = st.devices.check(request.headers.get("x-token"))
        if not d:
            raise HTTPException(401, "not paired")
        return d

    def local_only(request: Request) -> None:
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if not request.client or request.client.host not in LOCAL or host not in ("127.0.0.1", "localhost", "[::1]"):
            raise HTTPException(403, "only available on this Mac")
        if request.method != "GET" and request.headers.get("origin"):
            raise HTTPException(403, "browsers may not change settings")   # only the helper and hooks, which send none

    WEB_VERSION = web_version()

    # ---------- phone ----------
    PAIR_PARAM = re.compile(r"^[0-9]{6}$")

    @app.get("/")
    def index(pair: str = ""):
        """The phone page. With ?pair=<code> (from the QR code) the page's manifest carries the code too, so the Home
        Screen app made from this page opens with it and pairs itself (on iPhone it does not share Safari's storage)."""
        if not PAIR_PARAM.match(pair):
            return FileResponse(WEB / "index.html")
        html = (WEB / "index.html").read_text(encoding="utf-8")
        html = html.replace('href="/manifest.webmanifest"', f'href="/manifest.webmanifest?pair={pair}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

    @app.get("/manifest.webmanifest")
    def manifest(pair: str = ""):
        if not PAIR_PARAM.match(pair):
            return FileResponse(WEB / "manifest.webmanifest", media_type="application/manifest+json")
        data = json.loads((WEB / "manifest.webmanifest").read_text(encoding="utf-8"))
        data["start_url"] = f"/?pair={pair}"
        return JSONResponse(data, media_type="application/manifest+json", headers={"Cache-Control": "no-store"})

    @app.post("/api/pair")
    async def pair(request: Request):
        phone_gate(request)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        token = st.devices.claim(str(body.get("code", "")), request.client.host if request.client else "?", str(body.get("name") or "iPhone"))
        if not token:
            raise HTTPException(403, "wrong or expired code")
        return {"token": token}

    @app.get("/api/state")
    def state_(request: Request):
        device(request)
        st.cfg.reload_if_changed()
        buttons = [{"id": b["id"], "label": b["label"], "type": b["type"],
                    "badge": st.badges.get(b["target"]) if b["badge"] else None} for b in st.cfg.buttons]
        sessions = st.sessions.public()
        states = {x["state"] for x in sessions}
        mood = next((m for m in ("waiting", "unread", "working") if m in states), "idle")
        return {"buttons": buttons, "sessions": sessions, "mood": mood, "seq": st.sessions.seq, "boot": st.started,
                "ver": WEB_VERSION}

    @app.post("/api/press/{button_id}")
    def press(button_id: str, request: Request):
        device(request)
        b = st.cfg.button(button_id)
        if not b:
            raise HTTPException(404, "no such button")
        {"app": mac.open_app, "url": mac.open_url, "shortcut": mac.run_shortcut}[b["type"]](b["target"])
        return {"ok": True}

    @app.get("/api/icon/{button_id}")
    def icon(button_id: str, request: Request):
        device(request)
        b = st.cfg.button(button_id)
        p = mac.icon_png(b["target"]) if b and b["type"] == "app" else None
        if not p:
            return Response(status_code=204)
        return FileResponse(p, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/session/{sid}/{what}")
    def session(sid: str, what: str, request: Request):
        device(request)
        if what == "open":
            ok = st.sessions.open(sid)
        elif what == "dismiss":
            ok = st.sessions.dismiss(sid)
        else:
            raise HTTPException(404)
        if not ok:
            raise HTTPException(404, "session not found")
        return {"ok": True}

    # ---------- this Mac only ----------
    @app.post("/hook/claude")
    async def hook(request: Request):
        local_only(request)
        if request.headers.get("origin"):
            raise HTTPException(403, "browsers may not post hook events")      # curl never sends Origin
        try:
            payload = await request.json()
        except ValueError:
            return {"ok": False}
        if isinstance(payload, dict):
            h = request.headers
            st.sessions.handle(payload, h.get("x-entry", ""), h.get("x-term", ""), h.get("x-host-session", ""))
        return {"ok": True}

    @app.get("/admin/api/status")
    def admin_status(request: Request):
        local_only(request)
        st.cfg.reload_if_changed()
        code = st.devices.current_code()
        url = st.phone_url()
        return {"phone_url": url, "ip_url": f"http://{st.lan}:{st.cfg.port}/", "pair_url": f"{url}?pair={code}" if code else url, "code": code,
                "at_home": st.at_home(), "home_set": bool(st.cfg.home_router), "router": st.router,
                "devices": st.devices.public(), "problems": st.cfg.problems, "buttons": len(st.cfg.buttons),
                "config_path": str(st.cfg.path), "hooks": claude.hooks_installed(), "sessions": len(st.sessions.items),
                "health": st.sessions.health(), "version": __version__, "macos": platform.mac_ver()[0],
                "update": st.updates.status()}

    @app.post("/admin/api/viewing")
    async def admin_viewing(request: Request):
        """Desk Deck Helper: the Claude session on screen right now (window title, page address)."""
        local_only(request)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        st.sessions.viewing(str(body.get("title") or "")[:200], str(body.get("window") or "")[:200],
                            str(body.get("url") or "")[:500])
        return {"ok": True}

    @app.post("/admin/api/code")
    def admin_code(request: Request):
        local_only(request)
        return {"code": st.devices.new_code()}

    @app.post("/admin/api/home")
    def admin_home(request: Request):
        local_only(request)
        st.poll_network()
        if not st.router:
            raise HTTPException(409, "no network right now")
        st.cfg.set_home_router(st.router)
        return {"ok": True}

    @app.get("/admin/api/buttons")
    def admin_buttons(request: Request):
        local_only(request)
        return {"buttons": st.cfg.raw_buttons()}

    @app.put("/admin/api/buttons")
    async def admin_save_buttons(request: Request):
        """The button editor in Desk Deck Helper's Settings. Mac only: a phone can press buttons, never change them."""
        local_only(request)
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "not JSON")
        problems = st.cfg.save_buttons(body.get("buttons") if isinstance(body, dict) else None)
        if problems:
            raise HTTPException(400, "; ".join(problems))
        return {"ok": True}

    @app.get("/admin/api/shortcuts")
    def admin_shortcuts(request: Request):
        local_only(request)
        return {"shortcuts": mac.shortcut_names()}

    @app.post("/admin/api/open-config")
    def admin_open_config(request: Request):
        local_only(request)
        mac.open_app_file(st.cfg.path)
        return {"ok": True}

    # ---------- updates (Desk Deck Helper > Settings and its menu) ----------
    @app.get("/admin/api/update")
    def admin_update(request: Request):
        local_only(request)
        return st.updates.status()

    @app.post("/admin/api/update/check")
    def admin_update_check(request: Request):
        local_only(request)
        return st.updates.check()

    @app.put("/admin/api/update/auto")
    async def admin_update_auto(request: Request):
        local_only(request)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("auto"), bool):
            raise HTTPException(400, "auto must be true or false")
        return st.updates.set_auto(body["auto"])

    @app.post("/admin/api/update/install")
    def admin_update_install(request: Request):
        """Starts `desk-deck update` in its own process. Desk Deck restarts when it is done."""
        local_only(request)
        why = st.updates.install()
        if why:
            raise HTTPException(409, why)
        return {"ok": True}

    @app.post("/admin/api/uninstall")
    async def admin_uninstall(request: Request):
        """Starts `desk-deck uninstall` (`--all` when asked) in its own process: it stops this server and removes the
        helper that asked, so it must outlive both. The helper asks "are you sure" first."""
        local_only(request)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("all", False), bool):
            raise HTTPException(400, "all must be true or false")
        from . import updates
        cmd = [sys.executable, "-m", "desk_deck", "uninstall"] + (["--all"] if body.get("all") else [])
        try:
            updates._spawn(cmd, cwd=str(updates.REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            raise HTTPException(500, f"Couldn't start the uninstall: {e}")
        return {"ok": True}

    @app.delete("/admin/api/devices/{device_id}")
    def admin_remove(device_id: str, request: Request):
        local_only(request)
        if not st.devices.remove(device_id):
            raise HTTPException(404)
        return {"ok": True}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.get("/favicon.ico")
    def favicon():
        return HTMLResponse(status_code=204)

    return app
