/* DroidDeck web UI. Every command goes to the same backend handler the Steam Deck uses. */
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const icon = (name) => `<svg class="i"><use href="#i-${name}"/></svg>`;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const num = (v, fallback = 0) => { const n = Number(v); return Number.isFinite(n) ? n : fallback; };

const CATEGORY_ORDER = ["Happy", "Sad", "Curious", "Angry", "Surprise", "Love", "Calm", "Sound Effect", "Misc", "Idle", "Sleepy"];
const LEVELS = ["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"];
const LOG_GROUPS = [
  ["camera", "Camera"], ["servo", "Servo & motion"], ["controller", "Controller & IMU"],
  ["scenes", "Scenes & audio"], ["attention", "Attention"], ["network", "Network"],
];
const UPDATE_REPO = "ShimmerNZ/Wall-e-Backend";
const HISTORY_SECONDS = 300;

/* ---------- Connection ---------- */

const socket = io({ transports: ["websocket", "polling"] });
const handlers = {};
let connected = false;

function on(type, fn) { (handlers[type] = handlers[type] || []).push(fn); }
function send(type, payload = {}) {
  if (!connected) { toast("Not connected to the robot", true); return false; }
  socket.emit("backend_command", { type, ...payload });
  return true;
}

socket.on("connect", () => {
  connected = true;
  $("offline").hidden = true;
  setChip("chipBackend", "ok", "Online", "check");
  requestInitialData();
  if (screens[current] && screens[current].show) screens[current].show();
});
socket.on("disconnect", () => {
  connected = false;
  $("offline").hidden = false;
  $("offline").textContent = "Lost connection to the robot. Reconnecting…";
  setChip("chipBackend", "alert", "Offline", "x");
});
socket.on("backend_message", (msg) => {
  if (!msg || !msg.type) return;
  (handlers[msg.type] || []).forEach((fn) => { try { fn(msg); } catch (e) { console.error(msg.type, e); } });
});
socket.on("error", (e) => toast((e && e.message) || "Error", true));
on("error", (m) => toast(m.message || "Error from the robot", true));

function requestInitialData() {
  send("get_failsafe_state");
  send("get_scenes");
  send("get_controller_config");
  send("servo_request_config", { maestro: 1 });
  send("servo_request_config", { maestro: 2 });
  send("get_drive_mode");
  send("get_bluetooth_status");
  loadSettingsFile();
}

let toastTimer;
function toast(text, bad = false) {
  const t = $("toast");
  t.textContent = text;
  t.classList.toggle("bad", bad);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), bad ? 3500 : 2000);
}

/* ---------- Shared widgets ---------- */

function setChip(id, kind, text, iconName) {
  const chip = $(id);
  chip.classList.remove("alert", "warn", "off");
  if (kind !== "ok") chip.classList.add(kind);
  chip.querySelector("b").textContent = text;
  if (iconName) chip.querySelector(".dot use").setAttribute("href", `#i-${iconName}`);
}
function setBadge(el, kind, text) {
  el.className = `badge${kind ? " " + kind : ""}`;
  el.textContent = text;
}
function setSwitch(el, on) { el.setAttribute("aria-checked", on ? "true" : "false"); }
function isOn(el) { return el.getAttribute("aria-checked") === "true"; }
function bindRange(input, fmt = (v) => v) {
  const out = input.parentElement.querySelector("output");
  const show = () => { if (out) out.textContent = fmt(input.value); };
  input.addEventListener("input", show);
  show();
  return show;
}
function setRange(input, value) {
  input.value = value;
  input.dispatchEvent(new Event("input"));
}
function selectSeg(container, button) {
  container.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b === button ? "true" : "false"));
}

document.addEventListener("click", (e) => {
  const st = e.target.closest(".stepper button");
  if (!st) return;
  const box = st.parentElement;
  const input = box.querySelector("input");
  const step = num(box.dataset.step, 1);
  const decimals = (String(step).split(".")[1] || "").length;
  const value = num(input.value) + (st.textContent.trim() === "+" ? step : -step);
  input.value = value.toFixed(decimals);
  input.dispatchEvent(new Event("change", { bubbles: true }));
});

/* ---------- Screens ---------- */

const screens = {};
let current = "home";

function showScreen(name) {
  if (name === current) return;
  if (screens[current] && screens[current].hide) screens[current].hide();
  current = name;
  $("tabs").querySelectorAll(".tab").forEach((t) => {
    if (t.dataset.s === name) t.setAttribute("aria-current", "page"); else t.removeAttribute("aria-current");
  });
  document.querySelectorAll(".screen").forEach((s) => (s.hidden = s.id !== `s-${name}`));
  $("main").scrollTop = 0;
  window.scrollTo(0, 0);
  if (screens[name] && screens[name].show) screens[name].show();
}
$("tabs").addEventListener("click", (e) => {
  const tab = e.target.closest(".tab");
  if (tab) showScreen(tab.dataset.s);
});

/* ---------- Header: failsafe, battery, system ---------- */

let failsafeActive = null;
function showFailsafe(active) {
  failsafeActive = !!active;
  const chip = $("failsafe");
  chip.classList.remove("alert", "off");
  chip.classList.add(failsafeActive ? "alert" : "off");
  chip.querySelector("b").textContent = failsafeActive ? "Active" : "Off";
}
on("failsafe_state", (m) => showFailsafe(m.failsafe_active));
$("failsafe").onclick = () => {
  if (failsafeActive === null) return;
  send("failsafe", { state: !failsafeActive });
};

// Last valid readings: a zero or missing value never replaces a good one
const lastGood = {};
function keep(key, value) {
  const n = Number(value);
  if (value !== null && value !== undefined && Number.isFinite(n) && n !== 0) lastGood[key] = n;
  return lastGood[key];
}

let telemetry = {};
let batteryProfile = null;
const history = [];

on("telemetry", (t) => {
  telemetry = t;
  const volts = keep("volts", t.battery_voltage);
  const soc = keep("soc", t.battery_soc);
  const tracks = keep("tracks", t.current_tracks);
  const total = keep("total", t.current_total);
  if (volts !== undefined) {
    history.push({ t: Date.now(), v: volts, a: total ?? 0 });
    while (history.length && Date.now() - history[0].t > HISTORY_SECONDS * 1000) history.shift();
  }
  updateBatteryChip(volts, soc);
  updateSystemChip(t);
  updateControllerChip(t.controller);
  updateCrowdChip(t.drive_mode);
  if (current === "health") renderHealthTelemetry(t, { volts, soc, tracks, total });
});

function batteryLevel(volts) {
  if (volts === undefined || !batteryProfile) return "";
  if (volts <= num(batteryProfile.critical_voltage, 0)) return "alert";
  if (volts <= num(batteryProfile.low_voltage, 0)) return "warn";
  return "";
}
function updateBatteryChip(volts, soc) {
  const chip = $("chipBattery");
  chip.classList.remove("warn", "alert");
  const level = batteryLevel(volts);
  if (level) chip.classList.add(level);
  chip.querySelector("b").textContent = volts !== undefined ? `${volts.toFixed(1)}V` : "–";
  chip.querySelector(".cell").style.setProperty("--fill", `${clamp(soc ?? 0, 0, 100)}%`);
}
function updateSystemChip(t) {
  const alerts = Array.isArray(t.active_alerts) ? t.active_alerts : [];
  const state = String(t.system_state || "").toLowerCase();
  if (state === "emergency") setChip("chipSystem", "alert", "Emergency", "alert");
  else if (alerts.length) setChip("chipSystem", "warn", `${alerts.length} alert${alerts.length === 1 ? "" : "s"}`, "alert");
  else setChip("chipSystem", "ok", "Healthy", "check");
}
let bluetooth = { enabled: false, connected: false, controller_name: "" };
function updateControllerChip(info) {
  if (info && typeof info === "object") bluetooth.connected = !!info.connected;
  if (!bluetooth.enabled) setChip("chipController", "off", "Off", "x");
  else if (bluetooth.connected) setChip("chipController", "ok", "Connected", "check");
  else setChip("chipController", "warn", "Waiting", "x");
}
let driveMode = null;
function updateCrowdChip(mode) {
  if (mode && typeof mode === "object") driveMode = mode;
  const chip = $("chipCrowd");
  if (!driveMode || !driveMode.crowd_mode) { chip.hidden = true; return; }
  chip.hidden = false;
  chip.querySelector("b").textContent = `${driveMode.crowd_speed_percent}%`;
}

/* ---------- Home ---------- */

let scenes = [];
let catIdx = 0, sel = 0, playing = null, playStart = 0, playDuration = 0, raf = 0;
const SCENE_RETRIGGER_MS = 600;
let lastTrigger = -SCENE_RETRIGGER_MS;

function categories() {
  const present = new Set();
  scenes.forEach((s) => (s.categories || []).forEach((c) => present.add(c)));
  const ordered = CATEGORY_ORDER.filter((c) => present.has(c));
  [...present].filter((c) => !CATEGORY_ORDER.includes(c)).sort().forEach((c) => ordered.push(c));
  return ["All", ...ordered];
}
const inCat = () => {
  const cat = categories()[catIdx];
  return scenes.filter((s) => cat === "All" || (s.categories || []).includes(cat));
};
const kinds = (s) => (s.audio_enabled ? icon("note") : "") + (s.script_enabled ? icon("film") : "");
const secs = (d) => `${num(d).toFixed(1)}s`;

