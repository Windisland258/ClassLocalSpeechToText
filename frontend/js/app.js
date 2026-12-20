import { api, connectEvents } from "./api.js";
import { applyI18n, lang as uiLang, onLanguageChange, setLanguage, t } from "./i18n.js";

const LANG_CLS = { ja: "ja", zh: "zh", en: "en" };
const CODES = { ja: "JA", zh: "ZH", en: "EN" }; // flag emoji do not render on Windows

const state = {
  config: null,
  settings: {},
  sessions: [],
  currentSession: null,
  filter: "all",
  viewMode: localStorage.getItem("cs_view_mode") || "timeline",
  groupSec: parseInt(localStorage.getItem("cs_group_sec") || "30", 10),
  searchQuery: "",
  sessionSearch: "",
  contentHits: {}, // session id → {hits, snippets} for the sidebar search (titles AND transcripts)
  recorder: { state: "idle", elapsed: 0 },
  recorderAt: 0,
  devices: { mic: [], loopback: [] },
  engine: null,
  recovered: null,
  jobSessionId: null,
};

const el = (id) => document.getElementById(id);

/* ---------------------------------------------------------------- utils */

function formatTime(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`;
}

function formatDate(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

function escapeHtml(str) {
  return String(str ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function showToast(msg, level = "info") {
  const div = document.createElement("div");
  div.className = `toast ${level === "error" ? "error" : level === "warn" ? "warn" : ""}`;
  div.textContent = msg;
  el("toastContainer").appendChild(div);
  setTimeout(() => div.remove(), level === "error" ? 6000 : 3600);
}

function errText(err) {
  if (err && err.key) return t(err.key, err.params || {});
  return err?.message || String(err);
}

function langLabel(code) {
  if (!LANG_CLS[code]) return (code || "AUTO").toUpperCase();
  return `${CODES[code]} · ${t(`lang.${code}`)}`;
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  el("btnThemeToggle").textContent = theme === "dark" ? "☀️" : "🌙";
}

async function patchSettings(patch) {
  try {
    const res = await api.patchSettings(patch);
    state.settings = res.settings;
    return res;
  } catch (err) {
    showToast(errText(err), "error");
    return null;
  }
}

/* ---------------------------------------------------------------- engine */

function renderEngine(info) {
  if (!info) return;
  state.engine = info;
  const dot = el("engineDot");
  dot.className = "status-dot";
  if (info.status === "ready") dot.classList.add("ready");
  else if (info.status === "error") dot.classList.add("error");
  else dot.classList.add("busy");

  el("engineStatusText").textContent = t(info.detail_key || "engine.waiting", info.detail_params || {});
  const prog = el("engineProgress");
  if (info.status === "downloading" && info.download) {
    const d = info.download;
    prog.classList.remove("hidden");
    el("engineProgressFill").style.width = `${Math.max(2, d.pct || 0)}%`;
    el("engineMeta").textContent = d.total_mb
      ? t("engine.download_detail", { done: d.done_mb ?? 0, total: d.total_mb, speed: d.speed_mbs ?? 0, host: d.host || "" })
      : t("engine.connecting", { host: d.host || "" });
    return;
  }
  prog.classList.add("hidden");
  if (info.status === "ready") {
    const dev = info.device === "cuda" ? `GPU · ${info.compute_type}` : `CPU · ${info.compute_type} · ${t("engine.threads", { n: info.cpu_threads })}`;
    el("engineMeta").textContent = `${info.model} · ${dev}${info.fallback ? " · " + t("engine.fallback_tag") : ""}`;
  } else if (info.status === "error") {
    el("engineMeta").textContent = info.error || "";
  } else {
    el("engineMeta").textContent = "";
  }
}

/* ---------------------------------------------------------------- recorder */

function isActive() {
  return ["recording", "paused", "stopping"].includes(state.recorder.state);
}

function renderRecorder() {
  const r = state.recorder;
  const rec = r.state === "recording";
  const paused = r.state === "paused";
  const active = rec || paused;
  el("btnRecord").classList.toggle("recording", active);
  el("btnRecord").disabled = r.state === "stopping";
  el("recordBtnLabel").textContent = r.state === "stopping" ? t("rec.stopping") : active ? t("rec.stop") : t("rec.start");
  el("btnPause").disabled = !active;
  el("pauseIcon").textContent = paused ? "▶" : "⏸";
  el("pauseLabel").textContent = paused ? t("rec.resume") : t("rec.pause");
  el("btnFlushNow").disabled = !rec;
  el("bgHint").classList.toggle("hidden", !active);
  el("bgHint").classList.toggle("paused", paused);
  document.querySelectorAll(".source-btn").forEach((b) => b.classList.toggle("active", b.dataset.source === (r.source || state.settings.source)));
  if (!active) {
    el("vuFill").style.width = "0%";
    el("vuPeak").style.left = "0%";
    el("vadDot").classList.remove("on");
  }
  updateTimer();
  updateAudioPlayer();
}

function updateTimer() {
  const r = state.recorder;
  let sec = r.elapsed || 0;
  if (r.state === "recording") sec += (Date.now() - state.recorderAt) / 1000;
  if (isActive() || !state.currentSession) el("recordTimer").textContent = formatTime(sec);
  else el("recordTimer").textContent = formatTime(state.currentSession.duration || 0);
}

function renderLevel(ev) {
  // map -60..0 dBFS → 0..100%
  const toPct = (db) => Math.max(0, Math.min(100, ((db + 60) / 60) * 100));
  el("vuFill").style.width = `${toPct(ev.rms_db)}%`;
  el("vuPeak").style.left = `${toPct(ev.peak_db)}%`;
  el("vuFill").classList.toggle("hot", ev.peak_db > -3);
  el("vadDot").classList.toggle("on", !!ev.speaking);
}

async function loadDevices() {
  try {
    state.devices = await api.listDevices();
  } catch (err) {
    state.devices = { mic: [], loopback: [], loopback_supported: false };
  }
  renderDeviceSelects();
}

function deviceOptions(list, selected, defaultKey) {
  const opts = [`<option value="">${escapeHtml(t(defaultKey))}</option>`].concat(
    (list || []).map((d) => `<option value="${escapeHtml(d.id)}">${escapeHtml(d.name)}${d.is_default ? " ★" : ""}</option>`)
  );
  return { html: opts.join(""), value: (list || []).some((d) => d.id === selected) ? selected : "" };
}

function renderDeviceSelects() {
  const src = state.recorder.source || state.settings.source || "mic";
  const s = state.settings;
  const main = deviceOptions(state.devices[src], src === "mic" ? s.mic_device : s.loopback_device, src === "mic" ? "device.default_mic" : "device.default_speaker");
  el("deviceSelect").innerHTML = main.html;
  el("deviceSelect").value = main.value;
  const mic = deviceOptions(state.devices.mic, s.mic_device, "device.default_mic");
  el("micDeviceSelect").innerHTML = mic.html;
  el("micDeviceSelect").value = mic.value;
  const loop = deviceOptions(state.devices.loopback, s.loopback_device, "device.default_speaker");
  el("loopDeviceSelect").innerHTML = loop.html;
  el("loopDeviceSelect").value = loop.value;
  const b = state.devices.backends || {};
  let info = t("settings.backend_info", { backends: (b.available || []).join(", ") || "—" });
  if (!state.devices.loopback_supported) info += "<br>" + t("settings.loopback_unsupported");
  el("audioBackendInfo").innerHTML = info;
}

function applyRecorderStatus(st) {
  if (!st || !st.state) return;
  const changed = st.state !== state.recorder.state || st.session_id !== state.recorder.session_id;
  state.recorder = st;
  state.recorderAt = Date.now();
  if (changed) {
    renderRecorder();
    renderSessionList();
  }
}

async function toggleRecord() {
  const r = state.recorder;
  try {
    if (r.state === "recording" || r.state === "paused") {
      applyRecorderStatus(await api.recorderStop());
      showToast(t("toast.stopping"));
      return;
    }
    if (!state.currentSession) await createNewSession();
    const src = state.settings.source || "mic";
    const dev = el("deviceSelect").value;
    applyRecorderStatus(await api.recorderStart(state.currentSession.id, src, dev));
    showToast(t(src === "mic" ? "toast.started_mic" : "toast.started_loopback"));
  } catch (err) {
    showToast(errText(err), "error");
  }
}

async function togglePause() {
  try {
    if (state.recorder.state === "paused") applyRecorderStatus(await api.recorderResume());
    else if (state.recorder.state === "recording") applyRecorderStatus(await api.recorderPause());
  } catch (err) {
    showToast(errText(err), "error");
  }
}

async function switchSource(src) {
  if (src === "loopback" && state.devices.loopback && !state.devices.loopback_supported) {
    showToast(t("settings.loopback_unsupported"), "warn");
  }
  try {
    const dev = src === "mic" ? state.settings.mic_device : state.settings.loopback_device;
    const res = await api.recorderSource(src, dev || "");
    state.settings.source = src;
    state.recorder = { ...state.recorder, ...res };
    state.recorderAt = Date.now();
    renderRecorder();
    renderDeviceSelects();
    if (isActive()) showToast(t("toast.source_switched", { source: t(`source.${src}`) }));
  } catch (err) {
    showToast(errText(err), "error");
  }
}

/* ---------------------------------------------------------------- sessions */

async function refreshSessions() {
  state.sessions = await api.listSessions();
  renderSessionList();
}

function highlight(text, q) {
  const src = String(text || "");
  if (!q) return escapeHtml(src);
  const i = src.toLowerCase().indexOf(q.toLowerCase());
  if (i < 0) return escapeHtml(src.length > 60 ? src.slice(0, 60) + "…" : src);
  const a = Math.max(0, i - 18);
  const b = Math.min(src.length, i + q.length + 30);
  return `${a > 0 ? "…" : ""}${escapeHtml(src.slice(a, i))}<mark>${escapeHtml(src.slice(i, i + q.length))}</mark>${escapeHtml(src.slice(i + q.length, b))}${b < src.length ? "…" : ""}`;
}

let searchTimer = null;
let searchSeq = 0;

function scheduleContentSearch() {
  clearTimeout(searchTimer);
  const q = state.sessionSearch.trim();
  if (!q) {
    state.contentHits = {};
    return;
  }
  searchTimer = setTimeout(async () => {
    const seq = ++searchSeq;
    try {
      const res = await api.search(q);
      if (seq !== searchSeq || q !== state.sessionSearch.trim()) return; // a newer query is on its way
      state.contentHits = Object.fromEntries(res.results.map((r) => [r.session_id, r]));
      renderSessionList();
    } catch (err) {
      console.error(err);
    }
  }, 220);
}

function renderSessionList() {
  const container = el("sessionList");
  const rawQ = state.sessionSearch.trim();
  const q = rawQ.toLowerCase();
  const titleHit = (s) => (s.title || "").toLowerCase().includes(q) || (s.course || "").toLowerCase().includes(q);
  const list = state.sessions.filter((s) => !q || titleHit(s) || state.contentHits[s.id]);
  if (q) {
    // title matches first, then the notes that mention it most; otherwise newest first (stable sort)
    const score = (s) => (titleHit(s) ? 1e6 : 0) + (state.contentHits[s.id]?.hits || 0);
    list.sort((a, b) => score(b) - score(a));
  }
  if (!list.length) {
    container.innerHTML = `<div class="list-empty">${escapeHtml(t("sidebar.no_match"))}</div>`;
    return;
  }
  container.innerHTML = list
    .map((s) => {
      const active = state.currentSession?.id === s.id ? "active" : "";
      const live = state.recorder.session_id === s.id && isActive() ? `<span class="live-tag">● ${escapeHtml(t("sidebar.live"))}</span>` : "";
      return `
        <div class="session-item ${active}" data-id="${s.id}">
          <div class="session-item-title">${live}${escapeHtml(s.title)}</div>
          <div class="session-item-meta">
            ${s.course ? `<span class="session-course-tag">${escapeHtml(s.course)}</span>` : ""}
            <span>${formatDate(s.updated_at)}</span>
            <span>${escapeHtml(t("sidebar.segments", { n: s.segment_count || 0 }))}</span>
            ${s.starred_count > 0 ? `<span>⭐${s.starred_count}</span>` : ""}
          </div>
          ${hitHtml(s.id, rawQ)}
          <button class="session-delete-btn" data-delete-session="${s.id}" title="${escapeHtml(t("sidebar.delete"))}">🗑</button>
        </div>`;
    })
    .join("");
}

function hitHtml(sessionId, q) {
  const hit = q && state.contentHits[sessionId];
  if (!hit) return "";
  const snip = hit.snippets[0];
  return `<div class="session-item-snippet"><span class="snippet-count">${escapeHtml(t("sidebar.hits", { n: hit.hits }))}</span>${
    snip ? `<span class="snippet-time">${formatTime(snip.start_time)}</span>${highlight(snip.text, q)}` : ""
  }</div>`;
}

async function createNewSession() {
  const sess = await api.createSession({ language_mode: el("languageModeSelect").value || state.settings.language_mode });
  await refreshSessions();
  await selectSession(sess.id);
  showToast(t("toast.session_created"));
}

async function selectSession(sessionId) {
  const sess = await api.getSession(sessionId);
  state.currentSession = sess;
  el("sessionTitleInput").value = sess.title || "";
  el("sessionCourseInput").value = sess.course || "";
  el("languageModeSelect").value = sess.language_mode || "auto_cjk_en";
  el("partialBubble").classList.add("hidden");
  updateAudioPlayer();
  updateTimer();
  renderSessionList();
  renderTranscript(true);
  el("sidebar").classList.remove("open");
}

function updateAudioPlayer() {
  const bar = el("audioPlayerBar");
  const player = el("sessionAudioPlayer");
  const sess = state.currentSession;
  const liveHere = sess && state.recorder.session_id === sess.id && isActive();
  if (sess && sess.audio_file && !liveHere) {
    if (player.getAttribute("data-file") !== sess.audio_file || player.getAttribute("data-dur") !== String(sess.duration)) {
      player.src = `${api.audioUrl(sess.audio_file)}?t=${Date.now()}`;
      player.setAttribute("data-file", sess.audio_file);
      player.setAttribute("data-dur", String(sess.duration));
    }
    bar.classList.remove("hidden");
  } else {
    bar.classList.add("hidden");
    if (!player.paused) player.pause();
  }
}

/* ---------------------------------------------------------------- transcript */

function updateFilterCounts() {
  const segs = (state.currentSession?.segments || []).filter((s) => !s.is_marker);
  el("countAll").textContent = segs.length;
  el("countStarred").textContent = segs.filter((s) => s.is_starred).length;
  el("countJa").textContent = segs.filter((s) => s.language === "ja").length;
  el("countZh").textContent = segs.filter((s) => s.language === "zh").length;
  el("countEn").textContent = segs.filter((s) => s.language === "en").length;
}

function groupSegmentsClient(segs, groupSec) {
  const blocks = [];
  let cur = null;
  for (const seg of segs) {
    if (seg.is_marker) {
      if (cur) blocks.push(cur);
      cur = null;
      blocks.push({ is_marker: true, segment: seg });
      continue;
    }
    const st = Number(seg.start_time || 0);
    const en = Number(seg.end_time || st);
    const lg = seg.language || "auto";
    let split = false;
    if (cur) {
      if (groupSec > 0 && st - cur.start_time >= groupSec) split = true;
      else if (st - cur.end_time >= 5) split = true;
      else if (cur.language !== lg && cur.language !== "auto" && lg !== "auto") split = true;
    }
    if (!cur || split) {
      if (cur) blocks.push(cur);
      cur = { is_marker: false, start_time: st, end_time: en, language: lg, segments: [seg] };
    } else {
      cur.segments.push(seg);
      cur.end_time = Math.max(cur.end_time, en);
    }
  }
  if (cur) blocks.push(cur);
  return blocks;
}

function buildDocumentViewHtml(segs) {
  const sess = state.currentSession;
  const blocks = groupSegmentsClient(segs, state.groupSec);
  const body = blocks
    .map((blk) => {
      if (blk.is_marker) {
        const s = blk.segment;
        return `<h3 class="doc-heading"><span>${escapeHtml(s.text)}</span><button class="doc-para-ts" data-seek="${s.start_time}">${formatTime(s.start_time)}</button></h3>`;
      }
      const notes = [];
      let prev = "";
      const spans = blk.segments
        .map((s) => {
          const txt = (s.text || "").trim();
          if (!txt) return "";
          const space = prev && /[A-Za-z0-9]$/.test(prev) && /^[A-Za-z0-9]/.test(txt);
          prev = txt;
          if (s.note) notes.push(s.note);
          return `${space ? " " : ""}<span class="doc-sent${s.is_starred ? " starred" : ""}${s._draft || s.refining ? " refining" : ""}" data-doc-star="${s.id}" title="${escapeHtml(t("doc.sent_tip"))}">${escapeHtml(txt)}</span>`;
        })
        .join("");
      const notesHtml = notes.map((n) => `<div class="doc-para-note">${escapeHtml(t("seg.note_prefix"))}${escapeHtml(n)}</div>`).join("");
      return `<div class="doc-para-block"><div class="doc-para-row"><button class="doc-para-ts" data-seek="${blk.start_time}">${formatTime(blk.start_time)}</button><p class="doc-para-body">${spans}</p></div>${notesHtml}</div>`;
    })
    .join("");
  return `
    <div class="doc-paper">
      <div class="doc-paper-header">
        <div class="doc-paper-title">${escapeHtml(sess?.title || t("export.untitled"))}</div>
        <div class="doc-paper-meta">
          ${sess?.course ? `<span>📚 ${escapeHtml(sess.course)}</span>` : ""}
          <span>🕒 ${formatDate(sess?.created_at)}</span>
          <span>📄 ${escapeHtml(state.groupSec > 0 ? t("doc.grouped", { n: state.groupSec }) : t("doc.continuous"))}</span>
        </div>
      </div>
      <div class="doc-paper-content">${body}</div>
    </div>`;
}

function buildSegmentHtml(seg) {
  if (seg.is_marker) {
    return `
      <div class="marker-card" data-seg-id="${seg.id}">
        <span class="marker-card-title">📌 ${escapeHtml(seg.text)}</span>
        <button class="timestamp-btn" data-seek="${seg.start_time}">${formatTime(seg.start_time)}</button>
        <button class="seg-act-btn" data-del-seg="${seg.id}" title="${escapeHtml(t("seg.delete"))}">🗑</button>
      </div>`;
  }
  const cls = LANG_CLS[seg.language] || "";
  return `
    <article class="segment-card ${seg.is_starred ? "starred" : ""} ${seg._draft || seg.refining ? "draft" : ""}" data-seg-id="${seg.id}">
      <div class="segment-header">
        <div class="segment-meta">
          <button class="timestamp-btn" data-seek="${seg.start_time}" title="${escapeHtml(t("seg.seek"))}">${formatTime(seg.start_time)}</button>
          <span class="lang-badge ${cls}">${escapeHtml(langLabel(seg.language))}</span>
        </div>
        <div class="segment-actions">
          <button class="seg-act-btn ${seg.is_starred ? "starred-active" : ""}" data-star-seg="${seg.id}" title="${escapeHtml(t("seg.star"))}">${seg.is_starred ? "⭐" : "☆"}</button>
          <button class="seg-act-btn" data-note-toggle="${seg.id}" title="${escapeHtml(t("seg.note"))}">💬</button>
          <button class="seg-act-btn" data-copy-seg="${seg.id}" title="${escapeHtml(t("seg.copy"))}">📋</button>
          <button class="seg-act-btn" data-del-seg="${seg.id}" title="${escapeHtml(t("seg.delete"))}">🗑</button>
        </div>
      </div>
      <div class="segment-text" contenteditable="${seg._draft || seg.refining ? "false" : "true"}" spellcheck="false" data-edit-seg="${seg.id}">${escapeHtml(seg.text)}</div>
      <div class="segment-note-box ${seg.note ? "" : "hidden"}" data-note-box="${seg.id}">
        <span>📝</span>
        <input type="text" class="segment-note-input" data-note-input="${seg.id}" value="${escapeHtml(seg.note || "")}" placeholder="${escapeHtml(t("seg.note_ph"))}" />
      </div>
    </article>`;
}

function filteredSegments() {
  const segs = state.currentSession?.segments || [];
  const q = state.searchQuery.trim().toLowerCase();
  return segs.filter((seg) => {
    if (seg.is_marker) return state.filter === "all" && !q;
    if (state.filter === "starred" && !seg.is_starred) return false;
    if (["ja", "zh", "en"].includes(state.filter) && seg.language !== state.filter) return false;
    if (q && !(seg.text || "").toLowerCase().includes(q) && !(seg.note || "").toLowerCase().includes(q)) return false;
    return true;
  });
}

function renderTranscript(scrollBottom = false) {
  const listEl = el("segmentsList");
  const segs = state.currentSession?.segments || [];
  updateFilterCounts();
  if (!segs.length) {
    el("emptyState").classList.remove("hidden");
    listEl.innerHTML = "";
    return;
  }
  el("emptyState").classList.add("hidden");
  const list = filteredSegments();
  if (!list.length) {
    listEl.innerHTML = `<div class="list-empty big">${escapeHtml(t("filter.no_results"))}</div>`;
    return;
  }
  // Don't clobber an inline edit in progress
  const editing = document.activeElement && listEl.contains(document.activeElement);
  if (editing && !scrollBottom) return;
  listEl.innerHTML = state.viewMode === "document" ? buildDocumentViewHtml(list) : list.map(buildSegmentHtml).join("");
  if (scrollBottom && el("chkAutoScroll").checked) {
    const c = el("transcriptContainer");
    c.scrollTop = c.scrollHeight;
  }
}

let docRenderTimer = null;

function scheduleFullRender(scroll) {
  // Document view regroups paragraphs: re-render at most twice a second, not on every sentence
  if (docRenderTimer) return;
  docRenderTimer = setTimeout(() => {
    docRenderTimer = null;
    renderTranscript(scroll);
  }, 500);
}

function upsertSegment(seg, scroll) {
  const sess = state.currentSession;
  if (!sess || seg.session_id !== sess.id) return;
  const listEl = el("segmentsList");
  const idx = sess.segments.findIndex((s) => s.id === seg.id);
  const isNew = idx < 0;
  if (!isNew) sess.segments[idx] = seg;
  else {
    sess.segments.push(seg);
    sess.segments.sort((a, b) => a.start_time - b.start_time || a.created_at - b.created_at);
  }
  updateFilterCounts();
  const editing = document.activeElement && listEl.contains(document.activeElement);
  if (editing) return;
  const plain = state.viewMode === "timeline" && state.filter === "all" && !state.searchQuery.trim();
  if (!plain || el("emptyState").offsetParent !== null || !listEl.firstElementChild) {
    if (state.viewMode === "document") scheduleFullRender(scroll);
    else renderTranscript(scroll);
    return;
  }
  // Fast path for long lectures: touch only the one card instead of rebuilding hundreds of them
  const html = buildSegmentHtml(seg);
  const existing = listEl.querySelector(`[data-seg-id="${seg.id}"]`);
  if (existing) existing.outerHTML = html;
  else if (sess.segments[sess.segments.length - 1].id === seg.id) listEl.insertAdjacentHTML("beforeend", html);
  else return renderTranscript(scroll);
  if (scroll && el("chkAutoScroll").checked) {
    const c = el("transcriptContainer");
    c.scrollTop = c.scrollHeight;
  }
}

function applyViewMode(mode) {
  state.viewMode = mode === "document" ? "document" : "timeline";
  localStorage.setItem("cs_view_mode", state.viewMode);
  el("viewSwitcher").querySelectorAll(".view-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === state.viewMode));
  el("groupSecSelect").classList.toggle("hidden", state.viewMode !== "document");
  el("groupSecSelect").value = String(state.groupSec);
}

/* ---------------------------------------------------------------- tools */

async function starLatestSegment() {
  const segs = (state.currentSession?.segments || []).filter((s) => !s.is_marker);
  if (!segs.length) return showToast(t("toast.nothing_to_star"));
  const latest = segs[segs.length - 1];
  const updated = await api.updateSegment(latest.id, { is_starred: !latest.is_starred });
  Object.assign(latest, updated);
  renderTranscript();
  showToast(updated.is_starred ? t("toast.starred") : t("toast.unstarred"));
}

function openMarkerModal() {
  el("markerTitleInput").value = "";
  el("markerModal").classList.remove("hidden");
  setTimeout(() => el("markerTitleInput").focus(), 50);
}

async function insertSectionMarker() {
  const text = el("markerTitleInput").value.trim();
  if (!text || !state.currentSession) return;
  let sec = state.currentSession.duration || 0;
  if (state.recorder.session_id === state.currentSession.id && isActive()) {
    sec = state.recorder.elapsed + (state.recorder.state === "recording" ? (Date.now() - state.recorderAt) / 1000 : 0);
  }
  await api.addSegment(state.currentSession.id, { start_time: sec, end_time: sec, text, language: "auto", is_marker: true });
  el("markerModal").classList.add("hidden");
  showToast(t("toast.marker_added", { text }));
}

async function handleFileUpload(file) {
  if (!file) return;
  if (isActive()) return showToast(t("error.stop_recording_first"), "warn");
  try {
    el("jobBanner").classList.remove("hidden");
    el("jobMessage").textContent = t("job.uploading", { name: file.name });
    el("jobProgressFill").style.width = "3%";
    const res = await api.uploadFile(file, el("languageModeSelect").value || "auto_cjk_en");
    state.jobSessionId = res.session_id;
    await refreshSessions();
    await selectSession(res.session_id);
  } catch (err) {
    el("jobBanner").classList.add("hidden");
    showToast(errText(err), "error");
  }
}

function renderJob(job) {
  el("jobBanner").classList.remove("hidden");
  el("jobMessage").textContent = t(job.key, job.params || {});
  el("jobProgressFill").style.width = `${Math.max(3, job.progress || 0)}%`;
  if (job.status === "completed" || job.status === "error") {
    showToast(t(job.key, job.params || {}), job.status === "error" ? "error" : "info");
    setTimeout(() => el("jobBanner").classList.add("hidden"), 3000);
    if (state.currentSession?.id === job.session_id) {
      api.getSession(job.session_id).then((s) => {
        state.currentSession = s;
        updateAudioPlayer();
        renderTranscript();
      });
    }
    refreshSessions();
  }
}

/* ---------------------------------------------------------------- settings modal */

function fillSelectOptions() {
  const langSel = el("languageModeSelect");
  const cur = langSel.value || state.currentSession?.language_mode || state.settings.language_mode;
  langSel.innerHTML = (state.config?.language_modes || []).map((id) => `<option value="${id}">${escapeHtml(t(`langmode.${id}`))}</option>`).join("");
  langSel.value = cur || "auto_cjk_en";

  const models = state.config?.models || [];
  el("modelSelect").innerHTML =
    `<option value="auto">${escapeHtml(t("model.auto"))}</option>` +
    models
      .map((m) => `<option value="${m.id}">${m.downloaded ? "✅ " : "⬇️ "}${m.id} · ${m.size_mb >= 1000 ? (m.size_mb / 1024).toFixed(1) + " GB" : m.size_mb + " MB"} · ${escapeHtml(t(`model.desc.${m.id}`))}</option>`)
      .join("");
  el("modelSelect").value = state.settings.model || "auto";
}

async function renderStorage(summary) {
  const box = el("storageInfo");
  if (!box) return;
  try {
    const s = summary && summary.wav_count !== undefined ? summary : await api.audioStorage();
    el("storageText").textContent = t("settings.storage", s);
    const btn = el("btnCompressAll");
    btn.textContent = t("settings.compress_all", { n: s.compressible });
    btn.disabled = !s.compressible || !s.encoder;
    box.classList.remove("hidden");
  } catch {
    box.classList.add("hidden");
  }
}

function renderSettingsForm() {
  const s = state.settings;
  el("gainRange").value = s.gain_db;
  el("gainVal").textContent = `${s.gain_db > 0 ? "+" : ""}${s.gain_db} dB`;
  el("chkAutoGain").checked = s.auto_gain;
  el("chkNoise").checked = s.noise_reduction;
  el("chkCompress").checked = s.compress_audio !== false;
  renderStorage();
  el("pauseRange").value = s.pause_sec;
  el("pauseRangeVal").textContent = t("unit.seconds", { n: Number(s.pause_sec).toFixed(1) });
  el("maxSentRange").value = s.max_sentence_sec;
  el("maxSentVal").textContent = t("unit.seconds", { n: Math.round(s.max_sentence_sec) });
  document.querySelectorAll("input[name=computeMode]").forEach((r) => (r.checked = r.value === s.compute_mode));
  el("chkSimplifyZh").checked = s.simplify_zh;
  el("chkContext").checked = s.use_context;
  el("chkPreview").checked = s.fast_preview;
  document.querySelectorAll("input[name=uiLang]").forEach((r) => (r.checked = r.value === uiLang()));
  el("chkOverlayAuto").checked = s.overlay_auto_show;
  el("ovFontRange").value = s.overlay_font_size;
  el("ovFontVal").textContent = s.overlay_font_size;
  el("ovOpacityRange").value = Math.round(s.overlay_opacity * 100);
  el("ovOpacityVal").textContent = `${Math.round(s.overlay_opacity * 100)}%`;
  fillSelectOptions();
  renderDeviceSelects();
}

async function renderHardware(refresh = false) {
  const panel = el("hwPanel");
  panel.innerHTML = `<div class="hw-loading">${escapeHtml(t("hw.detecting"))}</div>`;
  try {
    const res = await api.getHardware(refresh);
    const hw = res.hardware;
    const plan = res.plans[state.settings.compute_mode || "auto"];
    const gpu = hw.cuda_devices > 0 ? `${escapeHtml(hw.gpu_name)} · ${hw.vram_gb ? hw.vram_gb + " GB" : "?"}` : t("hw.no_gpu");
    panel.innerHTML = `
      <div class="hw-grid">
        <span>${escapeHtml(t("hw.cpu"))}</span><b>${escapeHtml(hw.cpu_name)} (${hw.cpu_physical}C/${hw.cpu_logical}T)</b>
        <span>${escapeHtml(t("hw.ram"))}</span><b>${hw.ram_gb} GB</b>
        <span>${escapeHtml(t("hw.gpu"))}</span><b>${gpu}</b>
        ${hw.apple_silicon ? `<span></span><b>${escapeHtml(t("hw.apple_note"))}</b>` : ""}
        <span>${escapeHtml(t("hw.plan"))}</span><b>${escapeHtml(t(`tier.${plan.tier}`))} — ${plan.model} · ${plan.device.toUpperCase()} ${plan.compute_type}${plan.device === "cpu" ? " · " + escapeHtml(t("engine.threads", { n: plan.cpu_threads })) : ""}</b>
      </div>
      <button class="btn btn-ghost btn-sm" id="btnHwRefresh">🔄 ${escapeHtml(t("hw.refresh"))}</button>`;
    el("btnHwRefresh").onclick = () => renderHardware(true);
  } catch (err) {
    panel.textContent = errText(err);
  }
}

async function renderGlossary() {
  try {
    const g = await api.getGlossary();
    const sel = new Set(g.selected || []);
    el("domainGrid").innerHTML = g.domains
      .map((d) => `<label class="domain-chip"><input type="checkbox" value="${d.id}" ${sel.has(d.id) ? "checked" : ""}/> ${escapeHtml(t(`glossary.domain.${d.id}`))} <small>${d.count}</small></label>`)
      .join("");
    el("customGlossary").value = g.custom || "";
    el("customGlossary").placeholder = t("glossary.placeholder");
  } catch (err) {
    showToast(errText(err), "error");
  }
}

function openSettings(tab = "audio") {
  renderSettingsForm();
  switchTab(tab);
  el("settingsModal").classList.remove("hidden");
  loadDevices();
  if (tab === "engine") renderHardware();
}

function switchTab(tab) {
  document.querySelectorAll("#settingsTabs .tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("hidden", p.dataset.pane !== tab));
  if (tab === "engine") renderHardware();
  if (tab === "glossary") renderGlossary();
}

/* ---------------------------------------------------------------- events from backend */

function handleEvent(ev) {
  switch (ev.type) {
    case "engine":
      renderEngine(ev.engine);
      if (ev.engine.status === "ready" && state.config) api.getConfig().then((c) => { state.config = c; fillSelectOptions(); });
      break;
    case "recorder": {
      const prev = state.recorder;
      applyRecorderStatus(ev.recorder);
      if (prev.state === "idle" && ev.recorder.state === "recording" && ev.recorder.session_id && state.currentSession?.id !== ev.recorder.session_id) {
        selectSession(ev.recorder.session_id); // e.g. started from the floating caption bar
      }
      break;
    }
    case "level":
      if (state.recorder.state === "recording") renderLevel(ev);
      break;
    case "partial":
      if (ev.session_id === state.currentSession?.id && ev.text) {
        el("partialBubble").classList.remove("hidden");
        el("partialText").textContent = ev.text;
        const b = el("partialLangBadge");
        b.textContent = langLabel(ev.language);
        b.className = `lang-badge ${LANG_CLS[ev.language] || ""}`;
        if (el("chkAutoScroll").checked) el("transcriptContainer").scrollTop = el("transcriptContainer").scrollHeight;
      } else if (!ev.text) {
        el("partialBubble").classList.add("hidden");
      }
      break;
    case "segment":
      upsertSegment(ev.segment, true);
      if (ev.session_id === state.currentSession?.id) {
        const item = state.sessions.find((s) => s.id === ev.session_id);
        if (item && !ev.segment.is_marker) item.segment_count = (state.currentSession.segments || []).filter((s) => !s.is_marker).length;
        renderSessionList();
      }
      break;
    case "segment_updated":
      upsertSegment(ev.segment, false);
      break;
    case "draft": {
      // instant SenseVoice text; replaced in place when Whisper's accurate version (same id) arrives
      const sess = state.currentSession;
      if (!sess || ev.session_id !== sess.id) break;
      const existing = sess.segments.find((s) => s.id === ev.segment.id);
      if (existing && !existing._draft) break; // final already there
      upsertSegment({ ...ev.segment, _draft: true }, true);
      el("partialBubble").classList.add("hidden");
      break;
    }
    case "draft_drop":
      if (state.currentSession && ev.session_id === state.currentSession.id) {
        state.currentSession.segments = state.currentSession.segments.filter((s) => s.id !== ev.segment_id || !s._draft);
        renderTranscript();
      }
      break;
    case "stopped":
      el("partialBubble").classList.add("hidden");
      if (state.currentSession?.id === ev.session_id) {
        state.currentSession.duration = ev.duration;
        state.currentSession.audio_file = ev.audio_file;
        updateAudioPlayer();
      }
      refreshSessions();
      showToast(t("toast.stopped", { time: formatTime(ev.duration) }));
      break;
    case "toast":
      showToast(t(ev.key, ev), ev.level);
      break;
    case "audio_compressed":
      if (state.currentSession?.id === ev.session_id) {
        const player = el("sessionAudioPlayer");
        const pos = player.currentTime || 0;
        const playing = !player.paused;
        state.currentSession.audio_file = ev.audio_file;
        updateAudioPlayer();
        player.addEventListener("loadedmetadata", () => {
          player.currentTime = pos;
          if (playing) player.play().catch(() => {});
        }, { once: true });
      }
      showToast(t("toast.audio_compressed", ev));
      renderStorage();
      break;
    case "audio_storage":
      renderStorage(ev);
      break;
    case "job":
      renderJob(ev.job);
      break;
    case "recovered":
      state.recovered = ev;
      el("recoveryText").textContent = t("recovery.text", { title: ev.title, n: ev.restored, time: formatTime(ev.duration) });
      el("recoveryBanner").classList.remove("hidden");
      break;
    case "ui_lang":
      if (ev.lang !== uiLang()) setLanguage(ev.lang);
      break;
    case "settings":
      state.settings = ev.settings;
      if (ev.changed?.includes("theme")) applyTheme(ev.settings.theme);
      break;
  }
}

/* ---------------------------------------------------------------- bindings */

function bindEvents() {
  el("btnNewSession").addEventListener("click", createNewSession);
  el("btnTriggerUpload").addEventListener("click", () => el("fileUploadInput").click());
  el("fileUploadInput").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (f) handleFileUpload(f);
    e.target.value = "";
  });
  el("sessionSearchInput").addEventListener("input", (e) => {
    state.sessionSearch = e.target.value;
    if (!state.sessionSearch.trim()) state.contentHits = {};
    renderSessionList();
    scheduleContentSearch();
  });
  el("sessionList").addEventListener("click", async (e) => {
    const del = e.target.closest("[data-delete-session]");
    if (del) {
      e.stopPropagation();
      const id = del.getAttribute("data-delete-session");
      if (!confirm(t("confirm.delete_session"))) return;
      try {
        await api.deleteSession(id);
      } catch (err) {
        return showToast(errText(err), "error");
      }
      await refreshSessions();
      if (state.currentSession?.id === id) {
        if (state.sessions.length) await selectSession(state.sessions[0].id);
        else await createNewSession();
      }
      showToast(t("toast.session_deleted"));
      return;
    }
    const item = e.target.closest(".session-item");
    if (item) {
      const id = item.getAttribute("data-id");
      const q = state.sessionSearch.trim();
      await selectSession(id);
      if (q && state.contentHits[id]) {
        el("transcriptSearchInput").value = q;
        state.searchQuery = q;
        renderTranscript();
      }
    }
  });

  let metaTimer = null;
  const saveMeta = () => {
    if (!state.currentSession) return;
    clearTimeout(metaTimer);
    metaTimer = setTimeout(async () => {
      const updated = await api.updateSession(state.currentSession.id, {
        title: el("sessionTitleInput").value.trim() || t("export.untitled"),
        course: el("sessionCourseInput").value.trim(),
      });
      state.currentSession.title = updated.title;
      state.currentSession.course = updated.course;
      refreshSessions();
    }, 450);
  };
  el("sessionTitleInput").addEventListener("input", saveMeta);
  el("sessionCourseInput").addEventListener("input", saveMeta);

  el("languageModeSelect").addEventListener("change", async (e) => {
    const mode = e.target.value;
    if (state.currentSession) {
      await api.updateSession(state.currentSession.id, { language_mode: mode });
      state.currentSession.language_mode = mode;
    } else {
      await patchSettings({ language_mode: mode });
    }
    showToast(t("toast.langmode", { mode: t(`langmode.${mode}`) }));
  });

  el("uiLangSelect").addEventListener("change", async (e) => {
    await patchSettings({ ui_lang: e.target.value });
    await setLanguage(e.target.value);
  });

  el("btnRecord").addEventListener("click", toggleRecord);
  el("btnPause").addEventListener("click", togglePause);
  el("sourceToggle").addEventListener("click", (e) => {
    const b = e.target.closest(".source-btn");
    if (b && b.dataset.source !== (state.recorder.source || state.settings.source)) switchSource(b.dataset.source);
  });
  el("deviceSelect").addEventListener("change", async (e) => {
    const src = state.recorder.source || state.settings.source || "mic";
    await patchSettings({ [src === "mic" ? "mic_device" : "loopback_device"]: e.target.value });
    if (isActive()) await switchSource(src);
  });
  el("btnFlushNow").addEventListener("click", () => api.recorderFlush());
  el("btnStarLatest").addEventListener("click", starLatestSegment);
  el("btnAddMarker").addEventListener("click", openMarkerModal);
  el("btnCloseMarker").addEventListener("click", () => el("markerModal").classList.add("hidden"));
  el("btnCancelMarker").addEventListener("click", () => el("markerModal").classList.add("hidden"));
  el("btnConfirmMarker").addEventListener("click", insertSectionMarker);
  el("markerTitleInput").addEventListener("keydown", (e) => e.key === "Enter" && insertSectionMarker());

  el("btnOverlay").addEventListener("click", () => api.showOverlay(true).catch((err) => showToast(errText(err), "error")));

  el("filterPills").addEventListener("click", (e) => {
    const btn = e.target.closest(".pill");
    if (!btn) return;
    el("filterPills").querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    state.filter = btn.dataset.filter;
    renderTranscript();
  });
  el("transcriptSearchInput").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    renderTranscript();
  });
  el("viewSwitcher").addEventListener("click", (e) => {
    const b = e.target.closest(".view-btn");
    if (!b) return;
    applyViewMode(b.dataset.view);
    renderTranscript();
  });
  el("groupSecSelect").addEventListener("change", (e) => {
    state.groupSec = parseInt(e.target.value, 10);
    localStorage.setItem("cs_group_sec", String(state.groupSec));
    renderTranscript();
  });

  el("segmentsList").addEventListener("click", async (e) => {
    const find = (id) => state.currentSession.segments.find((s) => s.id === id);
    const docSent = e.target.closest("[data-doc-star]");
    if (docSent) {
      const seg = find(docSent.dataset.docStar);
      if (seg) Object.assign(seg, await api.updateSegment(seg.id, { is_starred: !seg.is_starred }));
      return renderTranscript();
    }
    const seek = e.target.closest("[data-seek]");
    if (seek) {
      const player = el("sessionAudioPlayer");
      if (!el("audioPlayerBar").classList.contains("hidden")) {
        player.currentTime = parseFloat(seek.dataset.seek || "0");
        player.play().catch(() => {});
      }
      return;
    }
    const star = e.target.closest("[data-star-seg]");
    if (star) {
      const seg = find(star.dataset.starSeg);
      if (seg) Object.assign(seg, await api.updateSegment(seg.id, { is_starred: !seg.is_starred }));
      renderTranscript();
      return refreshSessions();
    }
    const noteToggle = e.target.closest("[data-note-toggle]");
    if (noteToggle) {
      const box = el("segmentsList").querySelector(`[data-note-box="${noteToggle.dataset.noteToggle}"]`);
      if (box) {
        box.classList.toggle("hidden");
        if (!box.classList.contains("hidden")) box.querySelector("input")?.focus();
      }
      return;
    }
    const copy = e.target.closest("[data-copy-seg]");
    if (copy) {
      const seg = find(copy.dataset.copySeg);
      if (seg) {
        await navigator.clipboard.writeText(seg.text);
        showToast(t("toast.copied"));
      }
      return;
    }
    const del = e.target.closest("[data-del-seg]");
    if (del) {
      await api.deleteSegment(del.dataset.delSeg);
      state.currentSession.segments = state.currentSession.segments.filter((s) => s.id !== del.dataset.delSeg);
      renderTranscript();
      refreshSessions();
    }
  });

  el("segmentsList").addEventListener("focusout", async (e) => {
    const edit = e.target.closest("[data-edit-seg]");
    if (edit) {
      const seg = state.currentSession.segments.find((s) => s.id === edit.dataset.editSeg);
      const txt = edit.textContent.trim();
      if (seg && txt && txt !== seg.text) {
        Object.assign(seg, await api.updateSegment(seg.id, { text: txt }));
        showToast(t("toast.saved"));
      }
      return;
    }
    const note = e.target.closest("[data-note-input]");
    if (note) {
      const seg = state.currentSession.segments.find((s) => s.id === note.dataset.noteInput);
      const val = note.value.trim();
      if (seg && val !== (seg.note || "")) {
        Object.assign(seg, await api.updateSegment(seg.id, { note: val }));
        showToast(t("toast.note_saved"));
      }
    }
  });
  el("segmentsList").addEventListener("keydown", (e) => {
    if (e.target.matches("[data-note-input]") && e.key === "Enter") e.target.blur();
  });

  // export
  const dropdown = el("btnExportMenu").closest(".dropdown");
  el("btnExportMenu").addEventListener("click", (e) => {
    e.stopPropagation();
    dropdown.classList.toggle("open");
  });
  document.addEventListener("click", () => dropdown.classList.remove("open"));
  el("exportMenu").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-export]");
    const sess = state.currentSession;
    if (btn && sess) {
      const type = btn.dataset.export;
      const base = { groupSec: state.groupSec, lang: uiLang() };
      const style = state.viewMode === "document" ? "document" : "timeline";
      const map = {
        md: ["md", { ...base, style: "timeline" }],
        txt: ["txt", { ...base, style }],
        srt: ["srt", base],
        "docx-doc": ["docx", { ...base, style: "document" }],
        "docx-timeline": ["docx", { ...base, style: "timeline" }],
        "md-starred": ["md", { ...base, style: "timeline", starredOnly: true }],
      };
      const [fmt, opts] = map[type];
      window.location.href = api.exportUrl(sess.id, fmt, opts);
      dropdown.classList.remove("open");
      return;
    }
    if (e.target.closest("#btnCopyAll") && sess) {
      const text = sess.segments.map((s) => (s.is_marker ? `\n【${s.text}】` : `[${formatTime(s.start_time)}] ${s.text}`)).join("\n");
      await navigator.clipboard.writeText(text.trim());
      showToast(t("toast.copied_all"));
      dropdown.classList.remove("open");
    }
  });

  // settings
  el("btnSettings").addEventListener("click", () => openSettings("audio"));
  el("btnEngineSettings").addEventListener("click", () => openSettings("engine"));
  el("settingsTabs").addEventListener("click", (e) => {
    const b = e.target.closest(".tab-btn");
    if (b) switchTab(b.dataset.tab);
  });
  const closeSettings = () => el("settingsModal").classList.add("hidden");
  el("btnCloseSettings").addEventListener("click", closeSettings);
  el("btnSaveSettings").addEventListener("click", closeSettings);

  el("micDeviceSelect").addEventListener("change", (e) => patchSettings({ mic_device: e.target.value }).then(renderDeviceSelects));
  el("loopDeviceSelect").addEventListener("change", (e) => patchSettings({ loopback_device: e.target.value }).then(renderDeviceSelects));
  el("gainRange").addEventListener("input", (e) => (el("gainVal").textContent = `${e.target.value > 0 ? "+" : ""}${e.target.value} dB`));
  el("gainRange").addEventListener("change", (e) => patchSettings({ gain_db: Number(e.target.value) }));
  el("chkAutoGain").addEventListener("change", (e) => patchSettings({ auto_gain: e.target.checked }));
  el("chkCompress").addEventListener("change", (e) => patchSettings({ compress_audio: e.target.checked }));
  el("btnCompressAll").addEventListener("click", async () => {
    try {
      const res = await api.compressAllAudio();
      showToast(t("toast.compress_all_started", { n: res.queued }));
      el("btnCompressAll").disabled = true;
    } catch (err) {
      showToast(errText(err), "error");
    }
  });
  el("chkNoise").addEventListener("change", (e) => {
    patchSettings({ noise_reduction: e.target.checked });
    if (isActive()) showToast(t("toast.applies_next_start"), "info");
  });
  el("pauseRange").addEventListener("input", (e) => (el("pauseRangeVal").textContent = t("unit.seconds", { n: Number(e.target.value).toFixed(1) })));
  el("pauseRange").addEventListener("change", (e) => patchSettings({ pause_sec: Number(e.target.value) }));
  el("maxSentRange").addEventListener("input", (e) => (el("maxSentVal").textContent = t("unit.seconds", { n: e.target.value })));
  el("maxSentRange").addEventListener("change", (e) => patchSettings({ max_sentence_sec: Number(e.target.value) }));

  el("computeModeRadios").addEventListener("change", async (e) => {
    if (e.target.name !== "computeMode") return;
    await patchSettings({ compute_mode: e.target.value });
    renderHardware();
  });
  el("modelSelect").addEventListener("change", async (e) => {
    await patchSettings({ model: e.target.value });
    renderHardware();
  });
  el("chkSimplifyZh").addEventListener("change", (e) => patchSettings({ simplify_zh: e.target.checked }));
  el("chkContext").addEventListener("change", (e) => patchSettings({ use_context: e.target.checked }));
  el("chkPreview").addEventListener("change", (e) => patchSettings({ fast_preview: e.target.checked }));

  el("domainGrid").addEventListener("change", () => {
    const sel = [...el("domainGrid").querySelectorAll("input:checked")].map((i) => i.value);
    patchSettings({ glossary_domains: sel });
  });
  el("btnSaveGlossary").addEventListener("click", async () => {
    try {
      const r = await api.saveGlossary(el("customGlossary").value);
      showToast(t("toast.glossary_saved", { terms: r.terms, rules: r.rules }));
    } catch (err) {
      showToast(errText(err), "error");
    }
  });
  el("btnImportGlossary").addEventListener("click", () => el("glossaryFileInput").click());
  el("glossaryFileInput").addEventListener("change", async (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    try {
      const r = await api.importGlossary(f);
      el("customGlossary").value = r.custom;
      showToast(t("toast.glossary_saved", { terms: r.terms, rules: r.rules }));
    } catch (err) {
      showToast(errText(err), "error");
    }
  });

  el("uiLangRadios").addEventListener("change", async (e) => {
    if (e.target.name !== "uiLang") return;
    await patchSettings({ ui_lang: e.target.value });
    await setLanguage(e.target.value);
  });
  el("chkOverlayAuto").addEventListener("change", (e) => patchSettings({ overlay_auto_show: e.target.checked }));
  el("ovFontRange").addEventListener("input", (e) => (el("ovFontVal").textContent = e.target.value));
  el("ovFontRange").addEventListener("change", (e) => patchSettings({ overlay_font_size: Number(e.target.value) }));
  el("ovOpacityRange").addEventListener("input", (e) => (el("ovOpacityVal").textContent = `${e.target.value}%`));
  el("ovOpacityRange").addEventListener("change", (e) => patchSettings({ overlay_opacity: Number(e.target.value) / 100 }));

  el("btnThemeToggle").addEventListener("click", async () => {
    const next = (state.settings.theme || "light") === "dark" ? "light" : "dark";
    applyTheme(next);
    await patchSettings({ theme: next });
  });
  el("btnOpenSidebar").addEventListener("click", () => el("sidebar").classList.add("open"));
  el("btnCloseSidebar").addEventListener("click", () => el("sidebar").classList.remove("open"));

  el("btnOpenRecovered").addEventListener("click", () => {
    if (state.recovered) selectSession(state.recovered.session_id);
    el("recoveryBanner").classList.add("hidden");
  });
  el("btnCloseRecovery").addEventListener("click", () => el("recoveryBanner").classList.add("hidden"));

  // drag & drop
  const zone = el("dropZone");
  let depth = 0;
  zone.addEventListener("dragenter", (e) => {
    e.preventDefault();
    depth++;
    el("dropOverlay").classList.remove("hidden");
  });
  zone.addEventListener("dragleave", (e) => {
    e.preventDefault();
    depth = Math.max(0, depth - 1);
    if (!depth) el("dropOverlay").classList.add("hidden");
  });
  zone.addEventListener("dragover", (e) => e.preventDefault());
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    depth = 0;
    el("dropOverlay").classList.add("hidden");
    const f = e.dataTransfer?.files?.[0];
    if (f) handleFileUpload(f);
  });

  document.addEventListener("keydown", (e) => {
    const k = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && k === "m") {
      e.preventDefault();
      starLatestSegment();
    } else if ((e.ctrlKey || e.metaKey) && k === "k") {
      e.preventDefault();
      openMarkerModal();
    } else if (e.key === "Escape") {
      el("settingsModal").classList.add("hidden");
      el("markerModal").classList.add("hidden");
    }
  });

  setInterval(updateTimer, 500);
}

/* ---------------------------------------------------------------- boot */

async function boot() {
  applyViewMode(state.viewMode);
  try {
    state.config = await api.getConfig();
  } catch (err) {
    setTimeout(boot, 1500);
    return;
  }
  state.settings = state.config.settings;
  state.recorder = state.config.recorder;
  state.recorderAt = Date.now();
  applyTheme(state.settings.theme || "light");
  await setLanguage(state.config.ui_lang);
  el("uiLangSelect").value = state.config.ui_lang;
  if (state.config.desktop) document.querySelectorAll(".desktop-only").forEach((n) => n.classList.remove("hidden"));
  fillSelectOptions();
  renderEngine(state.config.engine);
  renderRecorder();
  onLanguageChange((lng) => {
    el("uiLangSelect").value = lng;
    fillSelectOptions();
    renderEngine(state.engine);
    renderRecorder();
    renderSessionList();
    renderTranscript();
    renderDeviceSelects();
    if (state.recovered) el("recoveryText").textContent = t("recovery.text", { title: state.recovered.title, n: state.recovered.restored, time: formatTime(state.recovered.duration) });
  });

  await refreshSessions();
  const live = state.recorder.session_id && isActive() ? state.recorder.session_id : null;
  if (live) await selectSession(live);
  else if (state.sessions.length) await selectSession(state.sessions[0].id);
  else await createNewSession();

  connectEvents(handleEvent, (ok) => {
    document.body.classList.toggle("disconnected", !ok);
  });
  loadDevices();
}

bindEvents();
boot();
