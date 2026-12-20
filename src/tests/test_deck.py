import json

import struct
import pytest
from fastapi.testclient import TestClient

from desk_deck import claude, config, mac, server


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_DECK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_HOME", str(tmp_path / "claude"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_APP_SESSIONS", str(tmp_path / "app-sessions"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_APP_CACHE", str(tmp_path / "app-cache"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_APP_DB", str(tmp_path / "app-db"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_POPOUTS", str(tmp_path / "popouts.json"))
    monkeypatch.setenv("DESK_DECK_CLAUDE_LOG", str(tmp_path / "claude-main.log"))
    calls = []
    monkeypatch.setattr(mac, "open_app", lambda n: calls.append(("app", n)))
    monkeypatch.setattr(mac, "open_url", lambda u: calls.append(("url", u)))
    monkeypatch.setattr(mac, "open_in_window_or_url", lambda a, w, u: calls.append(("window", a, w, u)))
    monkeypatch.setattr(mac, "run_shortcut", lambda n: calls.append(("shortcut", n)))
    monkeypatch.setattr(mac, "badge", lambda a: "3" if a == "Microsoft Outlook" else None)
    monkeypatch.setattr(mac, "gateway_mac", lambda: "aa:bb:cc:dd:ee:01")
    monkeypatch.setattr(mac, "lan_ip", lambda: "192.168.1.50")
    monkeypatch.setattr(mac, "local_name", lambda: "")        # no Bonjour name: phones get the IP (tests that want one set it)
    st = server.State()
    st.cfg.set_home_router("aa:bb:cc:dd:ee:01")
    app = server.create_app(st, poll=False)
    phone = TestClient(app, base_url="http://192.168.1.50:8770", client=("192.168.1.77", 50000))
    local = TestClient(app, base_url="http://127.0.0.1:8770", client=("127.0.0.1", 50000))
    return st, phone, local, calls, tmp_path


def paired(st, phone):
    code = st.devices.new_code()
    r = phone.post("/api/pair", json={"code": code})
    assert r.status_code == 200
    return {"X-Token": r.json()["token"]}


# ---------- config ----------
def test_clean_buttons_skips_bad_entries():
    good, problems = config.clean_buttons([
        {"label": "Teams", "type": "app", "app": "Microsoft Teams", "badge": True},
        {"type": "url", "url": "file:///etc/passwd"},
        {"type": "shell", "command": "rm -rf ~"},
        {"type": "shortcut"},
        "nope",
        {"type": "url", "url": "https://example.com", "badge": True},
    ])
    assert [b["type"] for b in good] == ["app", "url"]
    assert good[1]["badge"] is False            # only apps have Dock badges
    assert len(problems) == 4


# ---------- pairing + auth ----------
def test_phone_needs_token(env):
    st, phone, *_ = env
    assert phone.get("/api/state").status_code == 401
    assert phone.post("/api/press/bx").status_code == 401
    assert phone.get("/api/state", headers={"X-Token": "guess"}).status_code == 401


def test_pair_code_works_once(env):
    st, phone, *_ = env
    code = st.devices.new_code()
    assert phone.post("/api/pair", json={"code": code}).status_code == 200
    assert phone.post("/api/pair", json={"code": code}).status_code == 403


def test_pair_rate_limited(env):
    st, phone, *_ = env
    code = st.devices.new_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert phone.post("/api/pair", json={"code": wrong}).status_code == 403
    assert phone.post("/api/pair", json={"code": code}).status_code == 403    # locked out even with the right code


def test_tokens_stored_hashed(env):
    st, phone, _, _, tmp = env
    h = paired(st, phone)
    saved = (tmp / "home" / "state.json").read_text()
    assert h["X-Token"] not in saved


def test_removed_device_loses_access(env):
    st, phone, local, *_ = env
    h = paired(st, phone)
    dev = st.devices.public()[0]["id"]
    assert local.delete(f"/admin/api/devices/{dev}").status_code == 200
    assert phone.get("/api/state", headers=h).status_code == 401


# ---------- mac-only routes ----------
@pytest.mark.parametrize("path", ["/admin/api/status"])
def test_admin_blocked_from_phone(env, path):
    _, phone, *_ = env
    assert phone.get(path).status_code == 403


def test_admin_blocks_rebinding_host(env):
    st, *_ = env
    app = server.create_app(st, poll=False)
    evil = TestClient(app, base_url="http://evil.example:8770", client=("127.0.0.1", 50000))
    assert evil.get("/admin/api/status").status_code == 403


def test_admin_blocks_cross_site_post(env):
    _, _, local, *_ = env
    assert local.post("/admin/api/code", headers={"Origin": "https://evil.example"}).status_code == 403
    assert local.post("/admin/api/code").status_code == 200


def test_hook_blocked_from_phone(env):
    _, phone, *_ = env
    assert phone.post("/hook/claude", json={"session_id": "x", "hook_event_name": "Stop"}).status_code == 403


# ---------- buttons ----------
def test_state_and_press(env):
    st, phone, _, calls, _ = env
    st.poll_badges()
    h = paired(st, phone)
    s = phone.get("/api/state", headers=h).json()
    by_label = {b["label"]: b for b in s["buttons"]}
    assert by_label["Outlook"]["badge"] == "3"
    assert by_label["Teams"]["badge"] is None
    assert "target" not in by_label["Teams"]          # the phone never sees what a button runs
    assert phone.post(f"/api/press/{by_label['Teams']['id']}", headers=h).status_code == 200
    assert calls == [("app", "Microsoft Teams")]
    assert phone.post("/api/press/b99", headers=h).status_code == 404


def test_config_reload(env):
    st, phone, _, calls, tmp = env
    h = paired(st, phone)
    cfg = tmp / "home" / "config.json"
    cfg.write_text(json.dumps({"home_router": "aa:bb:cc:dd:ee:01", "buttons": [{"label": "Go", "type": "shortcut", "shortcut": "Morning"}]}))
    import os
    os.utime(cfg, (1, 1))                               # force a new mtime even within the same second
    s = phone.get("/api/state", headers=h).json()
    assert [b["label"] for b in s["buttons"]] == ["Go"]
    bid = s["buttons"][0]["id"]
    phone.post(f"/api/press/{bid}", headers=h)
    assert calls == [("shortcut", "Morning")]


# ---------- Claude sessions ----------
def test_session_lifecycle(env, tmp_path):
    st, phone, local, calls, _ = env
    h = paired(st, phone)
    tr = tmp_path / "t.jsonl"
    tr.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}}) + "\n")
    hdr = {"X-Entry": "cli", "X-Term": "iTerm.app"}
    local.post("/hook/claude", json={"session_id": "s1", "hook_event_name": "UserPromptSubmit", "cwd": "/Users/x/dev/photo-app", "prompt": "fix the bug"}, headers=hdr)
    s = phone.get("/api/state", headers=h).json()["sessions"][0]
    assert (s["project"], s["state"], s["prompt"], s["where"]) == ("photo-app", "working", "fix the bug", "terminal")
    local.post("/hook/claude", json={"session_id": "s1", "hook_event_name": "Stop", "cwd": "/Users/x/dev/photo-app", "transcript_path": str(tr)}, headers=hdr)
    s = phone.get("/api/state", headers=h).json()["sessions"][0]
    assert s["state"] == "unread" and s["message"] == "All tests pass." and s["alert"] > 0
    assert phone.get("/api/state", headers=h).json()["mood"] == "unread"
    assert phone.post("/api/session/s1/open", headers=h).status_code == 200
    assert calls[-1] == ("app", "iTerm")
    after = phone.get("/api/state", headers=h).json()
    assert after["sessions"][0]["state"] == "idle" and after["mood"] == "idle"      # opening it counts as read
    local.post("/hook/claude", json={"session_id": "s1", "hook_event_name": "SessionEnd"})
    assert phone.get("/api/state", headers=h).json()["sessions"] == []


def test_waiting_desktop_session_opens_waiting_list(env):
    st, phone, local, calls, _ = env
    h = paired(st, phone)
    local.post("/hook/claude", json={"session_id": "d1", "hook_event_name": "Notification", "cwd": "/a/b",
                                     "message": "Claude needs your permission to use Bash"}, headers={"X-Entry": "claude-desktop"})
    s = phone.get("/api/state", headers=h).json()["sessions"][0]
    assert s["state"] == "waiting" and s["where"] == "desktop"
    phone.post("/api/session/d1/open", headers=h)
    assert calls[-2:] == [("url", "claude://code/needs-input"), ("app", "Claude")]