function renderCats() {
  const cats = categories();
  catIdx = clamp(catIdx, 0, cats.length - 1);
  $("pills").innerHTML = cats.map((c, i) => `<button class="pill" aria-pressed="${i === catIdx}" data-i="${i}">${esc(c)}</button>`).join("");
  const active = $("pills").querySelector('[aria-pressed="true"]');
  if (active) active.scrollIntoView({ block: "nearest", inline: "center" });
  $("catName").textContent = cats[catIdx];
}
function renderHome() {
  const list = inCat();
  sel = clamp(sel, 0, Math.max(0, list.length - 1));
  $("catCount").textContent = `${list.length} scene${list.length === 1 ? "" : "s"}`;
  if (!list.length) {
    $("homeList").innerHTML = `<div class="empty">${connected ? "No scenes in this category" : "Waiting for the robot"}</div>`;
    return;
  }
  $("homeList").innerHTML = list.map((s, i) => `
    <button class="row${i === sel ? " sel" : ""}${playing === s.label ? " playing" : ""}" role="option" aria-selected="${i === sel}" data-i="${i}">
      <span class="n">${i + 1}</span>
      <span class="name">${esc(s.label)}${playing === s.label ? '<span class="eq"><i></i><i></i><i></i></span>' : ""}</span>
      <span class="kinds">${kinds(s)}</span>
      <span class="end">${secs(s.duration)}</span>
    </button>`).join("");
  const el = $("homeList").querySelector(".sel");
  if (el) el.scrollIntoView({ block: "nearest" });
}
function playScene(scene) {
  if (!scene || !send("scene", { scene_name: scene.label })) return false;
  showPlaying(scene.label, scene.duration);
  return true;
}
// Play the selected scene and move the selection to the next one, looping at the
// end of the category, as the Steam Deck does. The backend ignores a scene sent
// within 0.5s of the last, so presses inside that window are dropped here too.
function playSelected() {
  const now = performance.now();
  if (now - lastTrigger < SCENE_RETRIGGER_MS) return;
  const list = inCat();
  if (!playScene(list[sel])) return;
  lastTrigger = now;
  if (list.length > 1) { sel = (sel + 1) % list.length; renderHome(); }
}
function showPlaying(name, duration) {
  const scene = scenes.find((s) => s.label === name);
  playing = name;
  playStart = performance.now();
  playDuration = Math.max(num(duration, scene ? scene.duration : 0), 0.1);
  $("nowName").textContent = name;
  $("nowName").classList.remove("idle");
  $("nowMeta").innerHTML = scene ? (scene.categories || []).map((c) => `<span class="tag">${esc(c)}</span>`).join("") + `<span style="display:flex;gap:6px">${kinds(scene)}</span>` : "";
  $("tTotal").textContent = secs(playDuration);
  cancelAnimationFrame(raf);
  tick();
  renderHome();
}
function showStopped() {
  playing = null;
  cancelAnimationFrame(raf);
  $("nowName").textContent = "Nothing playing";
  $("nowName").classList.add("idle");
  $("nowMeta").innerHTML = "";
  $("nowBar").style.width = "0";
  $("tNow").textContent = "0.0s";
  $("tTotal").textContent = "–";
  renderHome();
}
function tick() {
  if (!playing) return;
  const t = (performance.now() - playStart) / 1000;
  $("nowBar").style.width = `${Math.min(100, (t / playDuration) * 100)}%`;
  $("tNow").textContent = secs(Math.min(t, playDuration));
  raf = requestAnimationFrame(tick);
}
on("scene_started", (m) => showPlaying(m.scene_name, m.duration));
on("scene_completed", (m) => { if (!playing || m.scene_name === playing) showStopped(); });
on("scene_list", (m) => {
  scenes = Array.isArray(m.scenes) ? m.scenes : [];
  renderCats(); renderHome();
  renderSceneEditor();
  if (current === "controller") renderMapEditor();
});
on("scenes_updated", () => send("get_scenes"));

