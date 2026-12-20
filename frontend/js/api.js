/** REST client + auto-reconnecting event socket. */

async function request(url, options = {}) {
  const res = await fetch(url, {
    headers: options.body instanceof FormData ? {} : { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const err = new Error(`HTTP ${res.status}`);
    try {
      const data = await res.json();
      if (data.detail && typeof data.detail === "object") {
        err.key = data.detail.key;
        err.params = data.detail.params || {};
        err.message = data.detail.message || err.message;
      } else if (data.detail) {
        err.message = String(data.detail);
      }
    } catch {}
    throw err;
  }
  return res.json();
}

const json = (method, body) => ({ method, body: JSON.stringify(body ?? {}) });

export const api = {
  getConfig: () => request("/api/config"),
  getHealth: () => request("/api/health"),
  getHardware: (refresh = false) => request(`/api/hardware?refresh=${refresh}`),
  patchSettings: (patch) => request("/api/settings", json("PATCH", patch)),
  reloadEngine: (body = {}) => request("/api/engine/reload", json("POST", body)),

  listDevices: () => request("/api/audio/devices"),
  recorderStart: (sessionId, source, deviceId) =>
    request("/api/recorder/start", json("POST", { session_id: sessionId, source, device_id: deviceId })),
  recorderPause: () => request("/api/recorder/pause", { method: "POST" }),
  recorderResume: () => request("/api/recorder/resume", { method: "POST" }),
  recorderStop: () => request("/api/recorder/stop", { method: "POST" }),
  recorderFlush: () => request("/api/recorder/flush", { method: "POST" }),
  recorderSource: (source, deviceId) => request("/api/recorder/source", json("POST", { source, device_id: deviceId })),
  showOverlay: (show = true) => request(`/api/app/overlay?show=${show}`, { method: "POST" }),

  getGlossary: () => request("/api/glossary"),
  saveGlossary: (text) => request("/api/glossary/custom", json("PUT", { text })),
  importGlossary: (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return request("/api/glossary/import", { method: "POST", body: fd });
  },

  listSessions: () => request("/api/sessions"),
  createSession: (payload = {}) => request("/api/sessions", json("POST", payload)),
  getSession: (id) => request(`/api/sessions/${id}`),
  updateSession: (id, payload) => request(`/api/sessions/${id}`, json("PATCH", payload)),
  deleteSession: (id) => request(`/api/sessions/${id}`, { method: "DELETE" }),

  addSegment: (sessionId, payload) => request(`/api/sessions/${sessionId}/segments`, json("POST", payload)),
  updateSegment: (segmentId, payload) => request(`/api/segments/${segmentId}`, json("PATCH", payload)),
  deleteSegment: (segmentId) => request(`/api/segments/${segmentId}`, { method: "DELETE" }),

  uploadFile: (file, languageMode) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("language_mode", languageMode);
    return request("/api/transcribe/file", { method: "POST", body: fd });
  },

  search: (q) => request(`/api/search?q=${encodeURIComponent(q)}`),
  audioStorage: () => request("/api/audio/storage"),
  compressAllAudio: () => request("/api/audio/compress_all", { method: "POST" }),

  audioUrl: (file) => `/api/audio/file/${encodeURIComponent(file)}`,
  exportUrl: (sessionId, fmt, { starredOnly = false, style = "document", groupSec = 30, timestamps = true, lang = "" } = {}) =>
    `/api/sessions/${sessionId}/export?fmt=${fmt}&starred_only=${starredOnly}&style=${style}&group_sec=${groupSec}&timestamps=${timestamps}&lang=${encodeURIComponent(lang)}`,
};

/** Event stream with reconnect + heartbeat. onEvent(evt), onStatus(connected:boolean) */
export function connectEvents(onEvent, onStatus) {
  let ws = null;
  let pingTimer = null;
  let retry = 500;
  const open = () => {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/events?role=ui`);
    ws.onopen = () => {
      retry = 500;
      onStatus && onStatus(true);
      pingTimer = setInterval(() => ws.readyState === 1 && ws.send("ping"), 5000);
    };
    ws.onmessage = (e) => {
      try {
        onEvent(JSON.parse(e.data));
      } catch (err) {
        console.error(err);
      }
    };
    ws.onclose = () => {
      clearInterval(pingTimer);
      onStatus && onStatus(false);
      setTimeout(open, retry);
      retry = Math.min(5000, retry * 1.6);
    };
  };
  open();
}