def test_idle_reminder_does_not_flip_done(env):
    st, *_ = env
    st.sessions.handle({"session_id": "s", "hook_event_name": "Stop", "cwd": "/a"})
    st.sessions.handle({"session_id": "s", "hook_event_name": "Notification", "notification_type": "idle_prompt",
                        "message": "Claude is waiting for your input"})
    assert st.sessions.public()[0]["state"] == "unread"


def test_transcript_tail_ignores_non_jsonl(tmp_path):
    p = tmp_path / "secret.txt"
    p.write_text("password")
    assert claude.last_reply({"transcript_path": str(p)}) == ""


# ---------- hook install ----------
def test_update_adds_new_hook_events_only_where_ours_are_installed(env):
    _, _, _, _, tmp = env
    s = tmp / "claude" / "settings.json"
    s.parent.mkdir(parents=True)
    mine = {"hooks": [{"type": "command", "command": "say done"}]}
    s.write_text(json.dumps({"hooks": {"Stop": [mine]}}))
    assert not claude.refresh_hooks(8770)                 # never installed: an update doesn't add hooks
    assert json.loads(s.read_text()) == {"hooks": {"Stop": [mine]}}
    claude.install_hooks(8770)
    data = json.loads(s.read_text())
    del data["hooks"]["StopFailure"]                      # installed by an older Desk Deck
    s.write_text(json.dumps(data))
    assert not claude.hooks_installed()
    assert claude.refresh_hooks(8770)
    assert claude.hooks_installed() and json.loads(s.read_text())["hooks"]["Stop"][0] == mine
    assert not claude.refresh_hooks(8770)                 # nothing missing: settings.json left alone


def test_turn_ending_on_an_api_error_is_finished(env):
    st, _, _, _, tmp = env
    st.sessions.handle({"session_id": "e1", "hook_event_name": "UserPromptSubmit", "prompt": "go"})
    assert st.sessions.public()[0]["state"] == "working"
    st.sessions.handle({"session_id": "e1", "hook_event_name": "StopFailure", "error": "rate_limit"})
    s = st.sessions.public()[0]
    assert s["state"] == "unread" and s["message"] == "Stopped on an error: rate_limit"


def test_install_and_remove_hooks_keeps_user_hooks(env):
    _, _, _, _, tmp = env
    s = tmp / "claude" / "settings.json"
    s.parent.mkdir(parents=True)
    mine = {"hooks": [{"type": "command", "command": "say done"}]}
    s.write_text(json.dumps({"model": "opus", "hooks": {"Stop": [mine]}}))
    backup = claude.install_hooks(8770)
    assert backup and backup.exists()
    claude.install_hooks(8770)                            # twice: still one entry of ours per event
    data = json.loads(s.read_text())
    assert data["model"] == "opus"
    assert len(data["hooks"]["Stop"]) == 2 and data["hooks"]["Stop"][0] == mine
    assert claude.hooks_installed()
    assert claude.remove_hooks()
    data = json.loads(s.read_text())
    assert data["hooks"] == {"Stop": [mine]}
    assert not claude.hooks_installed()


def test_hook_command_never_fails():
    cmd = claude.hook_command(8770)
    assert "-m 2" in cmd and "|| true" in cmd and "127.0.0.1:8770" in cmd


# ---------- mac helpers ----------
def test_parse_badge():
    assert mac.parse_badge('"StatusLabel"={ "label"="1" }') == "1"
    assert mac.parse_badge('"StatusLabel"={ "label"=kCFNULL }') is None
    assert mac.parse_badge('"StatusLabel"=[ NULL ]') is None
    assert mac.parse_badge("") is None


# ---------- review fixes ----------
def test_button_ids_follow_the_button_not_its_position():
    a, _ = config.clean_buttons([{"type": "app", "app": "Teams"}, {"type": "app", "app": "Outlook"}])
    b, _ = config.clean_buttons([{"type": "app", "app": "Outlook"}, {"type": "app", "app": "Teams"}])
    assert {x["id"]: x["target"] for x in a} == {x["id"]: x["target"] for x in b}
    dup, _ = config.clean_buttons([{"type": "app", "app": "Teams"}, {"type": "app", "app": "Teams"}])
    assert dup[0]["id"] != dup[1]["id"]


def test_phone_is_off_away_from_home(env):
    st, phone, *_ = env
    h = paired(st, phone)
    st.router = "11:22:33:44:55:66"                       # the Mac moved to another Wi-Fi
    r = phone.get("/api/state", headers=h)
    assert r.status_code == 403 and r.json()["error"] == "away"
    assert phone.post("/api/pair", json={"code": st.devices.new_code()}).status_code == 403
    st.router = "aa:bb:cc:dd:ee:01"
    assert phone.get("/api/state", headers=h).status_code == 200


def test_phone_api_rejects_unknown_host(env):
    st, phone, *_ = env
    h = paired(st, phone)
    app = server.create_app(st, poll=False)
    evil = TestClient(app, base_url="http://evil.example:8770", client=("192.168.1.77", 50000))
    assert evil.get("/api/state", headers=h).status_code == 403


def test_admin_origin_must_be_our_own_port(env):
    _, _, local, *_ = env
    assert local.post("/admin/api/code", headers={"Origin": "http://localhost:3000"}).status_code == 403
    assert local.post("/admin/api/code", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 403
    assert local.post("/hook/claude", headers={"Origin": "http://127.0.0.1:8770"}, json={}).status_code == 403


def test_bad_config_keeps_last_good(env):
    st, _, _, _, tmp = env
    before = [b["label"] for b in st.cfg.buttons]
    cfg = tmp / "home" / "config.json"
    for bad in ('{"port": "877O", "buttons": []}', "[1, 2]", "{nope"):
        cfg.write_text(bad)
        import os
        os.utime(cfg, None)
        st.cfg._mtime = None
        st.cfg.reload_if_changed()
        assert [b["label"] for b in st.cfg.buttons] == before
        assert st.cfg.problems and "could not be used" in st.cfg.problems[0]


def test_pair_bad_body_and_global_cap(env):
    st, phone, *_ = env
    assert phone.post("/api/pair", json=[1]).status_code == 403
    code = st.devices.new_code()
    wrong = "000000" if code != "000000" else "111111"
    for i in range(20):
        st.devices.claim(wrong, f"10.0.0.{i}", "x")       # many addresses, a few guesses each
    assert st.devices.current_code() is None


def test_unknown_session_idle_notification_makes_no_ghost(env):
    st, *_ = env
    st.sessions.handle({"session_id": "ghost", "hook_event_name": "Notification", "notification_type": "idle_prompt"})
    st.sessions.handle({"session_id": "ghost2", "hook_event_name": "Notification", "notification_type": "auth_success"})
    assert st.sessions.public() == []


def test_state_reports_boot_time(env):
    st, phone, *_ = env
    h = paired(st, phone)
    assert phone.get("/api/state", headers=h).json()["boot"] == st.started


def test_remove_keeps_user_command_in_shared_entry(env):
    _, _, _, _, tmp = env
    s = tmp / "claude" / "settings.json"
    s.parent.mkdir(parents=True, exist_ok=True)
    ours = {"type": "command", "command": claude.hook_command(8770)}
    mine = {"type": "command", "command": "say done"}
    s.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [mine, ours]}]}}))
    assert claude.remove_hooks()
    assert json.loads(s.read_text())["hooks"]["Stop"] == [{"hooks": [mine]}]


def test_unrecognised_hooks_layout_left_alone(env):
    _, _, _, _, tmp = env
    s = tmp / "claude" / "settings.json"
    s.parent.mkdir(parents=True, exist_ok=True)
    s.write_text(json.dumps({"hooks": {"Stop": {"weird": True}}}))
    with pytest.raises(ValueError):
        claude.install_hooks(8770)
    assert json.loads(s.read_text()) == {"hooks": {"Stop": {"weird": True}}}