function pulse(id) { const b = $(id); b.classList.add("pulse"); setTimeout(() => b.classList.remove("pulse"), 160); }
function nav(action) {
  if (current !== "home") return;
  const cats = categories();
  if (action === "left" || action === "right") {
    catIdx = (catIdx + (action === "left" ? -1 : 1) + cats.length) % cats.length;
    sel = 0;
    pulse(action === "left" ? "catPrev" : "catNext");
    renderCats(); renderHome();
  } else if (action === "up" || action === "down") {
    const count = inCat().length;
    sel = clamp(sel + (action === "up" ? -1 : 1), 0, Math.max(0, count - 1));
    renderHome();
  } else if (action === "select") {
    playSelected();
  } else if (action === "exit" && playing) {
    send("scene_stop");
  }
}
on("navigation", (m) => nav(m.action));
$("catPrev").onclick = () => nav("left");
$("catNext").onclick = () => nav("right");
$("pills").addEventListener("click", (e) => {
  const b = e.target.closest(".pill");
  if (b) { catIdx = +b.dataset.i; sel = 0; renderCats(); renderHome(); }
});
$("homeList").addEventListener("click", (e) => {
  const r = e.target.closest(".row");
  if (!r) return;
  const i = +r.dataset.i;
  if (i === sel) nav("select"); else { sel = i; renderHome(); }
});
addEventListener("keydown", (e) => {
  if (current !== "home" || e.target.closest("input, select, textarea")) return;
  const map = { ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down", Enter: "select", Escape: "exit" };
  if (map[e.key]) { e.preventDefault(); nav(map[e.key]); }
});
$("stopScene").onclick = () => { if (send("scene_stop")) showStopped(); };
$("estop").onclick = () => { if (send("emergency_stop")) toast("Emergency stop sent"); };
on("emergency_stop", () => { showStopped(); toast("Emergency stop", true); });
$("refreshScenes").onclick = () => { if (send("get_scenes")) toast("Scenes refreshed"); };
$("homeServos").onclick = () => {
  let count = 0;
  [1, 2].forEach((m) => channels(m).forEach((c) => {
    if (c.name && !c.track && send("servo", { channel: c.key, pos: c.home })) count++;
  }));
  toast(count ? `Homing ${count} servos` : "No servo settings loaded yet", !count);
};
$("idle").onclick = () => send("mode", { name: "idle", state: !isOn($("idle")) });
on("mode_response", (m) => {
  if (m.mode !== "idle") return;
  if (m.success) { setSwitch($("idle"), m.state); $("idleText").textContent = m.state ? "On" : "Off"; $("idleCtl").classList.toggle("on", !!m.state); }
  else toast("Idle mode is not available", true);
});

/* ---------- Camera ---------- */

const CAMERA_FIELDS = { quality: "camQuality", brightness: "camBrightness", contrast: "camContrast", saturation: "camSaturation" };
let camOn = false, camStatsTimer = 0;
const streamUrl = () => `${location.protocol}//${location.hostname}:8081/stream`;
function setCamera(onState) {
  camOn = onState;
  const img = $("camImg");
  if (camOn) {
    img.src = `${streamUrl()}?t=${Date.now()}`;
    $("camPlaceholderText").textContent = "Connecting to the camera…";
  } else {
    img.removeAttribute("src");
    img.hidden = true;
    $("camLive").hidden = true;
    $("camStats").hidden = true;
    $("camPlaceholder").hidden = false;
    $("camPlaceholderText").textContent = "Start the stream to see the camera";
  }
  $("camToggle").innerHTML = camOn ? `${icon("stop")}Stop stream` : `${icon("play")}Start stream`;
  $("camStatus").textContent = camOn ? "Connecting" : "Stream stopped";
  $("camStatus").className = "status-line warn";
  clearInterval(camStatsTimer);
  if (camOn) { pollCameraStats(); camStatsTimer = setInterval(pollCameraStats, 3000); }
}
$("camImg").onload = () => {
  if (!camOn) return;
  $("camImg").hidden = false; $("camLive").hidden = false; $("camPlaceholder").hidden = true;
  $("camStatus").textContent = "Stream active"; $("camStatus").className = "status-line";
};
$("camImg").onerror = () => {
  if (!camOn) return;
  $("camImg").hidden = true; $("camLive").hidden = true; $("camPlaceholder").hidden = false;
  $("camPlaceholderText").textContent = "The camera stream is not available";
  $("camStatus").textContent = "No stream"; $("camStatus").className = "status-line bad";
};
$("camToggle").onclick = () => setCamera(!camOn);
async function pollCameraStats() {
  try {
    const r = await fetch("/api/camera/status", { cache: "no-store" });
    if (!r.ok) throw new Error();
    const s = await r.json();
    const parts = [];
    if (s.resolution) parts.push(s.resolution);
    const fps = s.fps ?? s.current_fps ?? s.stream_fps;
    if (fps !== undefined) parts.push(`${num(fps).toFixed(1)} FPS`);
    if (s.clients !== undefined) parts.push(`${s.clients} viewer${s.clients === 1 ? "" : "s"}`);
    $("camStats").textContent = parts.join(" · ");
    $("camStats").hidden = !parts.length || $("camImg").hidden;
  } catch { $("camStats").hidden = true; }
}
Object.values(CAMERA_FIELDS).forEach((id) => bindRange($(id)));
["camHMirror", "camVFlip"].forEach((id) => ($(id).onclick = () => setSwitch($(id), !isOn($(id)))));
async function loadCameraSettings() {
  setBadge($("camSettingsBadge"), "", "Loading");
  try {
    const r = await fetch("/api/camera/settings", { cache: "no-store" });
    if (!r.ok) throw new Error();
    const s = await r.json();
    if (s.resolution !== undefined) $("camRes").value = String(s.resolution);
    Object.entries(CAMERA_FIELDS).forEach(([k, id]) => { if (s[k] !== undefined) setRange($(id), s[k]); });
    setSwitch($("camHMirror"), s.h_mirror); setSwitch($("camVFlip"), s.v_flip);
    setBadge($("camSettingsBadge"), "ok", "Loaded from camera");
  } catch { setBadge($("camSettingsBadge"), "warn", "Camera not reachable"); }
}
$("camReload").onclick = loadCameraSettings;
$("camApply").onclick = () => {
  const config = { resolution: +$("camRes").value, h_mirror: isOn($("camHMirror")), v_flip: isOn($("camVFlip")) };
  Object.entries(CAMERA_FIELDS).forEach(([k, id]) => (config[k] = +$(id).value));
  if (send("update_camera_config", { config })) setBadge($("camSettingsBadge"), "warn", "Applying");
};
on("camera_config_updated", (m) => {
  setBadge($("camSettingsBadge"), m.success ? "ok" : "bad", m.success ? (m.partial ? "Partly applied" : "Applied") : "Not applied");
  toast(m.message || (m.success ? "Camera settings applied" : "Camera settings not applied"), !m.success);
});
screens.camera = { show: () => { loadCameraSettings(); if (!camOn) setCamera(true); }, hide: () => setCamera(false) };

/* ---------- Health ---------- */

let statusTimer = 0, statusSent = 0;
function metric(id, value, unit = "", kind = "") {
  const el = $(id);
  el.className = `v${el.classList.contains("text") ? " text" : ""}${kind ? " " + kind : ""}`;
  el.innerHTML = value === undefined || value === null || value === "" ? "–" : `${esc(value)}${unit ? `<small>${esc(unit)}</small>` : ""}`;
}
function renderHealthTelemetry(t, v) {
  const level = batteryLevel(v.volts);
  $("hVolts").innerHTML = v.volts !== undefined ? `${v.volts.toFixed(1)}<small> V</small>` : "–<small> V</small>";
  setBadge($("powerBadge"), level === "alert" ? "bad" : level === "warn" ? "warn" : v.volts !== undefined ? "ok" : "",
    level === "alert" ? "Critical" : level === "warn" ? "Low" : v.volts !== undefined ? "Healthy" : "No reading");
  const meter = $("hMeter");
  meter.className = `meter${level === "alert" ? " bad" : level === "warn" ? " warn" : ""}`;
  meter.querySelector("i").style.width = `${clamp(v.soc ?? 0, 0, 100)}%`;
  metric("hTracks", v.tracks !== undefined ? v.tracks.toFixed(1) : undefined, " A");
  metric("hTotal", v.total !== undefined ? v.total.toFixed(1) : undefined, " A");
  const electronics = v.total !== undefined && v.tracks !== undefined ? Math.max(0, v.total - v.tracks) : undefined;
  metric("hElectronics", electronics !== undefined ? electronics.toFixed(1) : undefined, " A");
  metric("hCpu", t.cpu !== undefined ? Math.round(t.cpu) : undefined, "%", t.cpu > 85 ? "warn" : "");
  metric("hMem", t.memory !== undefined ? Math.round(t.memory) : undefined, "%", t.memory > 85 ? "warn" : "");
  metric("hTemp", t.temperature ? Math.round(t.temperature) : undefined, " °C", t.temperature > 75 ? "warn" : "");
  metric("hClients", t.connected_clients);
  const sab = keep("sabertooth", t.sabertooth_temp);
  $("hSabTemp").textContent = sab !== undefined ? `${sab.toFixed(0)} °C` : "–";
  const cam = t.camera_proxy || {};
  metric("hCamera", cam.connected ? (cam.fps !== undefined ? `${num(cam.fps).toFixed(0)} FPS` : "Online") : cam.connected === false ? "Offline" : undefined, "", cam.connected === false ? "warn" : "");
  const alerts = Array.isArray(t.active_alerts) ? t.active_alerts : [];
  $("hAlerts").innerHTML = alerts.map((a) => `<div class="${String(a.level).toLowerCase() === "critical" ? "" : "warn"}">${esc(a.message || a.name)}</div>`).join("");
  renderMaestroBadges(t);
  drawSpark();
}
function drawSpark() {
  const W = 600, H = 90;
  if (history.length < 2) { $("spark").innerHTML = ""; return; }
  const now = Date.now();
  const x = (p) => W - ((now - p.t) / (HISTORY_SECONDS * 1000)) * W;
  const vs = history.map((p) => p.v), as = history.map((p) => p.a);
  const vLo = Math.min(...vs) - 0.1, vHi = Math.max(...vs) + 0.1;
  const aHi = Math.max(5, ...as);
  const y = (val, lo, hi) => H - 6 - ((val - lo) / (hi - lo || 1)) * (H - 12);
  const line = (get, lo, hi, c) => `<polyline fill="none" stroke="${c}" stroke-width="2.2" vector-effect="non-scaling-stroke" points="${history.map((p) => `${x(p).toFixed(1)},${y(get(p), lo, hi).toFixed(1)}`).join(" ")}"/>`;
  const grid = [0.25, 0.5, 0.75].map((f) => `<line x1="0" x2="${W}" y1="${H * f}" y2="${H * f}" stroke="rgba(160,182,220,0.1)" vector-effect="non-scaling-stroke"/>`).join("");
  $("spark").innerHTML = grid + line((p) => p.a, 0, aHi, "#6fa8ff") + line((p) => p.v, vLo, vHi, "#f7b52c");
}
let maestroErrors = null;
function renderMaestroBadges(t) {
  [1, 2].forEach((n) => {
    const status = t[`maestro${n}`] || {};
    const errors = maestroErrors && maestroErrors[`maestro${n}`];
    const badge = $(`m${n}Badge`), detail = $(`m${n}Detail`);
    const base = n === 1 ? "Head, eyes, hands" : "Arms, neck, eyelids, tracks";
    if (!status.connected) { setBadge(badge, "bad", "Offline"); detail.textContent = base; }
    else if (errors && num(errors.code)) {
      setBadge(badge, "bad", `Error 0x${num(errors.code).toString(16).toUpperCase().padStart(4, "0")}`);
      detail.textContent = (errors.errors || []).join(", ") || base;
    } else { setBadge(badge, "ok", "No errors"); detail.textContent = base; }
  });
}
on("system_status", (s) => {
  if (statusSent) { metric("hPing", Math.round(performance.now() - statusSent), " ms"); statusSent = 0; }
  if (s.maestro_errors && typeof s.maestro_errors === "object") maestroErrors = s.maestro_errors;
  $("clearErrors").disabled = !maestroErrors;
  if (s.battery_profile) batteryProfile = s.battery_profile;
  const est = s.battery_estimate || {};
  const parts = [];
  if (est.soc_percent !== undefined) parts.push(`${Math.round(est.soc_percent)}%`);
  if (est.mah_remaining !== undefined) parts.push(`${Math.round(est.mah_remaining).toLocaleString()} mAh`);
  if (est.estimated_minutes_remaining) parts.push(`~${Math.round(est.estimated_minutes_remaining)} min`);
  $("hCharge").textContent = parts.join(" · ") || "–";
  if (s.serial_fps !== undefined) {
    const fps = num(s.serial_fps);
    metric("hMixer", fps.toFixed(1), " Hz", fps >= 45 ? "ok" : "warn");
    setBadge($("motionBadge"), fps >= 45 ? "ok" : "warn", fps >= 45 ? "Running" : "Slow");
  }
  if (s.blend_ms !== undefined) metric("hBlend", num(s.blend_ms).toFixed(2), " ms");
  if (s.serial_cmds_sec !== undefined) metric("hCmds", Math.round(s.serial_cmds_sec));
  if (s.active_channels !== undefined) metric("hActive", s.active_channels);
  const p = s.pi_power;
  if (p && typeof p === "object") {
    setBadge($("hUvNow"), p.under_voltage_now ? "bad" : p.throttled_now ? "warn" : "ok", p.under_voltage_now ? "Yes" : p.throttled_now ? "Throttled" : "No");
    const since = p.under_voltage_occurred || p.throttled_occurred;
    setBadge($("hUvSince"), since ? "warn" : "ok", since ? "Yes" : "No");
  }
  const h = s.hotspot_station;
  metric("hSignal", h && h.signal_dbm !== null && h.signal_dbm !== undefined ? h.signal_dbm : undefined, " dBm");
  metric("hRetries", h && h.tx_retries_pct !== null && h.tx_retries_pct !== undefined ? h.tx_retries_pct : undefined, "%");
  renderMaestroBadges(telemetry);
});
function pollStatus() { statusSent = performance.now(); send("system_status"); }
$("clearErrors").onclick = () => send("clear_maestro_errors");
on("maestro_errors_cleared", (m) => { if (m.maestro_errors) maestroErrors = m.maestro_errors; renderMaestroBadges(telemetry); toast("Maestro errors cleared"); });
screens.health = {
  show: () => {
    renderHealthTelemetry(telemetry, { volts: lastGood.volts, soc: lastGood.soc, tracks: lastGood.tracks, total: lastGood.total });
    pollStatus(); clearInterval(statusTimer); statusTimer = setInterval(pollStatus, 2000);
  },
  hide: () => clearInterval(statusTimer),
};

/* ---------- Servos ---------- */

const servoConfig = { 1: {}, 2: {} };
let nemaConfig = {};
let servoTab = "1", chSel = 0;
const positions = { 1: {}, 2: {} };
const servoDirty = { 1: false, 2: false };
let liveTimer = 0, sweepTimer = 0;

function trackChannels() {
  const set = new Set();
  mappingRows().forEach((r) => {
    if (r.cfg.behavior === "differential_tracks") [r.cfg.left_servo, r.cfg.right_servo].forEach((c) => c && set.add(c));
  });
  return set;
}
function channels(m) {
  const tracks = trackChannels();
  return Array.from({ length: 24 }, (_, i) => {
    const key = `m${m}_ch${i}`;
    const c = servoConfig[m][key] || {};
    const name = c.name || "";
    return {
      key, index: i, name,
      min: num(c.min, 992), max: num(c.max, 2000), home: num(c.home, 1500),
      speed: num(c.speed, 0), accel: num(c.accel, 0),
      track: tracks.has(key) || /track/i.test(name),
    };
  });
}
on("servo_config_response", (m) => {
  const cfg = m.config || {};
  if (cfg.nema) { nemaConfig = cfg.nema; renderNemaSettings(); }
  const maestros = m.maestro ? [String(m.maestro)] : ["1", "2"];
  maestros.forEach((n) => {
    servoConfig[n] = Object.fromEntries(Object.entries(cfg).filter(([k]) => k.startsWith(`m${n}_`)));
    servoDirty[n] = false;
  });
  if (current === "servos" && servoTab !== "nema") renderChannels();
});
on("all_servo_positions", (m) => {
  const n = String(m.maestro);
  Object.entries(m.positions || {}).forEach(([ch, pos]) => { if (pos !== null) positions[n][ch] = pos; });
  if (current === "servos" && servoTab === n) renderChannels();
  toast(`Read ${m.successful_reads || 0} positions from Maestro ${n}`);
});
on("servo_position", (m) => {
  const match = /^m(\d)_ch(\d+)$/.exec(m.channel || "");
  if (!match || m.position === null || m.position === undefined) return;
  positions[match[1]][match[2]] = m.position;
  if (current === "servos" && servoTab === match[1] && +match[2] === chSel) $("fCur").textContent = m.position;
});

function renderChannels() {
  const m = servoTab;
  const list = channels(m);
  chSel = clamp(chSel, 0, 23);
  const status = telemetry[`maestro${m}`] || {};
  $("mName").innerHTML = `Maestro ${m} <small>device #${m === "1" ? 12 : 13} · 24 channels</small>`;
  $("mStatus").textContent = status.connected ? "Connected" : "Offline";
  $("mStatus").className = `status-line${status.connected ? "" : " bad"}`;
  $("chList").innerHTML = list.map((c) => {
    const pos = positions[m][c.index];
    const pct = pos !== undefined ? clamp(((pos - c.min) / (c.max - c.min || 1)) * 100, 0, 100) : null;
    return `<button class="row${c.index === chSel ? " sel" : ""}" data-i="${c.index}">
      <span class="n">${c.index}</span>
      <span class="name"${c.name ? "" : ' style="color:var(--muted)"'}>${esc(c.name || "Unnamed")}${c.track ? '<span class="tag-track">TRACK</span>' : ""}<small>${c.min}–${c.max} µs · home ${c.home}</small></span>
      <span class="posbar">${pct !== null ? `<i style="left:${pct}%"></i>` : ""}</span>
      <span class="end">${pos ?? "–"}</span></button>`;
  }).join("");
  renderChannelEditor();
  $("saveServos").disabled = !servoDirty[m];
}
function selectedChannel() { return channels(servoTab)[chSel]; }
function renderChannelEditor() {
  const c = selectedChannel();
  $("chTitle").textContent = `Edit channel · M${servoTab} ch ${c.index}`;
  $("chName").value = c.name;
  $("fMin").value = c.min; $("fHome").value = c.home; $("fMax").value = c.max;
  $("fSpeed").value = c.speed; $("fAccel").value = c.accel;
  $("fCur").textContent = positions[servoTab][c.index] ?? "–";
  Object.assign($("tgt"), { min: c.min, max: c.max });
  if (!isOn($("liveSw"))) $("tgt").value = c.home;
  $("tgtOut").textContent = $("tgt").value;
  [$("liveSw"), $("sendTarget"), $("sweepBtn")].forEach((b) => (b.disabled = c.track));
  $("chNote").textContent = c.track
    ? "Track channels are driven by the controller only. Live control, moves and sweeps are switched off here."
    : "Speed and accel apply while live control is on; they are not saved.";
  if (c.track && isOn($("liveSw"))) setLive(false);
}
function editChannel(field, value) {
  const c = selectedChannel();
  const entry = servoConfig[servoTab][c.key] || (servoConfig[servoTab][c.key] = {});
  entry[field] = value;
  servoDirty[servoTab] = true;
  renderChannels();
}
$("chList").addEventListener("click", (e) => {
  const r = e.target.closest(".row");
  if (!r) return;
  stopSweep(); setLive(false);
  chSel = +r.dataset.i;
  renderChannels();
  send("get_servo_position", { channel: selectedChannel().key });
});
$("chName").addEventListener("change", () => editChannel("name", $("chName").value.trim()));
[["fMin", "min"], ["fHome", "home"], ["fMax", "max"]].forEach(([id, field]) => $(id).addEventListener("change", () => {
  const c = selectedChannel();
  let v = Math.round(clamp(num($(id).value, c[field]), 500, 2500));
  if (field === "min") v = Math.min(v, c.home);
  if (field === "max") v = Math.max(v, c.home);
  if (field === "home") v = clamp(v, c.min, c.max);
  editChannel(field, v);
}));
[["fSpeed", "speed", "servo_speed", "speed"], ["fAccel", "accel", "servo_acceleration", "acceleration"]].forEach(([id, field, type, key]) =>
  $(id).addEventListener("change", () => {
    const v = Math.round(clamp(num($(id).value), 0, 255));
    const entry = servoConfig[servoTab][selectedChannel().key] || (servoConfig[servoTab][selectedChannel().key] = {});
    entry[field] = v;
    $(id).value = v;
    if (isOn($("liveSw"))) send(type, { channel: selectedChannel().key, [key]: v });
  }));
function setLive(onState) {
  setSwitch($("liveSw"), onState);
  $("liveBadge").hidden = !onState;
  if (onState) {
    const c = selectedChannel();
    send("servo_speed", { channel: c.key, speed: c.speed });
    send("servo_acceleration", { channel: c.key, acceleration: c.accel });
  }
}
$("liveSw").onclick = () => setLive(!isOn($("liveSw")));
function moveSelected(pos) {
  const c = selectedChannel();
  if (c.track) return;
  send("servo", { channel: c.key, pos: Math.round(clamp(pos, c.min, c.max)) });
  positions[servoTab][c.index] = Math.round(pos);
  $("fCur").textContent = Math.round(pos);
}
$("tgt").addEventListener("input", () => {
  $("tgtOut").textContent = $("tgt").value;
  if (!isOn($("liveSw"))) return;
  clearTimeout(liveTimer);
  liveTimer = setTimeout(() => moveSelected(+$("tgt").value), 40);
});
$("sendTarget").onclick = () => moveSelected(+$("tgt").value);
function stopSweep() {
  if (!sweepTimer) return;
  clearInterval(sweepTimer); sweepTimer = 0;
  $("sweepBtn").innerHTML = `${icon("sweep")}Test sweep`;
}
$("sweepBtn").onclick = () => {
  if (sweepTimer) { stopSweep(); moveSelected(selectedChannel().home); return; }
  const c = selectedChannel();
  if (c.track) return;
  const steps = [];
  for (let i = 0; i <= 20; i++) steps.push(c.home + (c.max - c.home) * (i / 20));
  for (let i = 0; i <= 40; i++) steps.push(c.max - (c.max - c.min) * (i / 40));
  for (let i = 0; i <= 20; i++) steps.push(c.min + (c.home - c.min) * (i / 20));
  let k = 0;
  $("sweepBtn").innerHTML = `${icon("stop")}Stop sweep`;
  sweepTimer = setInterval(() => { if (k >= steps.length) { stopSweep(); return; } moveSelected(steps[k++]); }, 60);
};
$("readPositions").onclick = () => send("get_all_servo_positions", { maestro: +servoTab });
$("goHome").onclick = () => {
  const list = channels(servoTab).filter((c) => c.name && !c.track);
  list.forEach((c) => send("servo", { channel: c.key, pos: c.home }));
  toast(list.length ? `Homing ${list.length} servos on Maestro ${servoTab}` : "No named servos to home", !list.length);
};
$("saveServos").onclick = () => {
  const chs = {};
  channels(servoTab).forEach((c) => (chs[c.index] = { min: c.min, max: c.max, home: c.home, name: c.name }));
  send("servo_save_settings", { maestro: +servoTab, channels: chs });
};
on("servo_save_settings_ack", (m) => {
  const n = String(m.maestro || servoTab);
  if (m.success === false) { toast(m.message || "Servo settings not saved", true); return; }
  servoDirty[n] = false;
  if (current === "servos" && servoTab === n) $("saveServos").disabled = true;
  toast(`Maestro ${n} settings saved`);
});

/* NEMA */
let nemaTimer = 0, nemaSweeping = false, nemaStatus = {};
function renderNemaSettings() {
  $("nNormal").value = num(nemaConfig.normal_speed, 4000);
  $("nHoming").value = num(nemaConfig.homing_speed, 1600);
  $("nAccel").value = num(nemaConfig.acceleration, 3200);
  $("nMin").value = num(nemaConfig.min_position, 0).toFixed(1);
  $("nMax").value = num(nemaConfig.max_position, 20).toFixed(1);
  Object.assign($("nemaTgt"), { min: num(nemaConfig.min_position, 0), max: num(nemaConfig.max_position, 20) });
}
bindRange($("nemaTgt"), (v) => `${num(v).toFixed(1)} cm`);
on("nema_status", (m) => {
  nemaStatus = m.status || {};
  const pos = num(nemaStatus.position_cm);
  $("nemaPos").innerHTML = `${pos.toFixed(1)}<small> cm</small>`;
  setSwitch($("nemaEnable"), nemaStatus.enabled);
  const state = String(nemaStatus.state || "unknown");
  if (!nemaStatus.homed) setBadge($("nemaBadge"), "warn", "Not homed");
  else if (/error|fault/i.test(state)) setBadge($("nemaBadge"), "bad", state);
  else setBadge($("nemaBadge"), "ok", state === "idle" || state === "ready" ? "Homed" : state.replace(/_/g, " "));
});
on("nema_position_update", (m) => { $("nemaPos").innerHTML = `${num(m.position_cm).toFixed(1)}<small> cm</small>`; });
on("nema_sweep_status", (m) => {
  nemaSweeping = !!m.sweeping;
  $("nemaSweep").innerHTML = `${icon("sweep")}${nemaSweeping ? "Stop sweep" : "Start sweep"}`;
});
["nema_move_response", "nema_home_response", "nema_enable_response"].forEach((type) =>
  on(type, (m) => { if (m.success === false) toast(m.message || m.error || "NEMA command failed", true); }));
on("nema_homing_complete", (m) => toast(m.success === false ? "NEMA homing failed" : "NEMA homed", m.success === false));
$("nemaMove").onclick = () => send("nema_move_to_position", { position_cm: +$("nemaTgt").value });
$("nemaHome").onclick = () => { if (send("nema_home")) toast("NEMA homing started"); };
$("nemaEnable").onclick = () => send("nema_enable", { enabled: !isOn($("nemaEnable")) });
$("nemaSweep").onclick = () => {
  if (nemaSweeping) { send("nema_stop_sweep"); return; }
  send("nema_start_sweep", { min_cm: num($("nMin").value), max_cm: num($("nMax").value), normal_speed: num($("nNormal").value), acceleration: num($("nAccel").value) });
};
$("nemaSave").onclick = () => {
  const min = num($("nMin").value), max = num($("nMax").value);
  if (max <= min) { toast("Max position must be above min position", true); return; }
  const config = { ...nemaConfig, normal_speed: Math.round(num($("nNormal").value)), homing_speed: Math.round(num($("nHoming").value)), acceleration: Math.round(num($("nAccel").value)), min_position: min, max_position: max };
  delete config.current_position;
  if (send("nema_config_update", { config })) nemaConfig = config;
};
on("nema_config_updated", (m) => { toast(m.success === false ? (m.message || "NEMA settings not saved") : "NEMA settings saved", m.success === false); renderNemaSettings(); });

function selectServoTab(v) {
  servoTab = v;
  stopSweep(); setLive(false);
  const nema = v === "nema";
  $("servoMaestro").hidden = nema; $("servoNema").hidden = !nema; $("servoActions").hidden = nema;
  clearInterval(nemaTimer);
  if (nema) { renderNemaSettings(); send("nema_get_status"); nemaTimer = setInterval(() => send("nema_get_status"), 1000); }
  else { chSel = 0; renderChannels(); send("servo_request_config", { maestro: +v }); }
}
$("servoTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  selectSeg($("servoTabs"), b);
  selectServoTab(b.dataset.v);
});
screens.servos = { show: () => selectServoTab(servoTab), hide: () => { stopSweep(); setLive(false); clearInterval(nemaTimer); } };

