"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  // The Home Screen app can report a stale, shorter height after rotating; size the deck from the real one.
  const fitHeight = () => {
    const html = document.documentElement;
    html.style.setProperty("--app-h", `${window.innerHeight}px`);
    // Which side the Dynamic Island is on in landscape: 90 = turned counterclockwise (top of the phone on the left).
    const turn = typeof window.orientation === "number" ? window.orientation : null;
    html.classList.toggle("island-left", turn === 90);
    html.classList.toggle("island-right", turn === -90);
  };
  fitHeight();
  addEventListener("resize", fitHeight);
  addEventListener("orientationchange", () => setTimeout(fitHeight, 300));
  const POLL_MS = 2000;
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch {} },
    del(k) { try { localStorage.removeItem(k); } catch {} },
  };
  let token = store.get("dd.token");

  // ---------- small helpers ----------
  let toastTimer;
  function toast(msg) {
    const t = $("toast");
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove("show"), 2200);
  }

  async function api(path, opts = {}) {
    const ctl = new AbortController();                       // a sleeping Mac or dropped Wi-Fi must not hang polling
    const t = setTimeout(() => ctl.abort(), 5000);
    try {
      const r = await fetch(path, { ...opts, signal: ctl.signal, headers: { "X-Token": token || "", ...(opts.headers || {}) }, cache: "no-store" });
      if (r.status === 401) { unpair(); throw new Error("not paired"); }
      return r;
    } finally { clearTimeout(t); }
  }

  // ---------- sound (iOS only plays audio after a tap, so the first tap unlocks it) ----------
  let audio;
  function unlockAudio() {
    if (!audio) { try { audio = new (window.AudioContext || window.webkitAudioContext)(); } catch {} }
    if (audio && audio.state !== "running") audio.resume().catch(() => {});
  }
  document.addEventListener("pointerdown", unlockAudio, { passive: true });
  function chime(notes = [880, 1320]) {
    if (!audio) return;
    const t0 = audio.currentTime;
    notes.forEach((f, i) => {
      const o = audio.createOscillator(), g = audio.createGain();
      o.type = "sine"; o.frequency.value = f;
      g.gain.setValueAtTime(0.0001, t0 + i * 0.18);
      g.gain.exponentialRampToValueAtTime(0.25, t0 + i * 0.18 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + i * 0.18 + 0.5);
      o.connect(g).connect(audio.destination);
      o.start(t0 + i * 0.18); o.stop(t0 + i * 0.18 + 0.55);
    });
  }

  // ---------- keep the screen on while the page is visible ----------
  let wakeLock;
  async function keepAwake() {
    try { if ("wakeLock" in navigator && document.visibilityState === "visible" && !wakeLock) {
      wakeLock = await navigator.wakeLock.request("screen");
      wakeLock.addEventListener("release", () => { wakeLock = null; });
    } } catch {}
  }
  document.addEventListener("visibilitychange", () => { keepAwake(); if (document.visibilityState === "visible") poll(); });
  document.addEventListener("pointerdown", keepAwake, { passive: true });

  // ---------- clock ----------
  function tick() {
    const d = new Date();
    $("time").textContent = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    $("date").textContent = d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
  }

  // ---------- pairing ----------
  function showPair() { $("deck").hidden = true; $("pair").hidden = false; }
  function showDeck() { $("pair").hidden = true; $("deck").hidden = false; }
  function unpair() { token = null; store.del("dd.token"); showPair(); }
  const deviceName = () => /iPad/.test(navigator.userAgent) ? "iPad" : /iPhone/.test(navigator.userAgent) ? "iPhone" : "Phone";
  async function pairWith(code) {
    $("pairErr").textContent = "";
    try {
      const r = await fetch("/api/pair", { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ code, name: deviceName() }) });
      if (!r.ok) { $("pairErr").textContent = "That code didn't work. Make a new one on the Mac and try again."; return false; }
      token = (await r.json()).token;
      store.set("dd.token", token);
      $("pairCode").value = "";
      showDeck(); poll();
      return true;
    } catch { $("pairErr").textContent = "Can't reach the Mac. Same Wi-Fi? Is Desk Deck running?"; return false; }
  }
  $("pairForm").addEventListener("submit", (e) => { e.preventDefault(); pairWith($("pairCode").value.trim()); });

  // Scan to pair: the QR code on the Mac opens /?pair=<code>. A Home Screen app on iPhone/iPad keeps its own storage,
  // separate from Safari, so in Safari we only explain the next step and leave the one-time code for the Home Screen
  // app (its start link carries the code). Anywhere else the browser pairs right away.
  const scanned = (new URLSearchParams(location.search).get("pair") || "").match(/^[0-9]{6}$/)?.[0] || "";
  const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
  function startPairing() {
    if (scanned && (standalone || !ios)) {
      history.replaceState(null, "", "/");
      showPair();
      $("pairCode").value = scanned;
      pairWith(scanned);
    } else if (scanned) {
      $("pairMsg").innerHTML = "Almost there. Tap <b>Share</b>, then <b>Add to Home Screen</b>, then open <b>Desk Deck</b> from your Home Screen. It pairs itself.";
      $("pairForm").hidden = true;
      showPair();
    } else showPair();
  }

  // ---------- app buttons ----------
  const icons = new Map();      // button id -> object URL (or "" when the app has no icon); ids are stable per app
  let buttonsKey = "";
  async function loadIcon(b, holder) {
    if (b.type !== "app") return;
    if (!icons.has(b.id)) {
      icons.set(b.id, "");
      try {
        const r = await api(`/api/icon/${encodeURIComponent(b.id)}`);
        if (r.status === 200) icons.set(b.id, URL.createObjectURL(await r.blob()));
      } catch {}
    }
    const url = icons.get(b.id);
    if (url) { const img = new Image(); img.alt = ""; img.src = url; holder.replaceWith(img); }
  }
  function glyph(b) {
    const g = document.createElement("div");
    g.className = "glyph";
    g.textContent = b.type === "url" ? "↗" : b.type === "shortcut" ? "⚡" : (b.label[0] || "?").toUpperCase();
    return g;
  }
  function renderButtons(buttons) {
    const key = JSON.stringify(buttons.map((b) => [b.id, b.label, b.type]));
    const box = $("apps");
    if (key !== buttonsKey) {
      buttonsKey = key;
      const slots = Math.max(9, Math.ceil(buttons.length / 3) * 3) - buttons.length;   // pad to a full 3x3 (landscape only)
      const ghosts = Array.from({ length: slots }, () => {
        const g = document.createElement("div"); g.className = "tile ghost"; g.setAttribute("aria-hidden", "true"); return g;
      });
      box.replaceChildren(...buttons.map((b) => {
        const el = document.createElement("button");
        el.className = "tile"; el.dataset.id = b.id;
        const g = glyph(b), label = document.createElement("span");
        label.className = "label"; label.textContent = b.label;
        el.append(g, label);
        el.addEventListener("click", () => press(b, el));
        loadIcon(b, g);
        return el;
      }), ...ghosts);
    }
    for (const b of buttons) {
      const el = box.querySelector(`[data-id="${CSS.escape(b.id)}"]`);
      if (!el) continue;
      let badge = el.querySelector(".badge");
      const n = b.badge && b.badge !== "0" ? b.badge : "";
      if (n && !badge) { badge = document.createElement("span"); badge.className = "badge"; el.append(badge); }
      if (badge) { if (n) badge.textContent = n.length > 3 ? "99+" : n; else badge.remove(); }
      el.setAttribute("aria-label", b.label + (n ? `, ${n} unread` : ""));
    }
  }
  async function press(b, el) {
    el.classList.add("pressed");
    setTimeout(() => el.classList.remove("pressed"), 300);
    try {
      const r = await api(`/api/press/${encodeURIComponent(b.id)}`, { method: "POST" });
      if (!r.ok) toast("That button didn't work");
    } catch { toast("Can't reach the Mac"); }
  }

  // ---------- Claude sessions ----------
  let lastAlert = null;           // highest alert number already announced (null until the first poll)
  let pageVer = null;
  const STATE_TEXT = { working: "working", unread: "finished", waiting: "needs you", idle: "idle" };

  // ---------- the Claude mascot: one pixel creature, its mood set by a class (working / waiting / unread / idle) ----------
  const MASCOT = `<svg viewBox="-1 -5 14 14" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">
    <g class="bob">
      <rect class="body" x="1" y="0" width="10" height="4"/><rect class="body" x="0" y="4" width="12" height="2"/>
      <rect class="body" x="1" y="6" width="10" height="1"/>
      <g class="legA"><rect class="body" x="1" y="7" width="1" height="2"/><rect class="body" x="8" y="7" width="1" height="2"/></g>
      <g class="legB"><rect class="body" x="3" y="7" width="1" height="2"/><rect class="body" x="10" y="7" width="1" height="2"/></g>
      <rect class="eye" x="2" y="1" width="1" height="1"/><rect class="eye" x="9" y="1" width="1" height="1"/>
      <rect class="lid" x="2" y="1.6" width="1.2" height="0.4"/><rect class="lid" x="8.8" y="1.6" width="1.2" height="0.4"/>
    </g>
    <g class="bang"><rect x="11" y="-5" width="1.2" height="2.6"/><rect x="11" y="-1.8" width="1.2" height="1"/></g>
    <g class="zz"><rect x="10" y="-4.4" width="2.4" height="0.6"/><rect x="11.4" y="-3.8" width="0.8" height="0.6"/>
      <rect x="10.6" y="-3.2" width="0.8" height="0.6"/><rect x="10" y="-2.6" width="2.4" height="0.6"/></g>
    <circle class="dot" cx="11.6" cy="-2" r="1.5"/>
  </svg>`;
  function setMascot(el, mood) {
    if (!el.firstElementChild) el.innerHTML = MASCOT;
    for (const m of ["working", "waiting", "unread", "idle"]) el.classList.toggle(m, m === mood);
  }
  const MOOD_TEXT = {
    waiting: (n) => `${n} need${n === 1 ? "s" : ""} you`,
    unread: (n) => `${n} finished, not seen yet`,
    working: (n) => `Working on ${n}`,
    idle: () => "All quiet",
  };
  function ago(ts) {
    const s = Math.max(0, Date.now() / 1000 - (ts || Date.now() / 1000));
    return s < 60 ? "now" : s < 3600 ? `${Math.floor(s / 60)}m` : `${Math.floor(s / 3600)}h`;
  }
  const rows = new Map();          // session id -> row element, updated in place so taps never land on a replaced node
  function sessionRow(id) {
    const el = document.createElement("div");
    el.className = "sess"; el.setAttribute("role", "button");
    el.innerHTML = '<div class="mascot small"></div><div class="sess-body"><div class="name"></div><div class="state"></div><div class="msg"></div></div><button class="x" aria-label="Clear">×</button>';
    el.querySelector(".x").addEventListener("click", async (e) => {
      e.stopPropagation();
      try { await api(`/api/session/${encodeURIComponent(id)}/dismiss`, { method: "POST" }); poll(); } catch {}
    });
    el.addEventListener("click", async () => {
      try { const r = await api(`/api/session/${encodeURIComponent(id)}/open`, { method: "POST" }); toast(r.ok ? "Switched on the Mac" : "Session is gone"); poll(); } catch { toast("Can't reach the Mac"); }
    });
    return el;
  }
  function renderSessions(sessions, mood) {
    const box = $("sessions");
    const newOnes = lastAlert === null ? [] : sessions.filter((s) => (s.alert || 0) > lastAlert);
    lastAlert = Math.max(lastAlert || 0, ...sessions.map((s) => s.alert || 0));
    const count = (st) => sessions.filter((s) => s.state === st).length;
    setMascot($("mascot"), mood);
    $("mood").textContent = MOOD_TEXT[mood](count(mood));
    const attention = count("waiting") + count("unread");
    $("ccCount").textContent = attention ? String(attention) : "";
    for (const [id, el] of rows) if (!sessions.some((s) => s.id === id)) { el.remove(); rows.delete(id); }
    if (!sessions.length) {
      if (!box.querySelector(".empty")) box.innerHTML = '<p class="empty">No open Claude Code sessions.</p>';
      return;
    }
    box.querySelector(".empty")?.remove();
    sessions.forEach((s, i) => {
      let el = rows.get(s.id);
      if (!el) { el = sessionRow(s.id); rows.set(s.id, el); }
      for (const st of ["working", "unread", "waiting", "idle"]) el.classList.toggle(st, st === s.state);
      setMascot(el.querySelector(".mascot"), s.state);
      if (newOnes.includes(s)) { el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash"); }
      el.querySelector(".name").textContent = s.title || s.project || "session";
      const bits = [STATE_TEXT[s.state] || s.state, { desktop: "app", cloud: "cloud" }[s.where] || "terminal"];
      if (s.title && s.project && s.project !== "session") bits.push(s.project);
      bits.push(ago(s.updated));
      el.querySelector(".state").textContent = bits.join(" · ");
      const text = s.state === "working" ? s.prompt : (s.message || s.prompt);
      el.querySelector(".msg").textContent = text || "";
      el.querySelector(".msg").hidden = !text;
      if (box.children[i] !== el) box.insertBefore(el, box.children[i] || null);
    });
    if (newOnes.length) chime(newOnes.some((s) => s.state === "waiting") ? [660, 660, 990] : [880, 1320]);
  }

  // ---------- polling ----------
  let polling = false, timer, boot = null;
  async function poll() {
    clearTimeout(timer);
    if (!token || polling) return;
    polling = true;
    try {
      const r = await api("/api/state");
      if (r.ok) {
        const s = await r.json();
        if (boot !== null && s.boot !== boot) lastAlert = null;   // the Mac restarted: its alert counter starts again
        boot = s.boot;
        renderButtons(s.buttons);
        if (s.ver && pageVer && s.ver !== pageVer) { location.reload(); return; }   // Mac has a newer page
        pageVer = pageVer || s.ver;
        renderSessions(s.sessions, s.mood || "idle");
        setConn(true, "Mac");
      } else {
        let why = "";
        try { why = (await r.json()).error; } catch {}
        setConn(false, why === "away" ? "Mac is away" : "Mac");
      }
    } catch { setConn(false, "Mac"); }
    polling = false;
    timer = setTimeout(poll, POLL_MS);
  }

  function setConn(ok, text) {
    $("conn").classList.toggle("ok", ok);
    $("conn").querySelector("span").textContent = text;
  }

  // ---------- pomodoro (runs on the phone; the end time is saved so a reload keeps going) ----------
  const MODES = { focus: 25 * 60, short: 5 * 60, long: 15 * 60 };
  const RING = 326.7;
  let pomo;
  try { pomo = JSON.parse(store.get("dd.pomo") || "null"); } catch {}
  if (!pomo || typeof pomo !== "object" || !MODES[pomo.mode]) pomo = { mode: "focus", end: 0, left: MODES.focus };
  const today = () => new Date().toDateString();
  function savePomo() { store.set("dd.pomo", JSON.stringify(pomo)); }
  function remaining() { return pomo.end ? Math.max(0, Math.round((pomo.end - Date.now()) / 1000)) : pomo.left; }
  function renderPomo() {
    const left = remaining();
    $("pomoTime").textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
    $("ring").style.strokeDashoffset = String(RING * (1 - left / MODES[pomo.mode]));
    $("pomoStart").textContent = pomo.end ? "Pause" : left < MODES[pomo.mode] ? "Resume" : "Start";
    document.querySelectorAll(".pomo-modes button").forEach((b) => b.classList.toggle("on", b.dataset.mode === pomo.mode));
    document.querySelector(".pomo").classList.toggle("break", pomo.mode !== "focus");
    const n = pomo.day === today() ? pomo.count || 0 : 0;
    $("pomoDone").textContent = n ? `${n} today` : "";
  }
  function setMode(mode) { pomo.mode = mode; pomo.end = 0; pomo.left = MODES[mode]; savePomo(); renderPomo(); }
  function pomoTick() {
    if (pomo.end && remaining() === 0) {
      pomo.end = 0;
      if (pomo.mode === "focus") {
        if (pomo.day !== today()) { pomo.day = today(); pomo.count = 0; }
        pomo.count = (pomo.count || 0) + 1;
      }
      chime([784, 988, 1175]);
      toast(pomo.mode === "focus" ? "Focus done. Take a break." : "Break's over.");
      setMode(pomo.mode === "focus" ? ((pomo.count || 0) % 4 === 0 ? "long" : "short") : "focus");
    }
    renderPomo();
  }
  $("pomoStart").addEventListener("click", () => {
    if (pomo.end) { pomo.left = remaining(); pomo.end = 0; }
    else { pomo.end = Date.now() + remaining() * 1000; }
    savePomo(); renderPomo();
  });
  $("pomoReset").addEventListener("click", () => setMode(pomo.mode));
  document.querySelectorAll(".pomo-modes button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));

  // ---------- start ----------
  tick(); renderPomo();
  setInterval(() => { tick(); pomoTick(); }, 1000);
  if (token) {
    if (scanned) history.replaceState(null, "", "/");
    showDeck(); poll();
  } else startPairing();
  keepAwake();
})();