def test_transcript_with_non_object_lines(tmp_path):
    tr = tmp_path / "t.jsonl"
    tr.write_text("[1,2]\n5\n" + json.dumps({"type": "assistant", "message": {"content": "hi"}}) + "\n\"x\"\n")
    assert claude.last_reply({"transcript_path": str(tr)}) == "hi"


# ---------- Claude Code's live session files ----------
def _session_file(tmp, sid, status, name="Desk Deck", entry="claude-desktop", pid=None):
    import os
    d = tmp / "claude" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.json"
    f.write_text(json.dumps({"pid": pid or os.getpid(), "sessionId": sid, "cwd": "/Users/x", "name": name,
                             "entrypoint": entry, "status": status, "hostSessionId": f"local_{sid}"}))
    return f


def test_open_sessions_show_without_hooks(env):
    st, phone, _, _, tmp = env
    h = paired(st, phone)
    _session_file(tmp, "a1", "idle", name="Pizza logo")
    _session_file(tmp, "a2", "busy", name="Desk Deck")
    _session_file(tmp, "dead", "busy", pid=999999)                 # its process is gone: not shown
    st.sessions._scanned = 0
    s = phone.get("/api/state", headers=h).json()
    got = {x["title"]: (x["state"], x["where"]) for x in s["sessions"]}
    assert got == {"Desk Deck": ("working", "desktop"), "Pizza logo": ("idle", "desktop")}
    assert s["mood"] == "working"


def test_busy_to_idle_becomes_unread_once(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    _session_file(tmp, "b1", "busy")
    st.sessions.scan(root)
    st.sessions.handle({"session_id": "b1", "hook_event_name": "Stop", "last_assistant_message": "Done."})
    first = st.sessions.public()[0]["alert"]
    st.sessions.scan(root)                                            # file still says busy: stays finished
    assert st.sessions.public()[0]["state"] == "unread"
    _session_file(tmp, "b1", "idle")
    st.sessions.scan(root)
    s = st.sessions.public()[0]
    assert s["state"] == "unread" and s["alert"] == first and s["message"] == "Done."   # no second chime
    _session_file(tmp, "b1", "busy")                                  # you sent a new prompt
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"


def test_finished_while_watching_without_stop_hook(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    _session_file(tmp, "c1", "busy")
    st.sessions.scan(root)
    _session_file(tmp, "c1", "idle")
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "unread"


def test_closed_session_disappears_and_cleared_one_returns_on_news(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    f = _session_file(tmp, "d1", "idle")
    st.sessions.scan(root)
    assert st.sessions.dismiss("d1")
    assert st.sessions.public() == []                                 # cleared from the phone
    _session_file(tmp, "d1", "busy")
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"              # back when it starts working
    f.unlink()
    st.sessions.scan(root)
    assert st.sessions.public() == []


def test_waiting_clears_when_claude_carries_on(env, tmp_path):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    tr = tmp_path / "t.jsonl"
    tr.write_text("{}\n")
    _session_file(tmp, "e1", "busy")
    st.sessions.scan(root)
    st.sessions.handle({"session_id": "e1", "hook_event_name": "Notification", "notification_type": "permission_prompt",
                        "message": "Claude needs your permission to use Bash", "transcript_path": str(tr)})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "waiting"
    import os
    future = st.sessions.items["e1"]["waiting_at"] + 5
    os.utime(tr, (future, future))                                    # you approved; Claude wrote more
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"


def test_phone_page_is_revalidated_and_versioned(env):
    st, phone, *_ = env
    h = paired(st, phone)
    for path in ("/", "/static/app.js", "/static/app.css"):
        assert phone.get(path).headers["cache-control"] == "no-cache"
    ver = phone.get("/api/state", headers=h).json()["ver"]
    assert len(ver) == 12



def _app_focus(tmp, sid, at):
    d = tmp / "app-sessions" / "org" / "acct"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"local_{sid}.json").write_text(json.dumps({"sessionId": f"local_{sid}", "cliSessionId": sid,
                                                     "lastFocusedAt": int(at * 1000)}))


def _app_rec(tmp, sid, turn=False, title="Local session (from a project)", cwd="/Users/x/Projects/Recipe Box",
             archived=False, active=None, focused=None, edge=None, thread=False):
    import time
    d = tmp / "app-sessions" / "org" / "acct"
    d.mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    (d / f"local_{sid}.json").write_text(json.dumps({
        "sessionId": f"local_{sid}", "cliSessionId": sid, "title": title, "cwd": cwd, "isArchived": archived,
        "turnOpenAt": now if turn else None, "lastActivityAt": active or now, "lastFocusedAt": focused,
        "lastTurnEdgeAt": edge, **({"remoteControlSpawn": {"projectThreadChild": True}} if thread else {})}))


def test_project_chat_without_a_process_shows_and_finishes(env):
    st, _, _, calls, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _app_rec(tmp, "p1", turn=True)
    st.sessions.scan(root)
    s = st.sessions.public()
    assert [(x["project"], x["title"], x["state"], x["where"]) for x in s] == [("Recipe Box", "", "working", "desktop")]
    _app_rec(tmp, "p1", turn=False)
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "unread"
    assert st.sessions.open("p1")
    assert calls[-2:] == [("url", "claude://code/continue?session=local_p1"), ("app", "Claude")]


def test_project_chat_skips_old_archived_and_named(env):
    import time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _app_rec(tmp, "old", active=int((time.time() - 3600) * 1000))      # idle an hour: hidden like any idle session
    _app_rec(tmp, "arch", archived=True)
    _app_rec(tmp, "named", title="Review staging")
    st.sessions.scan(root)
    assert [(x["id"], x["title"], x["state"]) for x in st.sessions.public()] == [("named", "Review staging", "idle")]
    _app_rec(tmp, "named", archived=True)
    st.sessions.scan(root)
    assert st.sessions.public() == []


def test_session_keeps_state_when_its_process_exits(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    _app_rec(tmp, "q1", turn=True, title="Logo")
    f = _session_file(tmp, "q1", "busy", name="Logo")
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    f.unlink()                                                        # turn ended and the process exited
    _app_rec(tmp, "q1", turn=False, title="Logo")
    st.sessions.scan(root)
    s = st.sessions.public()
    assert [(x["title"], x["state"]) for x in s] == [("Logo", "unread")]


def test_unread_clears_only_when_opened_in_claude_app(env):
    import time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    _app_focus(tmp, "r1", time.time() - 600)
    _session_file(tmp, "r1", "busy")
    st.sessions.scan(root)
    st.sessions.handle({"session_id": "r1", "hook_event_name": "Stop", "last_assistant_message": "Done."})
    st.sessions.scan(root)
    assert st.sessions.items["r1"]["state"] == "unread"
    _app_focus(tmp, "r1", time.time() + 5)                            # you opened it in the app
    st.sessions.scan(root)
    assert st.sessions.items["r1"]["state"] == "idle"


def test_long_idle_sessions_are_not_shown(env):
    import time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    _session_file(tmp, "old", "idle", name="Pizza logo")
    _session_file(tmp, "new", "busy", name="Desk Deck")
    st.sessions.scan(root)
    st.sessions.items["old"]["updated"] = time.time() - 3 * 3600
    assert [s["title"] for s in st.sessions.public()] == ["Desk Deck"]
    st.sessions.items["old"]["state"] = "unread"                      # finished and unread stays, however old
    assert len(st.sessions.public()) == 2


def test_open_desktop_session_goes_to_that_session(env):
    st, phone, _, calls, tmp = env
    h = paired(st, phone)
    _session_file(tmp, "x1", "busy", name="Pizza logo")
    st.sessions.scan(tmp / "claude" / "sessions")
    phone.post("/api/session/x1/open", headers=h)
    assert calls[-2:] == [("url", "claude://code/continue?session=local_x1"), ("app", "Claude")]


# ---------- cloud sessions from the Claude app's cache ----------

def _v8(v) -> bytes:
    import struct
    def varint(n):
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)
    if v is None:
        return b"0"
    if v is True:
        return b"T"
    if v is False:
        return b"F"
    if isinstance(v, int):
        return b"I" + varint((v << 1) ^ (v >> 63))
    if isinstance(v, float):
        return b"N" + struct.pack("<d", v)
    if isinstance(v, str):
        try:
            raw = v.encode("latin-1")
            return b'"' + varint(len(raw)) + raw
        except UnicodeEncodeError:
            raw = v.encode("utf-16-le")
            return b"c" + varint(len(raw)) + raw
    if isinstance(v, list):
        return b"A" + varint(len(v)) + b"".join(_v8(x) for x in v) + b"$" + varint(0) + varint(len(v))
    if isinstance(v, dict):
        return b"o" + b"".join(_v8(k) + _v8(x) for k, x in v.items()) + b"{" + varint(len(v))
    raise TypeError(v)


def _blob(tmp, name, value):
    """A cache blob the way the app writes one: Blink envelope + Snappy (literal-only) + V8 value."""
    payload = b"\xff\x15\xfe" + bytes(12) + b"\xff\x0f" + _v8(value)
    def varint(n):
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)
    body = bytearray(varint(len(payload)))
    for i in range(0, len(payload), 60):
        chunk = payload[i:i + 60]
        body.append((len(chunk) - 1) << 2)
        body += chunk
    d = tmp / "app-cache" / "1" / "08"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(b"\xff\x11\x02" + bytes(body))


def _cloud(sid, title, status="idle", bucket="completed", unread=False, ago=60, summary="Did the thing", needs="",
           env="anthropic_cloud", worker=None):
    import time
    at = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - ago))
    return {"type": "session", "id": sid, "title": title, "session_status": status, "lifecycle_status": "active",
            "status_bucket": bucket, "environment_kind": env, "updated_at": at, "unread": unread,
            "worker_status": worker or ("running" if status == "running" else "idle"),
            "post_turn_summary": {"recent_action": summary, "needs_action": needs, "status_category": bucket}}