/* ---------- Controller mappings ---------- */

const INPUTS = {
  left_stick_x: "Left stick X", left_stick_y: "Left stick Y", right_stick_x: "Right stick X", right_stick_y: "Right stick Y",
  left_trigger: "L2 trigger", right_trigger: "R2 trigger",
  button_a: "A button", button_b: "B button", button_x: "X button", button_y: "Y button",
  shoulder_left: "L1 bumper", shoulder_right: "R1 bumper", button_back: "Back / view button", button_menu: "Menu button",
  stick_left_click: "L3 stick click", stick_right_click: "R3 stick click",
  dpad_up: "D-pad up", dpad_down: "D-pad down", dpad_left: "D-pad left", dpad_right: "D-pad right",
  left_trigger_btn: "L2 full press (Deck)", right_trigger_btn: "R2 full press (Deck)",
  grip_left_upper: "L4 grip (Deck)", grip_left_lower: "L5 grip (Deck)", grip_right_upper: "R4 grip (Deck)", grip_right_lower: "R5 grip (Deck)",
  button_left_pad: "Left pad click (Deck)", button_right_pad: "Right pad click (Deck)",
  imu_roll: "IMU roll (Deck)", imu_pitch: "IMU pitch (Deck)",
};
const BEHAVIOURS = {
  direct_servo: "Servo (direct)", multi_servo: "Multi servo", toggle_servo: "Toggle servo", joystick_pair: "Joystick pair",
  differential_tracks: "Tracks (differential)", scene_trigger: "Scene trigger", toggle_scenes: "Toggle scenes",
  nema_stepper: "NEMA stepper", system_control: "System control",
};
const DECK_ONLY_BEHAVIOURS = { imu_tilt: "IMU tilt (Deck)", imu_toggle: "IMU on/off (Deck)" };
const SYSTEM_ACTIONS = { select: "Select", up: "Navigate up", down: "Navigate down", left: "Navigate left", right: "Navigate right", exit: "Exit", restart_pi: "Restart Pi", shutdown_pi: "Shut down Pi", exit_app: "Exit app (Deck)", restart_app: "Restart app (Deck)" };
const NEMA_MODES = { toggle_positions: "Toggle positions", sweep_continuous: "Sweep continuously", direct_control: "Direct control" };
const inputName = (k) => INPUTS[k] || k.replace(/_/g, " ");
const inputGroup = (k) => k.startsWith("imu_") ? "IMU" : k.startsWith("dpad_") ? "D-pad" : /_[xy]$/.test(k) || k === "left_trigger" || k === "right_trigger" ? "Sticks & triggers" : "Buttons";
const MAP_GROUPS = ["All", "Sticks & triggers", "Buttons", "D-pad", "IMU"];

let controllerConfig = {};
let rows = [];
let mapSel = 0, mapGroup = "All", mapDirty = false;

function mappingRows() { return rows; }
on("controller_config_data", (m) => {
  controllerConfig = m.config || {};
  rows = [];
  Object.entries(controllerConfig).forEach(([input, value]) => {
    if (!Array.isArray(value)) return;
    value.forEach((cfg) => { if (cfg && typeof cfg === "object") rows.push({ input, cfg: JSON.parse(JSON.stringify(cfg)) }); });
  });
  mapDirty = false;
  renderMaps();
  if (current === "servos" && servoTab !== "nema") renderChannels();
});
on("controller_config_saved", (m) => {
  if (m.success === false) { toast(m.message || "Mappings not saved", true); return; }
  mapDirty = false; renderMaps(); toast("Mappings saved");
});

function servoLabel(key) {
  const match = /^m(\d)_ch(\d+)$/.exec(key || "");
  if (!match) return key || "Not set";
  const c = (servoConfig[match[1]] || {})[key] || {};
  return `M${match[1]} ch${match[2]}${c.name ? " · " + c.name : ""}`;
}
function mapSummary(cfg) {
  switch (cfg.behavior) {
    case "direct_servo": case "toggle_servo": return servoLabel(cfg.target);
    case "multi_servo": return (cfg.servos || []).map((s) => servoLabel(s.channel).split(" · ")[1] || servoLabel(s.channel)).join(" + ") || "No servos";
    case "joystick_pair": return `X ${servoLabel(cfg.x_servo)} · Y ${servoLabel(cfg.y_servo)}`;
    case "differential_tracks": return `${servoLabel(cfg.left_servo)} / ${servoLabel(cfg.right_servo)}`;
    case "scene_trigger": return cfg.scene || "Not set";
    case "toggle_scenes": return `${cfg.scene_1 || "?"} ⇄ ${cfg.scene_2 || "?"}`;
    case "nema_stepper": return `${NEMA_MODES[cfg.nema_behavior] || "Not set"} ${num(cfg.min_position)}–${num(cfg.max_position)} cm`;
    case "system_control": return SYSTEM_ACTIONS[cfg.system_action] || cfg.system_action || "Not set";
    case "imu_tilt": return `${(cfg.servos || []).length} servo(s)`;
    default: return "";
  }
}
function renderMaps() {
  $("mapFilter").innerHTML = MAP_GROUPS.map((g) => `<button class="cat-chip" aria-pressed="${g === mapGroup}">${esc(g)}</button>`).join("");
  const list = rows.map((r, i) => [r, i]).filter(([r]) => mapGroup === "All" || inputGroup(r.input) === mapGroup);
  $("mapCount").textContent = `${rows.length} mapping${rows.length === 1 ? "" : "s"}`;
  $("mapList").innerHTML = list.length ? list.map(([r, i]) => `<button class="row map-row${i === mapSel ? " sel" : ""}" data-i="${i}">
    <span class="name">${esc(inputName(r.input))}<small>${esc(BEHAVIOURS[r.cfg.behavior] || DECK_ONLY_BEHAVIOURS[r.cfg.behavior] || r.cfg.behavior)}</small></span>${icon("arrow").replace('class="i"', 'class="i arrow-sep"')}<span class="target">${esc(mapSummary(r.cfg))}</span></button>`).join("")
    : `<div class="empty">${connected ? "No mappings in this group" : "Waiting for the robot"}</div>`;
  $("mapDirty").hidden = !mapDirty;
  renderMapEditor();
}

const opt = (value, label, selected) => `<option value="${esc(value)}"${selected ? " selected" : ""}>${esc(label)}</option>`;
const servoOptions = (selected) => opt("", "Not set", !selected) + [1, 2].flatMap((m) => channels(m).map((c) => opt(c.key, servoLabel(c.key), c.key === selected))).join("");
const sceneOptions = (selected) => opt("", "Not set", !selected) + scenes.map((s) => opt(s.label, s.label, s.label === selected)).join("");
const field = (label, inner, wide) => `<div class="field${wide ? " wide" : ""}"><span class="label">${esc(label)}</span>${inner}</div>`;
const select = (key, options) => `<select class="input" data-k="${key}">${options}</select>`;
const numberBox = (key, value, step = 1) => `<div class="stepper" data-step="${step}"><button type="button">−</button><input data-k="${key}" data-num="1" value="${esc(value)}" inputmode="decimal"><button type="button">+</button></div>`;
const switchRow = (key, label, value) => `<div class="toggle-row">${esc(label)}<button class="switch" data-k="${key}" data-bool="1" role="switch" aria-checked="${!!value}" aria-label="${esc(label)}"></button></div>`;