def test_decoder_reads_snappy_v8_blob(tmp_path):
    from desk_deck import projects
    value = {"a": [1, -2, 3.5, True, None, "x" * 100], "t\u00e9": "caf\u00e9 \u2014 ok", "n": {"k": False}}
    _blob(tmp_path, "b1", value)
    raw = (tmp_path / "app-cache" / "1" / "08" / "b1").read_bytes()
    assert projects.decode_blob(raw) == value
    # back-references (copies) in the Snappy stream
    assert projects.snappy(bytes([9, 8]) + b"abc" + bytes([0x01 | (2 << 2), 3])) == b"abcabcabc"


def _db_value(tmp, value):
    """What the app stores in its database for a small value: IndexedDB's prefix, then the blob envelope."""
    _blob(tmp, "_db", value)
    f = tmp / "app-cache" / "1" / "08" / "_db"
    raw = f.read_bytes()
    f.unlink()
    return b"\x00\x02" + raw


def _vi(n):
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _db_log(tmp, name, values):
    """A LevelDB log file: one write batch per value, split over 32 KB blocks the way LevelDB does it."""
    out = bytearray()
    for n, v in enumerate(values):
        key = b"k%d" % n
        batch = struct.pack("<QI", n + 1, 1) + b"\x01" + _vi(len(key)) + key + _vi(len(v)) + v
        first = True
        while True:
            left = 32768 - len(out) % 32768
            if left < 7:
                out += bytes(left)
                continue
            chunk, batch = batch[:left - 7], batch[left - 7:]
            kind = (1 if first else 4) if not batch else (2 if first else 3)
            out += struct.pack("<IHB", 0, len(chunk), kind) + chunk
            first = False
            if not batch:
                break
    d = tmp / "app-db"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(bytes(out))


def _db_table(tmp, name, values, deleted=()):
    """A LevelDB table (.ldb): one uncompressed data block, its index block and the footer."""
    def block(entries):
        body = bytearray()
        for k, v in entries:
            body += _vi(0) + _vi(len(k)) + _vi(len(v)) + k + v
        return bytes(body) + struct.pack("<II", 0, 1)
    ents = [(b"k%d" % n + struct.pack("<Q", (n + 1) << 8 | 1), v) for n, v in enumerate(values)]
    ents += [(b"d%d" % n + struct.pack("<Q", (n + 1) << 8 | 0), v) for n, v in enumerate(deleted)]
    data = block(ents)
    out = bytearray(data + bytes(5))
    index = block([(b"\xff" * 9, _vi(0) + _vi(len(data)))])
    io = len(out)
    out += index + bytes(5)
    meta = block([])
    mo = len(out)
    out += meta + bytes(5)
    foot = _vi(mo) + _vi(len(meta)) + _vi(io) + _vi(len(index))
    out += foot + bytes(40 - len(foot)) + struct.pack("<Q", 0xdb4775248b80fb57)
    d = tmp / "app-db"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(bytes(out))


def test_cloud_projects_kept_in_the_app_database_show_too(env):
    """A Project with few chats is small enough that the app keeps it in its database, not a blob file. Its row
    must show the Project, not one of its chats, and Projects only in the database must show at all."""
    st, phone, _, calls, tmp = env
    _blob(tmp, "p1", {"conversationUuid": "project:chan_01ABCDEF", "sessions": {"sessions": [
        _cloud("session_01Work0000", "Render ads", status="running", bucket="working")]}})
    _db_table(tmp, "000009.ldb", [_db_value(tmp, {"conversationUuid": "project:chan_01ABCDEF", "sessions": {
        "sessions": [_cloud("session_01Coord000", 'Project coordinator ("Recipe Box")')]}})],
        deleted=[_db_value(tmp, {"conversationUuid": "project:chan_01GONE00", "sessions": {
            "sessions": [_cloud("session_01Gone0000", 'Project coordinator ("Gone")')]}})])
    big = "x" * 70000                              # spans three 32 KB log blocks
    _db_log(tmp, "000010.log", [_db_value(tmp, {"conversationUuid": "project:chan_01HELPDK", "sessions": {
        "sessions": [_cloud("session_01Help0000", 'Project coordinator ("Help Desk")', unread=True, summary=big[:10]),
                     _cloud("session_01Ask00000", "Set up access", bucket="blocked", needs="Pick a role",
                            summary=big)]}})])
    h = paired(st, phone)
    st.sessions._scanned = 0
    st.sessions._cloud_at = 0
    got = {(x["title"], x["state"]) for x in phone.get("/api/state", headers=h).json()["sessions"]}
    assert ("Recipe Box", "working") in got        # the chat in a blob file joins its Project from the database
    assert ("Help Desk", "waiting") in got         # a Project only in the database
    assert not any(t in ("Render ads", "Set up access", "Gone") for t, _ in got)
    # the log grows: only the new part is read, and what was read before stays
    log = tmp / "app-db" / "000010.log"
    first = log.read_bytes()
    _db_log(tmp, "000010.log", [b"x"] + [_db_value(tmp, {"conversationUuid": "project:chan_01NEWPRJ", "sessions": {
        "sessions": [_cloud("session_01New00000", 'Project coordinator ("New One")', status="running",
                            bucket="working")]}})])
    log.write_bytes(first + bytes(32768 - len(first) % 32768) + log.read_bytes())
    st.sessions._scanned = 0
    st.sessions._cloud_at = 0
    got = {(x["title"], x["state"]) for x in phone.get("/api/state", headers=h).json()["sessions"]}
    assert ("New One", "working") in got and ("Help Desk", "waiting") in got


def test_cloud_project_sessions_show_with_app_status(env):
    st, phone, _, calls, tmp = env
    (tmp / "popouts.json").write_text(json.dumps({"windows": [
        {"kind": "project", "key": "chan_01ABCDEF", "view": json.dumps({"title": "Recipe Box"})}]}))
    _blob(tmp, "p1", {"conversationUuid": "project:chan_01ABCDEF", "sessions": {"sessions": [
        _cloud("session_01Coord000", 'Project coordinator ("Recipe Box")', unread=True, summary="Video done"),
        _cloud("session_01Work0000", "Render ads", status="running", bucket="working"),
        _cloud("session_01Block000", "Answer Sam", bucket="blocked", needs="Reply to Sam"),
        _cloud("session_01Old00000", "Old thing", ago=3600),
        _cloud("session_01Arch0000", "Archived", status="archived"),
        _cloud("session_01Local000", "On this Mac", env="bridge"),
    ]}})
    h = paired(st, phone)
    st.sessions._scanned = 0
    st.sessions._cloud_at = 0
    s = phone.get("/api/state", headers=h).json()
    got = [(x["id"], x["title"], x["state"], x["where"], x["project"], x["message"]) for x in s["sessions"]]
    assert got == [("session_01Coord000", "Recipe Box", "waiting", "cloud", "project", "Answer Sam: Reply to Sam")]
    assert s["mood"] == "waiting"                            # one row per Project: its most urgent chat
    assert all(x["alert"] == 0 for x in s["sessions"])          # what happened before Desk Deck looked: no chime
    assert st.sessions.open("session_01Coord000")
    assert calls[-1] == ("window", "Claude", "Recipe Box", "claude://code/project/chan_01ABCDEF")
    st.sessions._scanned = 0
    st.sessions._cloud_at = 0
    after = [(x["title"], x["state"], x["prompt"]) for x in phone.get("/api/state", headers=h).json()["sessions"]]
    assert after == [("Recipe Box", "working", "Render ads")]   # opened: read, though the cache still says unread