function renderMapEditor() {
  const row = rows[mapSel];
  const ed = $("mapEditor");
  if (!row) {
    $("mapTitle").textContent = "Edit mapping";
    ed.innerHTML = `<p class="note">${rows.length ? "Pick a mapping from the list." : "Add a mapping to get started."}</p>`;
    return;
  }
  const cfg = row.cfg;
  $("mapTitle").textContent = `Edit mapping · ${inputName(row.input)}`;
  if (DECK_ONLY_BEHAVIOURS[cfg.behavior]) {
    ed.innerHTML = `<p class="note">${esc(DECK_ONLY_BEHAVIOURS[cfg.behavior])} is set up on the Steam Deck's Controller screen. It is kept as it is when you save here.</p>
      <button class="btn danger" data-act="delete">${icon("trash")}Delete mapping</button>`;
    return;
  }
  let h = `<div class="fields">${field("Input", select("__input", Object.entries(INPUTS).map(([k, v]) => opt(k, v, k === row.input)).join("")))}
    ${field("Behaviour", select("__behavior", Object.entries(BEHAVIOURS).map(([k, v]) => opt(k, v, k === cfg.behavior)).join("")))}</div>`;
  switch (cfg.behavior) {
    case "direct_servo":
      h += field("Target servo", select("target", servoOptions(cfg.target))) + `<div class="fields">${field("Centre offset (µs)", numberBox("center_offset", num(cfg.center_offset), 10))}</div>` + switchRow("invert", "Invert", cfg.invert);
      break;
    case "multi_servo":
      h += `<span class="label">Servos</span>` + (cfg.servos || []).map((s, i) => `<div class="sub-row">
        <select class="input" data-sub="${i}" data-k="channel">${servoOptions(s.channel)}</select>
        <span class="muted" style="font-weight:700;font-size:13px">Invert</span>
        <button class="switch" data-sub="${i}" data-k="invert" data-bool="1" role="switch" aria-checked="${!!s.invert}" aria-label="Invert"></button>
        <button class="icon-btn" data-act="remove-servo" data-sub="${i}" aria-label="Remove servo">${icon("trash")}</button></div>`).join("") +
        `<button class="btn" data-act="add-servo">${icon("plus")}Add servo</button>`;
      break;
    case "toggle_servo":
      h += field("Target servo", select("target", servoOptions(cfg.target))) +
        `<div class="fields">${field("Position 1 (µs)", numberBox("position_1", num(cfg.position_1, 1500), 10))}${field("Position 2 (µs)", numberBox("position_2", num(cfg.position_2, 1500), 10))}</div>` +
        field("Mode", select("trigger_mode", opt("toggle", "Toggle on press", cfg.trigger_mode !== "hold") + opt("hold", "Hold", cfg.trigger_mode === "hold")));
      break;
    case "joystick_pair":
      h += `<div class="fields">${field("X servo", select("x_servo", servoOptions(cfg.x_servo)))}${field("Y servo", select("y_servo", servoOptions(cfg.y_servo)))}</div>` +
        switchRow("invert_x", "Invert X", cfg.invert_x) + switchRow("invert_y", "Invert Y", cfg.invert_y);
      break;
    case "differential_tracks":
      h += `<div class="fields">${field("Left track", select("left_servo", servoOptions(cfg.left_servo)))}${field("Right track", select("right_servo", servoOptions(cfg.right_servo)))}
        ${field("Forward sensitivity", numberBox("forward_sensitivity", num(cfg.forward_sensitivity, 1), 0.1))}${field("Turn sensitivity", numberBox("turn_sensitivity", num(cfg.turn_sensitivity, 1), 0.1))}</div>` +
        switchRow("invert_left", "Invert left", cfg.invert_left) + switchRow("invert_right", "Invert right", cfg.invert_right);
      break;
    case "scene_trigger":
      h += field("Scene", select("scene", sceneOptions(cfg.scene))) +
        field("Trigger", select("trigger_timing", opt("on_press", "On press", cfg.trigger_timing !== "on_release") + opt("on_release", "On release", cfg.trigger_timing === "on_release")));
      break;
    case "toggle_scenes":
      h += `<div class="fields">${field("Scene 1", select("scene_1", sceneOptions(cfg.scene_1)))}${field("Scene 2", select("scene_2", sceneOptions(cfg.scene_2)))}</div>`;
      break;
    case "nema_stepper":
      h += field("Mode", select("nema_behavior", Object.entries(NEMA_MODES).map(([k, v]) => opt(k, v, k === cfg.nema_behavior)).join(""))) +
        `<div class="fields">${field("Position 1 (cm)", numberBox("min_position", num(cfg.min_position, 1), 0.1))}${field("Position 2 (cm)", numberBox("max_position", num(cfg.max_position, 13), 0.1))}
        ${field("Speed (steps/s)", numberBox("normal_speed", num(cfg.normal_speed, 4000), 100))}${field("Accel (steps/s²)", numberBox("acceleration", num(cfg.acceleration, 3200), 100))}</div>`;
      break;
    case "system_control":
      h += field("Action", select("system_action", Object.entries(SYSTEM_ACTIONS).map(([k, v]) => opt(k, v, k === cfg.system_action)).join("")));
      break;
    default:
      h += `<p class="note">This behaviour has no settings here.</p>`;
  }
  h += `<button class="btn danger" data-act="delete">${icon("trash")}Delete mapping</button>`;
  ed.innerHTML = h;
}
function markMapDirty() { mapDirty = true; $("mapDirty").hidden = false; }
const BEHAVIOUR_DEFAULTS = {
  direct_servo: { target: "", invert: false, center_offset: 0 },
  multi_servo: { servos: [] },
  toggle_servo: { target: "", position_1: 1500, position_2: 1500, trigger_mode: "toggle" },
  joystick_pair: { x_servo: "", y_servo: "", invert_x: false, invert_y: false },
  differential_tracks: { left_servo: "", right_servo: "", invert_left: false, invert_right: false },
  scene_trigger: { scene: "", trigger_timing: "on_press" },
  toggle_scenes: { scene_1: "", scene_2: "" },
  nema_stepper: { nema_behavior: "toggle_positions", min_position: 1, max_position: 13, normal_speed: 4000, acceleration: 3200 },
  system_control: { system_action: "select" },
};
$("mapEditor").addEventListener("change", (e) => {
  const el = e.target.closest("[data-k]");
  const row = rows[mapSel];
  if (!el || !row) return;
  const k = el.dataset.k;
  if (k === "__input") { row.input = el.value; markMapDirty(); renderMaps(); return; }
  if (k === "__behavior") { row.cfg = { behavior: el.value, ...JSON.parse(JSON.stringify(BEHAVIOUR_DEFAULTS[el.value] || {})) }; markMapDirty(); renderMaps(); return; }
  const value = el.dataset.num ? num(el.value) : el.value;
  if (el.dataset.sub !== undefined) row.cfg.servos[+el.dataset.sub][k] = value; else row.cfg[k] = value;
  markMapDirty();
  renderMaps();
});
$("mapEditor").addEventListener("click", (e) => {
  const row = rows[mapSel];
  if (!row) return;
  const sw = e.target.closest(".switch[data-bool]");
  if (sw) {
    const v = !isOn(sw);
    setSwitch(sw, v);
    if (sw.dataset.sub !== undefined) row.cfg.servos[+sw.dataset.sub].invert = v; else row.cfg[sw.dataset.k] = v;
    markMapDirty(); renderMaps(); return;
  }
  const act = e.target.closest("[data-act]");
  if (!act) return;
  if (act.dataset.act === "add-servo") { (row.cfg.servos = row.cfg.servos || []).push({ channel: "", invert: false }); }
  else if (act.dataset.act === "remove-servo") { row.cfg.servos.splice(+act.dataset.sub, 1); }
  else if (act.dataset.act === "delete") { rows.splice(mapSel, 1); mapSel = clamp(mapSel, 0, Math.max(0, rows.length - 1)); }
  markMapDirty(); renderMaps();
});
$("mapList").addEventListener("click", (e) => { const r = e.target.closest(".row"); if (r) { mapSel = +r.dataset.i; renderMaps(); } });
$("mapFilter").addEventListener("click", (e) => { const b = e.target.closest(".cat-chip"); if (b) { mapGroup = b.textContent; renderMaps(); } });
$("mapAdd").onclick = () => {
  const used = new Set(rows.map((r) => r.input));
  const input = Object.keys(INPUTS).find((k) => !used.has(k) && !k.startsWith("imu_")) || "button_a";
  rows.push({ input, cfg: { behavior: "direct_servo", ...BEHAVIOUR_DEFAULTS.direct_servo } });
  mapSel = rows.length - 1; mapGroup = "All";
  markMapDirty(); renderMaps();
};
$("mapSave").onclick = () => {
  const config = {};
  Object.entries(controllerConfig).forEach(([k, v]) => { if (!Array.isArray(v)) config[k] = v; });
  rows.forEach((r) => (config[r.input] = config[r.input] || []).push(r.cfg));
  send("save_controller_config", { config });
};

/* ---------- Bluetooth and calibration ---------- */

on("bluetooth_status", (m) => {
  bluetooth = { ...bluetooth, ...m };
  setSwitch($("btEnable"), m.enabled);
  setBadge($("btBadge"), !m.enabled ? "" : m.connected ? "ok" : "warn", !m.enabled ? "Off" : m.connected ? "Connected" : "Waiting for controller");
  if (m.controller_name) $("btName").textContent = m.controller_name;
  updateControllerChip();
});
$("btEnable").onclick = () => { if (send("set_bluetooth_enabled", { enabled: !isOn($("btEnable")) })) setBadge($("btBadge"), "warn", "Switching"); };
on("controller_info", (m) => {
  const info = m.controller_info || m;
  metric("btName", info.controller_name || (info.connected ? "Controller" : "None"));
  metric("btType", info.controller_type || "–");
  metric("btCounts", info.connected ? `${info.axis_count ?? "?"} / ${info.button_count ?? "?"}` : undefined);
  metric("btCal", info.calibrated ? "Yes" : "No", "", info.calibrated ? "ok" : "warn");
});