def test_cloud_session_finishing_chimes_and_dismiss_sticks(env):
    import time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "p2", {"x": [_cloud("session_01Run00000", "Build", status="running", bucket="working")]})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    time.sleep(0.01)
    _blob(tmp, "p2", {"x": [_cloud("session_01Run00000", "Build", bucket="review_ready", unread=True, ago=0)]})
    import os
    f = tmp / "app-cache" / "1" / "08" / "p2"
    os.utime(f, (time.time() + 5, time.time() + 5))                # a new write the reader must notice
    st.sessions.scan(root)
    s = st.sessions.public()[0]
    assert s["state"] == "unread" and s["alert"] > 0
    assert st.sessions.dismiss("session_01Run00000")
    st.sessions.scan(root)
    assert st.sessions.public() == []                            # cleared stays cleared


def test_project_finish_saved_after_you_opened_it_stays_read(env):
    import os, time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "lt", {"conversationUuid": "project:chan_01LATESAVE", "s": [
        _cloud("session_01Late00000", 'Project coordinator ("Late Save")', status="running", bucket="working", ago=600)]})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    with st.sessions._lock:                                     # you open it on the Mac after it really finished
        s = st.sessions.items["session_01Late00000"]
        st.sessions._mark_read(s)
        s["opened_at"] -= 4                                     # a few seconds before the app gets round to saving
    _blob(tmp, "lt", {"conversationUuid": "project:chan_01LATESAVE", "s": [     # the app saves the finish only now,
        _cloud("session_01Late00000", 'Project coordinator ("Late Save")', bucket="completed", unread=True, ago=480)]})
    f = tmp / "app-cache" / "1" / "08" / "lt"                    # stamped with when it really finished
    os.utime(f, (time.time() + 5, time.time() + 5))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert [x["state"] for x in st.sessions.public()] in ([], ["idle"])     # read, not "unread" again


def test_cloud_session_outside_a_project_opens_by_id(env):
    st, _, _, calls, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "c1", {"x": [_cloud("session_01Solo00000", "CSV cleaner", unread=True)]})
    st.sessions.scan(root)
    assert st.sessions.open("session_01Solo00000")
    assert calls[-1] == ("window", "Claude", "", "claude://code/session_01Solo00000")


def _focus(tmp, sid):
    with open(tmp / "claude-main.log", "a") as f:
        f.write(f"2026-12-09 20:00:00 [info] [CCD] LocalSessions.setFocusedSession: sessionId={sid}\n")


def test_session_focused_in_the_app_counts_as_seen(env):
    st, phone, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    _focus(tmp, "local_other")
    _session_file(tmp, "v1", "busy", name="Pizza logo")
    _session_file(tmp, "v2", "busy", name="Desk Deck")
    st.sessions.scan(root)
    _session_file(tmp, "v1", "idle", name="Pizza logo")               # finished: unread
    st.sessions.handle({"session_id": "v2", "hook_event_name": "Notification",
                        "notification_type": "permission_prompt", "message": "Allow Bash?"})
    st.sessions.scan(root)
    assert {x["title"]: x["state"] for x in st.sessions.public()} == {"Desk Deck": "waiting", "Pizza logo": "unread"}
    _focus(tmp, "null")                                               # left the app: nothing is on screen
    st.sessions.scan(root)
    assert {x["title"]: x["state"] for x in st.sessions.public()} == {"Desk Deck": "waiting", "Pizza logo": "unread"}
    _focus(tmp, "local_v1")
    st.sessions.scan(root)
    _focus(tmp, "local_v2")
    st.sessions.scan(root)
    assert {x["title"]: x["state"] for x in st.sessions.public()} == {"Pizza logo": "idle", "Desk Deck": "working"}
    assert phone.post("/admin/api/viewing", json={"window": "x"}).status_code == 403          # Mac only
    assert local.post("/admin/api/viewing", json={"title": "Pizza logo"}).status_code == 200   # page title ignored


def test_focus_log_follows_rotation(env):
    from desk_deck import claude
    _, _, _, _, tmp = env
    log = claude.FocusLog()
    _focus(tmp, "local_a")
    assert log.read() == "local_a"
    (tmp / "claude-main.log").unlink()
    _focus(tmp, "session_01Bbbbbbbb")                                 # the app started a new log file
    assert log.read() == "session_01Bbbbbbbb"


def test_viewing_a_project_window_clears_its_cloud_chat(env):
    st, _, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    (tmp / "popouts.json").write_text(json.dumps({"windows": [
        {"kind": "project", "key": "chan_01ABCDEF", "view": json.dumps({"title": "Garden Planner"})}]}))
    _blob(tmp, "g1", {"conversationUuid": "project:chan_01ABCDEF", "s": [
        _cloud("session_01Gar00000", 'Project coordinator ("Garden Planner")', bucket="blocked", needs="Pick a floor"),
        _cloud("session_01Thr00000", "Weekly pacing", unread=True)]})
    st.sessions.scan(root)
    assert [(x["title"], x["state"]) for x in st.sessions.public()] == [("Garden Planner", "waiting")]
    local.post("/admin/api/viewing", json={"window": "Garden Planner", "title": ""})
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert [(x["title"], x["state"]) for x in st.sessions.public()] == [("Garden Planner", "idle")]


def test_project_finish_we_watched_stays_unread_though_app_clears_its_flag(env):
    import os, time
    st, _, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    (tmp / "popouts.json").write_text(json.dumps({"windows": [
        {"kind": "project", "key": "chan_01ABCDEF", "view": json.dumps({"title": "Trip Planner"})}]}))
    coord = 'Project coordinator ("Trip Planner")'
    f = tmp / "app-cache" / "1" / "08" / "ea"
    _blob(tmp, "ea", {"conversationUuid": "project:chan_01ABCDEF", "s": [_cloud("session_01Trip00000", coord,
                                                                               status="running", bucket="working")]})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    _blob(tmp, "ea", {"conversationUuid": "project:chan_01ABCDEF", "s": [_cloud("session_01Trip00000", coord,
                                                                               unread=False, ago=0, summary="Done")]})
    os.utime(f, (time.time() + 5, time.time() + 5))
    st.sessions.scan(root)
    s = st.sessions.public()[0]
    assert (s["state"], s["message"]) == ("unread", "Done") and s["alert"] > 0
    os.utime(f, (time.time() + 10, time.time() + 10))
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "unread"              # stays unread while the app's flag is off
    local.post("/admin/api/viewing", json={"window": "Trip Planner"})
    os.utime(f, (time.time() + 15, time.time() + 15))
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "idle"


def test_reply_finishing_on_screen_is_not_unread(env):
    st, _, _, _, tmp = env
    _focus(tmp, "local_host1")
    st.sessions.handle({"session_id": "q1", "hook_event_name": "UserPromptSubmit", "prompt": "ok"},
                       entry="claude-desktop", host_session="local_host1")
    st.sessions.handle({"session_id": "q1", "hook_event_name": "Stop"}, entry="claude-desktop", host_session="local_host1")
    s = st.sessions.public()[0]
    assert s["state"] == "idle" and not s.get("alert")
    _focus(tmp, "null")                                               # looked away: next finish is news
    st.sessions.handle({"session_id": "q1", "hook_event_name": "UserPromptSubmit", "prompt": "ok"})
    st.sessions.handle({"session_id": "q1", "hook_event_name": "Stop"})
    assert st.sessions.public()[0]["state"] == "unread"


def test_chat_left_selected_in_main_window_is_news_while_you_work_in_another_window(env):
    """The app's focus log keeps naming the chat picked in the main window while you work in a Project window or
    another app. Once Desk Deck Helper reports the window in front, that report decides what is on screen."""
    st, _, local, _, tmp = env
    _focus(tmp, "local_host1")                                        # picked in the main window earlier
    local.post("/admin/api/viewing", json={"window": "Claude", "url": "https://claude.ai/epitaxy/local_host1"})
    st.sessions.handle({"session_id": "q1", "hook_event_name": "UserPromptSubmit", "prompt": "ok"},
                       entry="claude-desktop", host_session="local_host1")
    st.sessions.handle({"session_id": "q1", "hook_event_name": "Stop"}, entry="claude-desktop", host_session="local_host1")
    assert st.sessions.public()[0]["state"] == "idle"                 # on screen in the main window: read
    local.post("/admin/api/viewing", json={"window": "Recipe Box",       # now in a Project's own window
                                          "url": "https://claude.ai/project/chan_01ABCDEF"})
    st.sessions.handle({"session_id": "q1", "hook_event_name": "UserPromptSubmit", "prompt": "ok"})
    st.sessions.handle({"session_id": "q1", "hook_event_name": "Stop"})
    st.sessions.scan(tmp / "claude" / "sessions")
    assert st.sessions.public()[0]["state"] == "unread"               # the focus log still names it: not read
    local.post("/admin/api/viewing", json={"window": "", "url": ""})   # Claude went to the background
    st.sessions.scan(tmp / "claude" / "sessions")
    assert st.sessions.public()[0]["state"] == "unread"
    local.post("/admin/api/viewing", json={"window": "Claude", "url": "https://claude.ai/epitaxy/local_host1"})
    assert st.sessions.public()[0]["state"] == "idle"                 # back on it in the main window


def test_read_cloud_session_stays_read_after_restart(env):
    from desk_deck import claude
    st, _, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "j1", {"s": [_cloud("session_01Sam000000", "Answer Sam", bucket="blocked", needs="Pick one")]})
    marks = tmp / "seen.json"
    a = claude.Sessions(marks)
    a.scan(root)
    assert a.public()[0]["state"] == "waiting"
    a.dismiss("session_01Sam000000")
    b = claude.Sessions(marks)                                         # Desk Deck restarted
    b.scan(root)
    assert b.public()[0]["state"] == "idle"


def test_button_editor_saves_valid_buttons_only(env):
    st, phone, local, _, tmp = env
    assert local.get("/admin/api/buttons").json()["buttons"][0]["label"] == "Teams"
    new = [{"label": "Mail", "type": "app", "app": "Mail", "badge": True},
           {"label": "Docs", "type": "url", "url": "https://example.com", "badge": True},
           {"label": "", "type": "shortcut", "shortcut": "Morning"}]
    assert local.put("/admin/api/buttons", json={"buttons": new}).status_code == 200
    saved = json.loads((tmp / "home" / "config.json").read_text())
    assert saved["buttons"] == [{"label": "Mail", "type": "app", "app": "Mail", "badge": True},
                                {"label": "Docs", "type": "url", "url": "https://example.com"},
                                {"type": "shortcut", "shortcut": "Morning"}]
    assert saved["port"] == 8770                                         # other settings kept
    labels = [b["label"] for b in st.cfg.buttons]
    assert labels == ["Mail", "Docs", "Morning"]
    bad = local.put("/admin/api/buttons", json={"buttons": [{"label": "x", "type": "url", "url": "file:///etc"}]})
    assert bad.status_code == 400 and "https://" in bad.json()["error"]
    assert [b["label"] for b in st.cfg.buttons] == labels               # nothing written
    assert local.put("/admin/api/buttons", json={"buttons": [{"type": "shell", "cmd": "rm"}]}).status_code == 400
    assert local.put("/admin/api/buttons", json={"buttons": new * 11}).status_code == 400
    assert phone.put("/admin/api/buttons", json={"buttons": []}).status_code == 403        # phones never edit
    assert local.put("/admin/api/buttons", json={"buttons": []},
                     headers={"Origin": "https://evil.example"}).status_code == 403


def test_shortcut_list(env, monkeypatch):
    from desk_deck import mac
    _, _, local, _, _ = env
    monkeypatch.setattr(mac, "shortcut_names", lambda: ["Morning", "Standup"])
    assert local.get("/admin/api/shortcuts").json() == {"shortcuts": ["Morning", "Standup"]}


def test_scan_to_pair_puts_code_in_page_and_manifest(env):
    st, phone, local, _, _ = env
    code = local.post("/admin/api/code").json()["code"]
    s = local.get("/admin/api/status").json()
    assert s["pair_url"] == f"http://192.168.1.50:8770/?pair={code}"
    page = phone.get(f"/?pair={code}")
    assert f'href="/manifest.webmanifest?pair={code}"' in page.text
    assert phone.get(f"/manifest.webmanifest?pair={code}").json()["start_url"] == f"/?pair={code}"
    assert phone.get("/manifest.webmanifest").json()["start_url"] == "/"
    bad = phone.get('/?pair="><script>')                                  # only 6 digits are ever put in the page
    assert "<script>" not in bad.text.split("</head>")[0] and "?pair=" not in bad.text
    assert phone.get("/manifest.webmanifest?pair=12345x").json()["start_url"] == "/"
    assert phone.post("/api/pair", json={"code": code, "name": "iPhone"}).status_code == 200
    assert local.get("/admin/api/status").json()["pair_url"] == "http://192.168.1.50:8770/"   # used: plain address


def test_phone_link_uses_the_macs_local_name_and_accepts_it(env):
    from fastapi.testclient import TestClient
    st, phone, local, _, _ = env
    st.local = "deskmac.local"
    s = local.get("/admin/api/status").json()
    assert s["phone_url"] == "http://deskmac.local:8770/" and s["ip_url"] == "http://192.168.1.50:8770/"
    by_name = TestClient(phone.app, base_url="http://deskmac.local:8770", client=("192.168.1.77", 50000))
    by_ip = phone
    headers = paired(st, by_ip)
    assert by_name.get("/api/state", headers=headers).status_code == 200            # the name works like the IP
    other = TestClient(phone.app, base_url="http://evil.example:8770", client=("192.168.1.77", 50000))
    assert other.get("/api/state", headers=headers).status_code == 403             # anything else is still refused


def test_health_reports_what_desk_deck_can_see(env):
    st, _, local, _, tmp = env
    h = {r["name"]: r["state"] for r in local.get("/admin/api/status").json()["health"]}
    assert h["Claude app sessions"] == "off" and h["Project chats"] == "off" and h["Seen in the Claude app"] == "off"
    (tmp / "app-cache").mkdir(parents=True, exist_ok=True)
    (tmp / "app-cache" / "1" / "08").mkdir(parents=True, exist_ok=True)
    (tmp / "app-cache" / "1" / "08" / "bad").write_bytes(b"\xff\x11\x02garbage session_status")
    (tmp / "claude-main.log").write_text("2026-12-09 [info] something else\n")
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    h = {r["name"]: r["state"] for r in local.get("/admin/api/status").json()["health"]}
    assert h["Project chats"] == "warn"
    assert h["Seen in the Claude app"] == "off"           # newer Claude apps don't log focus: not a fault
    assert h["Claude Code sessions"] == "ok"
    st.sessions.viewing("Claude", "Claude", "https://claude.ai/code/local_x")
    h = {r["name"]: r["state"] for r in local.get("/admin/api/status").json()["health"]}
    assert h["Seen in the Claude app"] == "ok"            # Desk Deck Helper reports what is on screen
    st.sessions.page_reports = 0
    _focus(tmp, "local_x")
    st.sessions.scan(root)
    h = {r["name"]: r["state"] for r in local.get("/admin/api/status").json()["health"]}
    assert h["Seen in the Claude app"] == "ok"
    s = local.get("/admin/api/status").json()
    assert s["version"] and "macos" in s