let calibrating = false;
let ranges = null;
function resetRanges() { ranges = { left_stick_x: [0, 0], left_stick_y: [0, 0], right_stick_x: [0, 0], right_stick_y: [0, 0] }; }
resetRanges();
bindRange($("dzL"), (v) => (v / 100).toFixed(2));
bindRange($("dzR"), (v) => (v / 100).toFixed(2));
$("dzL").addEventListener("input", () => $("stickL").style.setProperty("--dz", `${$("dzL").value / 2}%`));
$("dzR").addEventListener("input", () => $("stickR").style.setProperty("--dz", `${$("dzR").value / 2}%`));
function drawStick(id, x, y, rx, ry) {
  const stick = $(id);
  const dot = stick.querySelector("i"), box = stick.querySelector("b");
  dot.style.left = `${50 + clamp(x, -1, 1) * 42}%`;
  dot.style.top = `${50 - clamp(y, -1, 1) * 42}%`;
  const l = 50 + rx[0] * 42, r = 50 + rx[1] * 42, t = 50 - ry[1] * 42, b = 50 - ry[0] * 42;
  Object.assign(box.style, { left: `${l}%`, width: `${Math.max(0, r - l)}%`, top: `${t}%`, height: `${Math.max(0, b - t)}%` });
}
on("calibration_data", (m) => {
  if (!calibrating) return;
  Object.keys(ranges).forEach((k) => {
    const v = num(m[k]);
    ranges[k][0] = Math.min(ranges[k][0], v);
    ranges[k][1] = Math.max(ranges[k][1], v);
  });
  drawStick("stickL", num(m.left_stick_x), num(m.left_stick_y), ranges.left_stick_x, ranges.left_stick_y);
  drawStick("stickR", num(m.right_stick_x), num(m.right_stick_y), ranges.right_stick_x, ranges.right_stick_y);
  $("stickLLabel").textContent = `Left stick · ${num(m.left_stick_x).toFixed(2)}, ${num(m.left_stick_y).toFixed(2)}`;
  $("stickRLabel").textContent = `Right stick · ${num(m.right_stick_x).toFixed(2)}, ${num(m.right_stick_y).toFixed(2)}`;
});
function setCalibrating(onState) {
  calibrating = onState;
  $("calToggle").textContent = onState ? "Stop calibration" : "Start calibration";
  setBadge($("calBadge"), onState ? "warn" : "", onState ? "Recording" : "Stopped");
}
$("calToggle").onclick = () => {
  if (calibrating) { send("stop_calibration_mode"); setCalibrating(false); return; }
  if (!bluetooth.enabled) { toast("Turn on Bluetooth controller support first", true); return; }
  resetRanges();
  if (send("start_calibration_mode")) setCalibrating(true);
};
$("calSave").onclick = () => {
  const recorded = Object.values(ranges).some((r) => r[1] - r[0] > 0.5);
  if (!recorded) { toast("Move both sticks to every edge before saving", true); return; }
  // The stream reports Y inverted, so flip it back to the raw axis range
  const y = (r) => [-r[1], -r[0]];
  send("save_calibration", {
    calibration: {
      joystick_ranges: {
        left_stick: { x: ranges.left_stick_x, y: y(ranges.left_stick_y) },
        right_stick: { x: ranges.right_stick_x, y: y(ranges.right_stick_y) },
      },
      dead_zones: { left_stick: $("dzL").value / 100, right_stick: $("dzR").value / 100 },
    },
  });
};
on("calibration_saved", () => { send("stop_calibration_mode"); setCalibrating(false); toast("Calibration saved"); send("get_controller_info"); });
$("calReset").onclick = () => send("reset_controller_calibration");
on("calibration_reset", () => { resetRanges(); toast("Calibration reset"); send("get_controller_info"); });

let ctlView = "map";
$("ctlTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  selectSeg($("ctlTabs"), b);
  ctlView = b.dataset.v;
  $("ctlMap").hidden = ctlView !== "map"; $("mapActions").hidden = ctlView !== "map"; $("ctlBt").hidden = ctlView !== "bt";
  if (ctlView === "bt") { send("get_bluetooth_status"); send("get_controller_info"); }
  else if (calibrating) { send("stop_calibration_mode"); setCalibrating(false); }
});
screens.controller = {
  show: () => { if (!mapDirty) send("get_controller_config"); if (ctlView === "bt") { send("get_bluetooth_status"); send("get_controller_info"); } },
  hide: () => { if (calibrating) { send("stop_calibration_mode"); setCalibrating(false); } },
};

/* ---------- Scene editor ---------- */

let edScenes = [], edSel = 0, edDirty = new Set(), edStructure = false;
let audioFiles = [], bottangoScenes = [];
const cloneScenes = () => scenes.map((s) => ({ ...s, categories: [...(s.categories || [])] }));

function renderSceneEditor() {
  if (!edDirty.size && !edStructure) edScenes = cloneScenes();
  const cats = ["All categories", ...CATEGORY_ORDER];
  if ($("sceneCat").options.length !== cats.length) $("sceneCat").innerHTML = cats.map((c) => opt(c, c, false)).join("");
  const q = $("sceneSearch").value.trim().toLowerCase();
  const cat = $("sceneCat").selectedIndex > 0 ? $("sceneCat").value : null;
  const list = edScenes.map((s, i) => [s, i]).filter(([s]) => (!q || s.label.toLowerCase().includes(q)) && (!cat || (s.categories || []).includes(cat)));
  edSel = clamp(edSel, 0, Math.max(0, edScenes.length - 1));
  $("edList").innerHTML = list.length ? list.map(([s, i]) => `<button class="row${i === edSel ? " sel" : ""}" data-x="${i}">
    <span class="n">${i + 1}</span><span class="name">${esc(s.label || "Unnamed")}${edDirty.has(s) ? ' <span class="dirty">•</span>' : ""}<small>${esc((s.categories || []).join(", ") || "No category")}</small></span>
    <span class="kinds">${kinds(s)}</span><span class="end">${secs(s.duration)}</span></button>`).join("")
    : `<div class="empty">${connected ? "No matching scenes" : "Waiting for the robot"}</div>`;
  const count = edDirty.size + (edStructure ? 1 : 0);
  $("sceneDirty").hidden = !count;
  $("sceneDirty").textContent = edStructure ? "Unsaved changes" : `${edDirty.size} unsaved change${edDirty.size === 1 ? "" : "s"}`;
  renderSceneForm();
}
function renderSceneForm() {
  const s = edScenes[edSel];
  $("edPanel").querySelectorAll("input, select, button").forEach((el) => (el.disabled = !s));
  if (!s) { $("edName").value = ""; $("edCats").innerHTML = ""; return; }
  $("edName").value = s.label;
  $("edCats").innerHTML = CATEGORY_ORDER.map((c) => `<button class="cat-chip" aria-pressed="${(s.categories || []).includes(c)}" data-c="${esc(c)}">${esc(c)}</button>`).join("");
  setSwitch($("edAudio"), s.audio_enabled);
  setSwitch($("edAnim"), s.script_enabled);
  const files = audioFiles.length ? audioFiles : (s.audio_file ? [s.audio_file] : []);
  $("edFile").innerHTML = files.length ? files.map((f) => opt(f, f, f === s.audio_file)).join("") : opt("", "No audio files loaded", true);
  $("edFile").disabled = !s.audio_enabled;
  const names = bottangoScenes.map((b) => b.name);
  if (s.bottango_scene && !names.includes(s.bottango_scene)) names.unshift(s.bottango_scene);
  $("edBottango").innerHTML = names.length ? names.map((n) => opt(n, n, n === s.bottango_scene)).join("") : opt("", "No Bottango scenes loaded", true);
  $("edBottango").disabled = !s.script_enabled;
  $("edDelay").value = num(s.delay);
  $("edDelay").closest(".stepper").querySelectorAll("button, input").forEach((el) => (el.disabled = !(s.audio_enabled && s.script_enabled)));
  $("edDur").textContent = `${secs(s.duration)} (calculated)`;
}
function editScene(fn) { const s = edScenes[edSel]; if (!s) return; fn(s); edDirty.add(s); renderSceneEditor(); }
$("edList").addEventListener("click", (e) => { const r = e.target.closest(".row"); if (r) { edSel = +r.dataset.x; renderSceneEditor(); } });
$("sceneSearch").oninput = renderSceneEditor;
$("sceneCat").onchange = renderSceneEditor;
$("edName").addEventListener("change", () => editScene((s) => (s.label = $("edName").value.trim())));
$("edCats").addEventListener("click", (e) => {
  const b = e.target.closest(".cat-chip");
  if (!b) return;
  editScene((s) => { const set = new Set(s.categories || []); set.has(b.dataset.c) ? set.delete(b.dataset.c) : set.add(b.dataset.c); s.categories = CATEGORY_ORDER.filter((c) => set.has(c)); });
});
$("edAudio").onclick = () => editScene((s) => { s.audio_enabled = !s.audio_enabled; if (s.audio_enabled && !s.audio_file && audioFiles.length) s.audio_file = audioFiles[0]; });
$("edAnim").onclick = () => editScene((s) => { s.script_enabled = !s.script_enabled; if (s.script_enabled && !s.bottango_scene && bottangoScenes.length) s.bottango_scene = bottangoScenes[0].name; });
$("edFile").onchange = () => editScene((s) => (s.audio_file = $("edFile").value));
$("edBottango").onchange = () => editScene((s) => (s.bottango_scene = $("edBottango").value));
$("edDelay").addEventListener("change", () => editScene((s) => (s.delay = Math.max(0, Math.round(num($("edDelay").value))))));
function exportScene(s) {
  const both = s.audio_enabled && s.script_enabled;
  return {
    label: String(s.label || "").trim(),
    emoji: s.emoji || "🎭",
    categories: CATEGORY_ORDER.filter((c) => (s.categories || []).includes(c)),
    audio_enabled: !!s.audio_enabled,
    audio_file: s.audio_enabled ? (s.audio_file || "") : "",
    script_enabled: !!s.script_enabled,
    bottango_scene: s.script_enabled ? (s.bottango_scene || "") : "",
    duration: num(s.duration, 1),
    delay: both ? Math.max(0, Math.round(num(s.delay))) : 0,
  };
}
$("edTest").onclick = () => { const s = edScenes[edSel]; if (s && send("test_scene", { scene: exportScene(s) })) toast(`Testing ${s.label}`); };
on("scene_tested", (m) => { if (m.success === false) toast(`Test failed: ${m.scene_name || ""}`, true); });
$("edDelete").onclick = () => {
  const s = edScenes[edSel];
  if (!s || !confirm(`Delete "${s.label}"? It is removed when you save the configuration.`)) return;
  edScenes.splice(edSel, 1); edDirty.delete(s); edStructure = true; edSel = Math.max(0, edSel - 1);
  renderSceneEditor();
};
$("sceneAdd").onclick = () => {
  let n = edScenes.length + 1;
  while (edScenes.some((s) => s.label === `New Scene ${n}`)) n++;
  const s = { label: `New Scene ${n}`, emoji: "🎭", categories: [], audio_enabled: false, audio_file: "", script_enabled: false, bottango_scene: "", duration: 2, delay: 0 };
  edScenes.push(s); edDirty.add(s); edStructure = true; edSel = edScenes.length - 1;
  $("sceneSearch").value = ""; $("sceneCat").selectedIndex = 0;
  renderSceneEditor();
  $("edName").focus();
};
$("sceneRefresh").onclick = () => {
  if ((edDirty.size || edStructure) && !confirm("Discard unsaved scene changes and reload from the robot?")) return;
  edDirty.clear(); edStructure = false;
  send("refresh_backend"); send("get_scenes");
};
$("sceneSave").onclick = () => {
  const data = edScenes.map(exportScene);
  const names = data.map((s) => s.label);
  if (names.some((n) => !n)) { toast("Every scene needs a name", true); return; }
  if (new Set(names).size !== names.length) { toast("Every scene needs a unique name", true); return; }
  if (send("save_scenes", { scenes: data })) $("sceneSave").disabled = true;
};
on("scenes_saved", (m) => {
  $("sceneSave").disabled = false;
  if (!m.success) { toast(m.message || "Scenes not saved", true); return; }
  edDirty.clear(); edStructure = false;
  if (Array.isArray(m.scenes) && m.scenes.length) { scenes = m.scenes; renderCats(); renderHome(); renderSceneEditor(); }
  send("get_scenes");
  toast(`Saved ${m.count} scenes`);
});
on("audio_files", (m) => { audioFiles = m.files || []; renderSceneForm(); });
on("backend_refresh_response", (m) => {
  if (Array.isArray(m.audio_files)) audioFiles = m.audio_files;
  if (Array.isArray(m.bottango_scenes)) bottangoScenes = m.bottango_scenes;
  renderSceneForm();
  toast(`Loaded ${audioFiles.length} audio files and ${bottangoScenes.length} Bottango scenes`);
});
screens.scenes = { show: () => { if (!audioFiles.length || !bottangoScenes.length) send("refresh_backend"); renderSceneEditor(); } };
addEventListener("beforeunload", (e) => { if (edDirty.size || edStructure || mapDirty || servoDirty[1] || servoDirty[2]) { e.preventDefault(); e.returnValue = ""; } });