def test_project_page_address_marks_the_whole_project_read(env):
    import os, time
    st, _, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    coord = 'Project coordinator ("Bake Sale")'
    f = tmp / "app-cache" / "1" / "08" / "bs"
    _blob(tmp, "bs", {"conversationUuid": "project:chan_01BAKESALE", "s": [
        _cloud("session_01Bake00000", coord, unread=True), _cloud("session_01Flyer0000", "Make a flyer", unread=True)]})
    st.sessions.scan(root)
    assert [(x["id"], x["state"]) for x in st.sessions.public()] == [("session_01Bake00000", "unread")]
    local.post("/admin/api/viewing", json={"window": "Claude", "url": "https://claude.ai/project/chan_01BAKESALE"})
    os.utime(f, (time.time() + 5, time.time() + 5))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "idle"                # read, though the cache still says unread
    # while the Project is on screen a task finishing there is not news
    _blob(tmp, "bs", {"conversationUuid": "project:chan_01BAKESALE", "s": [
        _cloud("session_01Bake00000", coord), _cloud("session_01Flyer0000", "Make a flyer", status="running",
                                                     bucket="working", ago=0)]})
    os.utime(f, (time.time() + 10, time.time() + 10))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    _blob(tmp, "bs", {"conversationUuid": "project:chan_01BAKESALE", "s": [
        _cloud("session_01Bake00000", coord), _cloud("session_01Flyer0000", "Make a flyer", ago=0)]})
    os.utime(f, (time.time() + 15, time.time() + 15))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "idle"
    # Claude went to the background: the next finish is news again
    local.post("/admin/api/viewing", json={"window": "", "url": ""})
    time.sleep(1.1)                                                   # past the read mark's 1 s margin
    _blob(tmp, "bs", {"conversationUuid": "project:chan_01BAKESALE", "s": [
        _cloud("session_01Bake00000", coord), _cloud("session_01Flyer0000", "Make a flyer", status="running",
                                                     bucket="working", ago=0)]})
    os.utime(f, (time.time() + 20, time.time() + 20))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    _blob(tmp, "bs", {"conversationUuid": "project:chan_01BAKESALE", "s": [
        _cloud("session_01Bake00000", coord), _cloud("session_01Flyer0000", "Make a flyer", ago=0, summary="Flyer ready")]})
    os.utime(f, (time.time() + 25, time.time() + 25))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    row = st.sessions.public()[0]
    assert (row["state"], row["message"]) == ("unread", "Make a flyer: Flyer ready") and row["alert"] > 0


def test_coordinator_page_by_session_address_counts_for_its_project(env):
    st, _, local, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "cs", {"conversationUuid": "project:chan_01CHOIRXX", "s": [
        _cloud("session_01Choir0000", 'Project coordinator ("Choir")'),
        _cloud("session_01Robe00000", "Order robes", bucket="blocked", needs="Pick a size")]})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "waiting"
    local.post("/admin/api/viewing", json={"url": "https://claude.ai/code/local_abc"})     # a Code-tab page: not it
    assert st.sessions.public()[0]["state"] == "waiting"
    local.post("/admin/api/viewing", json={"url": "https://claude.ai/code/session_01Choir0000"})
    assert st.sessions.public()[0]["state"] == "idle"


def test_clearing_a_project_row_clears_all_its_tasks(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "dl", {"conversationUuid": "project:chan_01DELIVER", "s": [
        _cloud("session_01Deli00000", 'Project coordinator ("Deliveries")', unread=True),
        _cloud("session_01Van000000", "Book a van", unread=True)]})
    st.sessions.scan(root)
    assert len(st.sessions.public()) == 1
    assert st.sessions.dismiss("session_01Deli00000")
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert st.sessions.public() == []


def test_project_you_just_messaged_shows_working_over_an_old_task_that_needs_you(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "it", {"conversationUuid": "project:chan_01HELPDESK", "s": [
        _cloud("session_01Help00000", 'Project coordinator ("Help Desk")', status="running", bucket="working", ago=5),
        _cloud("session_01Ask000000", "Answer the printer question", bucket="blocked", needs="Reply", ago=5400)]})
    st.sessions.scan(root)
    row = st.sessions.public()[0]
    assert (row["title"], row["state"]) == ("Help Desk", "working")


def test_project_thread_running_on_this_mac_joins_its_project_row(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _blob(tmp, "gd", {"conversationUuid": "project:chan_01GARDEN00", "s": [
        _cloud("session_01Gard00000", 'Project coordinator ("Garden Planner")', ago=5)]})
    _app_rec(tmp, "t1", turn=True, cwd="/Users/x/Projects/Garden", thread=True)
    _app_rec(tmp, "solo", turn=True, title="Fix the gate", cwd="/Users/x/Projects/Gate")
    log = tmp / "claude" / "projects" / "-Users-x-Projects-Garden" / "t1.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({"type": "attachment", "content": '## Where you are\n\nProject: "Garden Planner" '
                                                                 '(id: `chan_01GARDEN00`)\nVisibility: private.'}) + "\n")
    st.sessions.scan(root)
    rows = st.sessions.public()
    assert sorted(r["title"] for r in rows) == ["Fix the gate", "Garden Planner"]        # the thread joined its Project
    garden = next(r for r in rows if r["title"] == "Garden Planner")
    assert garden["state"] == "working" and garden["id"] == "session_01Gard00000"
    assert garden["message"].startswith("Task on this Mac")
    assert st.sessions.dismiss(garden["id"])                                              # clears as one
    assert [r["title"] for r in st.sessions.public()] == ["Fix the gate"]


def test_project_thread_without_a_project_header_stays_its_own_row(env):
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    _app_rec(tmp, "t2", turn=True, title="Sort seeds", thread=True)                     # no transcript yet
    st.sessions.scan(root)
    assert [r["title"] for r in st.sessions.public()] == ["Sort seeds"]


def test_session_that_finished_on_its_own_before_first_sight_is_unread(env):
    import time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    _app_rec(tmp, "old1", title="Seen earlier", edge=now - 60_000, focused=now - 30_000)      # opened since: idle
    _app_rec(tmp, "old2", title="Weekly report", edge=now - 60_000)                           # never opened: unread
    st.sessions.scan(root)
    got = {x["title"]: (x["state"], x["alert"]) for x in st.sessions.public()}
    assert got == {"Seen earlier": ("idle", 0), "Weekly report": ("unread", 0)}               # was there: no chime
    _app_rec(tmp, "new1", title="Scheduled cleanup", edge=now)          # started and finished between two looks
    st.sessions._scanned = 0
    st.sessions.scan(root)
    s = next(x for x in st.sessions.public() if x["title"] == "Scheduled cleanup")
    assert s["state"] == "unread" and s["alert"] > 0


# ---------- updates ----------

def test_version_compare():
    from desk_deck.updates import newer, version_tuple
    assert version_tuple("v1.2.3") == (1, 2, 3) and version_tuple("nope") == ()
    assert newer("1.0.2", "1.0.1") and newer("v1.1", "1.0.9") and newer("2.0.0", "1.9.9")
    assert not newer("1.0.1", "1.0.1") and not newer("1.0", "1.0.0") and not newer("", "1.0.0")


def test_update_check_and_auto_setting(env):
    import time
    from desk_deck import __version__
    st, _, local, _, _ = env
    u = st.updates
    u.slug = "someone/desk-deck"
    answers = [{"version": "99.0.0", "url": "https://github.com/someone/desk-deck/releases/tag/v99.0.0"}]

    def fake(slug):
        if not answers:
            raise OSError("offline")
        return answers.pop(0)
    u.fetch = fake
    s = local.get("/admin/api/update").json()
    assert (s["current"], s["available"], s["auto"]) == (__version__, False, True)
    s = local.post("/admin/api/update/check").json()
    assert s["available"] and s["latest"] == "99.0.0" and s["url"].endswith("v99.0.0") and s["error"] == ""
    s = local.post("/admin/api/update/check").json()                          # offline: keeps the last answer
    assert s["available"] and s["error"] == "Couldn't reach GitHub."
    assert local.get("/admin/api/status").json()["update"]["latest"] == "99.0.0"
    # daily check: only when switched on and a day has passed
    assert not u.maybe_check()
    u.data["checked"] = time.time() - 2 * 86400
    assert local.put("/admin/api/update/auto", json={"auto": False}).json()["auto"] is False
    assert not u.maybe_check()
    assert local.put("/admin/api/update/auto", json={"auto": "yes"}).status_code == 400
    local.put("/admin/api/update/auto", json={"auto": True})
    answers.append({"version": "0.0.1", "url": ""})
    assert u.maybe_check()
    for _ in range(100):
        if not u._checking:
            break
        time.sleep(0.01)
    assert u.status()["available"] is False
    from desk_deck.updates import Updates
    assert Updates(u.path).data["auto"] is True                              # the setting is kept across restarts