/* ---------- Settings ---------- */

bindRange($("volume"), (v) => `${v}%`);
$("volume").addEventListener("change", () => { if (send("set_system_volume", { volume: +$("volume").value })) toast(`Volume ${$("volume").value}%`); });

bindRange($("crowdSpeed"), (v) => `${v}%`);
on("drive_mode", (m) => {
  updateCrowdChip(m);
  setSwitch($("crowd"), m.crowd_mode);
  if (m.crowd_speed_percent !== undefined) setRange($("crowdSpeed"), m.crowd_speed_percent);
  $("crowdSpeed").disabled = !m.crowd_mode;
});
$("crowd").onclick = () => send("set_drive_mode", { crowd_mode: !isOn($("crowd")) });
$("crowdSpeed").addEventListener("change", () => send("set_drive_mode", { crowd_speed_percent: +$("crowdSpeed").value }));

$("esp32Save").onclick = () => {
  const url = $("esp32Url").value.trim();
  if (!/^https?:\/\//.test(url)) { toast("The camera URL must start with http:// or https://", true); return; }
  send("update_camera_url", { esp32_url: url });
};
on("camera_url_updated", (m) => toast(m.success === false ? (m.message || "Camera URL not changed") : "Camera URL updated", m.success === false));
$("netTest").onclick = async () => {
  $("netResult").textContent = "Testing…";
  try {
    const r = await fetch("/api/camera/status", { cache: "no-store" });
    const s = r.ok ? await r.json() : null;
    $("netResult").textContent = s ? `Camera proxy reachable${s.esp32_connected === false || s.connected === false ? ", but the ESP32 is not connected" : ""}.` : "The camera proxy did not answer.";
  } catch { $("netResult").textContent = "The camera proxy did not answer."; }
};

let chemistries = {}, batteryConfig = {};
on("battery_config_data", (m) => {
  chemistries = m.chemistries || {};
  batteryConfig = { ...(m.config || {}) };
  if (m.profile) batteryProfile = m.profile;
  renderBattery();
  if (m.saved) toast("Battery settings saved");
});
function batteryPreview() {
  const chem = chemistries[batteryConfig.chemistry];
  if (!chem) return null;
  const s = num(batteryConfig.series, 4), cell = chem.cell || {};
  return { full: cell.full * s, nominal: cell.nominal * s, empty: cell.empty * s, low: cell.low * s, critical: cell.critical * s };
}
function renderBattery() {
  $("batType").innerHTML = Object.entries(chemistries).map(([k, c]) => opt(k, c.name, k === batteryConfig.chemistry)).join("");
  const chem = chemistries[batteryConfig.chemistry] || {};
  $("batSeries").innerHTML = (chem.series_options || []).map((s) => opt(s, `${s}${chem.capacity_mode === "cells" ? "S" : " cells"}`, s === num(batteryConfig.series))).join("");
  const cells = chem.capacity_mode !== "battery" && chem.capacity_mode !== "batteries";
  $("batParallelField").hidden = !cells; $("batCellField").hidden = !cells; $("batAhField").hidden = cells;
  $("batPacks").value = num(batteryConfig.packs, 1);
  $("batParallel").value = num(batteryConfig.parallel, 1);
  $("batCell").value = num(batteryConfig.cell_mah, 3000);
  $("batAh").value = num(batteryConfig.battery_ah, 20);
  const p = batteryPreview();
  $("batSummary").textContent = p ? `Full ${p.full.toFixed(1)} V · Nominal ${p.nominal.toFixed(1)} V · Empty ${p.empty.toFixed(1)} V` : "–";
  $("batAlerts").textContent = p ? `Low ${p.low.toFixed(1)} V · Critical ${p.critical.toFixed(1)} V` : "–";
  const over = p && batteryConfig.sensor_max_voltage && p.full > num(batteryConfig.sensor_max_voltage) + 0.05;
  $("batWarn").hidden = !over;
  if (over) $("batWarn").textContent = `This pack reaches ${p.full.toFixed(1)} V, above the ${num(batteryConfig.sensor_max_voltage).toFixed(1)} V the voltage sensor can read. Voltage readings will be wrong until the divider is changed.`;
}
$("batType").onchange = () => {
  batteryConfig.chemistry = $("batType").value;
  const options = (chemistries[batteryConfig.chemistry] || {}).series_options || [];
  if (options.length && !options.includes(num(batteryConfig.series))) batteryConfig.series = options[0];
  renderBattery();
};
$("batSeries").onchange = () => { batteryConfig.series = +$("batSeries").value; renderBattery(); };
[["batPacks", "packs", 1, 8], ["batParallel", "parallel", 1, 40], ["batCell", "cell_mah", 100, 20000], ["batAh", "battery_ah", 1, 400]].forEach(([id, key, lo, hi]) =>
  $(id).addEventListener("change", () => { batteryConfig[key] = Math.round(clamp(num($(id).value, lo), lo, hi)); renderBattery(); }));
$("batSave").onclick = () => send("save_battery_config", { config: batteryConfig });

$("logFields").innerHTML = [["__global", "Global"], ...LOG_GROUPS].map(([k, label]) =>
  field(label, `<select class="input" data-log="${k}">${LEVELS.map((l) => opt(l, l, l === "INFO")).join("")}</select>`)).join("");
function showLogLevels(logging) {
  if (!logging) return;
  const levels = logging.module_debug || {};
  $("logFields").querySelectorAll("select").forEach((s) => {
    const v = s.dataset.log === "__global" ? logging.debug_level : levels[s.dataset.log];
    if (v && LEVELS.includes(String(v).toUpperCase())) s.value = String(v).toUpperCase();
  });
}
$("logSave").onclick = () => {
  const module_debug = {};
  let debug_level = "INFO";
  $("logFields").querySelectorAll("select").forEach((s) => { if (s.dataset.log === "__global") debug_level = s.value; else module_debug[s.dataset.log] = s.value; });
  send("update_debug_levels", { debug_level, module_debug });
};
on("debug_levels_updated", (m) => toast(m.success === false ? "Log levels not applied" : "Log levels applied", m.success === false));

async function loadSettingsFile() {
  try {
    const r = await fetch("/api/settings", { cache: "no-store" });
    if (!r.ok) return;
    const s = await r.json();
    if (s.volume !== undefined && s.volume !== null) setRange($("volume"), Math.round(num(s.volume) * 100));
    if (s.esp32_url) $("esp32Url").value = s.esp32_url;
    showLogLevels(s.logging);
  } catch { /* settings file not available */ }
}

$("updBtn").onclick = () => {
  if (!confirm(`Update the robot's backend from the ${$("updBranch").value} branch? The backend restarts when it finishes.`)) return;
  $("updProgress").hidden = false;
  $("updProgress").innerHTML = "<span>Starting update…</span>";
  if (!send("server_update", { branch: $("updBranch").value, repo: UPDATE_REPO })) $("updProgress").hidden = true;
};
on("server_update_progress", (m) => { $("updProgress").hidden = false; $("updProgress").insertAdjacentHTML("beforeend", `<span>${esc(m.message || "")}</span>`); });
on("server_update_complete", (m) => {
  $("updProgress").insertAdjacentHTML("beforeend", `<span style="color:var(${m.success ? "--green" : "--red-text"})">${esc(m.message || (m.success ? "Update finished" : "Update failed"))}</span>`);
  toast(m.success ? "Backend updated. It is restarting." : (m.message || "Update failed"), !m.success);
});

let piAction = null;
document.querySelectorAll("[data-pi]").forEach((b) => (b.onclick = () => {
  piAction = b.dataset.pi;
  $("piConfirm").hidden = false;
  $("piQ").textContent = piAction === "restart" ? "Restart the Pi? Failsafe engages first." : "Shut down the Pi? Failsafe engages first. You will need to power it on again by hand.";
  $("piYes").textContent = piAction === "restart" ? "Restart" : "Shut down";
}));
$("piNo").onclick = () => ($("piConfirm").hidden = true);
$("piYes").onclick = () => { $("piConfirm").hidden = true; send("pi_control", { action: piAction }); };
on("pi_control_response", (m) => toast(m.message || (m.success ? "Done" : "Not available"), !m.success));

screens.settings = { show: () => { send("get_battery_config"); send("get_drive_mode"); loadSettingsFile(); } };
screens.home = { show: () => { renderCats(); renderHome(); } };

renderCats(); renderHome(); renderMaps(); renderSceneEditor();