def _git(cwd, *args):
    import subprocess
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def test_update_only_runs_on_a_clean_checkout_that_follows_github(env, monkeypatch, tmp_path):
    from desk_deck import updates
    st, _, local, _, _ = env
    u = st.updates
    u.data["latest"] = "99.0.0"
    started = []
    monkeypatch.setattr(updates, "_spawn", lambda args, **kw: started.append(args) or type(
        "P", (), {"poll": lambda self: None})())
    plain = tmp_path / "download"
    plain.mkdir()
    monkeypatch.setattr(updates, "REPO", plain)
    r = local.post("/admin/api/update/install")
    assert r.status_code == 409 and "isn't a git checkout" in r.json()["error"]
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    (repo / "a.txt").write_text("1")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "checkout", "-qb", "mine")
    monkeypatch.setattr(updates, "REPO", repo)
    u._block = ("", 0.0)
    assert "doesn't follow GitHub" in local.post("/admin/api/update/install").json()["error"]
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-q", "--set-upstream-to=origin/main")
    u.slug = "someone/desk-deck"
    assert "doesn't come from github.com/someone/desk-deck" in local.post("/admin/api/update/install").json()["error"]
    _git(repo, "remote", "set-url", "origin", "https://github.com/someone/desk-deck.git")   # never fetched here
    (repo / "a.txt").write_text("2")
    assert "local changes" in local.post("/admin/api/update/install").json()["error"]
    _git(repo, "checkout", "-q", "--", "a.txt")
    assert local.post("/admin/api/update/install").json() == {"ok": True}
    assert started and started[0][-4:] == ["update", "--from-app", "--to", "99.0.0"]
    assert local.get("/admin/api/update").json()["running"] is True
    assert "already running" in local.post("/admin/api/update/install").json()["error"]
    u.data["latest"] = "0.0.1"
    u._proc = None
    assert "up to date" in local.post("/admin/api/update/install").json()["error"]


def test_update_result_shows_in_settings(env):
    from desk_deck.updates import write_result
    st, _, local, _, _ = env
    assert local.get("/admin/api/update").json()["result"] is None
    write_result(True, "Updated to 1.2.0.", "1.2.0")
    r = local.get("/admin/api/update").json()["result"]
    assert (r["ok"], r["message"], r["version"]) == (True, "Updated to 1.2.0.", "1.2.0")


def test_update_command_moves_to_the_tag_and_finishes_after_a_failure(env, monkeypatch, tmp_path):
    import sys
    import pytest
    from desk_deck import cli, helper, updates
    from desk_deck.config import home
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    init = repo / "src" / "desk_deck" / "__init__.py"
    init.parent.mkdir(parents=True)
    for v in ("1.0.0", "2.0.0"):
        init.write_text(f'__version__ = "{v}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", v)
        _git(repo, "tag", "-a", f"v{v}", "-m", v)
    _git(repo, "push", "-q", "--tags", "origin", "HEAD:main")
    _git(repo, "reset", "-q", "--hard", "v1.0.0")                       # this copy is still on 1.0.0
    _git(repo, "branch", "-q", "--set-upstream-to=origin/main")
    monkeypatch.setattr(updates, "REPO", repo)
    monkeypatch.setattr(updates, "repo_slug", lambda: "")
    monkeypatch.setattr(helper, "APP", tmp_path / "no-helper.app")
    monkeypatch.setattr(cli, "PLIST", tmp_path / "no-login-item.plist")
    monkeypatch.setattr(sys, "argv", ["desk-deck", "update", "--from-app", "--to", "2.0.0"])
    result = lambda: json.loads((home() / "update-result.json").read_text())
    monkeypatch.setattr(updates, "find_uv", lambda: "/usr/bin/false")      # installing dependencies fails
    with pytest.raises(SystemExit):
        cli.update()
    assert result()["ok"] is False and "Update again to finish" in result()["message"]
    assert updates.checkout_version() == "2.0.0" and (home() / "update-pending").exists()
    monkeypatch.setattr(updates, "find_uv", lambda: "/usr/bin/true")
    cli.update()                                                          # the retry finishes the job
    assert (result()["ok"], result()["message"]) == (True, "Updated to 2.0.0.")
    assert not (home() / "update-pending").exists()
    cli.update()
    assert result()["message"] == "Already up to date."


def test_cloud_session_left_running_with_an_idle_worker_counts_as_finished(env):
    import os, time
    st, _, _, _, tmp = env
    root = tmp / "claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    f = tmp / "app-cache" / "1" / "08" / "wk"
    _blob(tmp, "wk", {"x": [_cloud("session_01Wrk000000", "Answer Pat", status="running", bucket="working", ago=0)]})
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"
    # the app saves the session still "running" but with nothing working on it
    _blob(tmp, "wk", {"x": [_cloud("session_01Wrk000000", "Answer Pat", status="running", bucket=None, ago=30,
                                   worker="idle")]})
    os.utime(f, (time.time() + 5, time.time() + 5))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    assert st.sessions.public()[0]["state"] == "working"          # may just be starting: give it a minute
    _blob(tmp, "wk", {"x": [_cloud("session_01Wrk000000", "Answer Pat", status="running", bucket=None, ago=600,
                                   worker="idle")]})
    os.utime(f, (time.time() + 10, time.time() + 10))
    st.sessions._cloud_at = 0
    st.sessions.scan(root)
    s = st.sessions.public()[0]
    assert s["state"] == "unread" and s["alert"] > 0               # finished while we watched


def test_uninstall_from_settings_runs_the_command_in_its_own_process(env, monkeypatch):
    import sys
    from desk_deck import updates
    st, phone, admin, _, _ = env
    started = []
    monkeypatch.setattr(updates, "_spawn", lambda cmd, **kw: started.append((cmd, kw.get("start_new_session"))))
    assert admin.post("/admin/api/uninstall", json={"all": False}).status_code == 200
    assert admin.post("/admin/api/uninstall", json={"all": True}).status_code == 200
    assert admin.post("/admin/api/uninstall", json={"all": "yes"}).status_code == 400
    assert phone.post("/admin/api/uninstall", json={"all": True}).status_code == 403     # only from this Mac
    assert started == [([sys.executable, "-m", "desk_deck", "uninstall"], True),
                       ([sys.executable, "-m", "desk_deck", "uninstall", "--all"], True)]


def test_health_looks_at_project_chats_without_the_phone(env):
    """Settings must show the Project chats that are there even when no phone has asked lately (the cache is only
    read on a scan, and scans used to come from the phone alone)."""
    st, _, local, _, tmp = env
    _blob(tmp, "p1", {"conversationUuid": "project:chan_01HEALTH", "s": [_cloud("session_01Health000", "Write notes")]})
    rows = {r["name"]: r["detail"] for r in local.get("/admin/api/status").json()["health"]}
    assert rows["Project chats"] == "Reads the Claude app's cache: 1 recent chat"


def test_probe_warnings_are_kept_out_of_the_log(caplog):
    import logging
    from desk_deck import cli
    cli.quiet_probes()
    log = logging.getLogger("uvicorn.error")
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        log.warning("Invalid HTTP request received.")
        log.warning("Something real went wrong")
    assert [r.getMessage() for r in caplog.records] == ["Something real went wrong"]


def test_last_seen_survives_a_restart(env):
    import time
    st, phone, _, _, _ = env
    headers = paired(st, phone)
    dev = st.devices.data["devices"][0]
    dev["last_seen"] = time.time() - 9 * 86400
    st.devices._save()
    assert phone.get("/api/state", headers=headers).status_code == 200
    again = config.Devices()
    assert time.time() - again.public()[0]["last_seen"] < 60
