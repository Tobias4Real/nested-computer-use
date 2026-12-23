"use strict";

const byId = id => document.getElementById(id);
const canvas = document.querySelector("canvas");
const context = canvas.getContext("2d", { alpha: false });
const list = byId("sessions");
const token = location.hash.slice(1) || sessionStorage.getItem("token");
window.addEventListener("hashchange", () => location.reload());
if (location.hash) {
  history.replaceState(null, "", "/");
  sessionStorage.setItem("token", token);
}

async function get(path, signal, headers = {}) {
  const response = await fetch(path, { signal, headers: { ...headers, Authorization: "Bearer " + token } });
  if (!response.ok) throw new Error(await response.text());
  return response;
}

let selected = null;
let active = null;
let sessions = [];
let paused = false;

const narrow = matchMedia("(max-width: 700px)");
const dialog = document.querySelector("dialog");

function showSidebar(show) {
  byId("sidebar").hidden = !show;
  byId("toggle").setAttribute("aria-expanded", String(show));
  if (!show) byId("toggle").focus();
  else if (narrow.matches) byId("dismiss").focus();
}

byId("toggle").onclick = () => showSidebar(byId("sidebar").hidden);
byId("dismiss").onclick = () => showSidebar(false);
narrow.onchange = () => showSidebar(!narrow.matches || !selected);
byId("info").onclick = () => dialog.showModal();

function stop(state, message, retry = false) {
  active?.abort();
  active = null;
  canvas.hidden = true;
  canvas.width = 0;
  byId("heading").textContent = selected ? state : "No Session Selected";
  byId("state").textContent = state;
  byId("format").textContent = state;
  updateTitle();
  byId("fullscreen").disabled = true;
  byId("placeholder").hidden = false;
  byId("message").textContent = message;
  byId("retry").hidden = !retry;
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
}

function updateTitle() {
  const session = sessions.find(s => s.id === selected);
  const size = canvas.hidden ? "" : ` (${canvas.width}×${canvas.height})`;
  const title = session ? `NCU Manager – ${session.name}${size}` : "NCU Manager";
  byId("name").textContent = title;
  byId("name").title = title;
  byId("session-name").textContent = session?.name || "";
  byId("owner").textContent = session?.owner || "—";
  byId("task").textContent = session?.task || "—";
  byId("info").disabled = !session;
  if (!session) dialog.close();
  byId("close").hidden = !selected;
  for (const button of list.children) {
    button.setAttribute("aria-pressed", String(button.dataset.id === selected));
  }
}

function select(id) {
  paused = false;
  selected = id;
  if (!id) {
    stop("Disconnected", "Select a session to view its desktop.");
    return;
  }
  stop("Connecting", "Connecting to the desktop…");
  active = new AbortController();
  const { signal } = active;
  watch(id, signal).catch(error => {
    if (!signal.aborted) stop("Unavailable", error.message, true);
  });
}

// HTTP chunks can split a record at any byte, or contain several records.
function packetReader(reader) {
  let remaining = new Uint8Array();
  return async length => {
    const bytes = new Uint8Array(length);
    let offset = 0;
    while (offset < length) {
      if (!remaining.length) {
        const { value, done } = await reader.read();
        if (done) throw new Error("The desktop stream ended.");
        remaining = value;
      }
      const size = Math.min(remaining.length, length - offset);
      bytes.set(remaining.subarray(0, size), offset);
      remaining = remaining.subarray(size);
      offset += size;
    }
    return bytes;
  };
}

// Match the Vulkan sequence headers on every decoder reset, including
// resizes. H.264 level 5.1 permits 983040 macroblocks per second.
function vulkanCodec(name, width, height, fps) {
  const hd = width <= 1920 && height <= 1088;
  if (name === "av1") {
    const level = hd ? (fps > 30 ? "09" : "08") : "13";
    return `av01.0.${level}M.08`;
  }
  const blocks = Math.ceil(width / 16) * Math.ceil(height / 16);
  const rate = blocks * fps;
  const level = hd ? (fps > 30 ? 42 : 40) : rate > 2073600 ? 60 : rate > 983040 ? 52 : 51;
  return "avc1.42E0" + level.toString(16);
}

async function watch(id, signal) {
  const codecs = {
    av1: { label: "AV1", codec: "av01.0.08M.08" },
    h264: { label: "H.264", codec: "avc1.42E028" }
  };
  const supported = [];
  if (window.VideoDecoder) {
    for (const [name, { codec }] of Object.entries(codecs)) {
      const result = await VideoDecoder.isConfigSupported({ codec, optimizeForLatency: true }).catch(() => null);
      if (result?.supported) supported.push(name);
    }
  }
  if (!supported.length) {
    throw new Error("This browser needs WebCodecs with AV1 or H.264 decoding.");
  }
  const response = await get("/stream/" + id, signal, { "X-NCU-Codecs": supported.join(",") });
  const selectedCodec = response.headers.get("X-NCU-Codec");
  if (!supported.includes(selectedCodec)) throw new Error("Unsupported stream codec.");
  const { label, codec } = codecs[selectedCodec];
  const path = response.headers.get("X-NCU-Backend");
  const backend = { vulkan: "Vulkan Video", vaapi: "VA-API", software: "CPU" }[path];
  const fps = Number(response.headers.get("X-NCU-FPS") || 30);
  const read = packetReader(response.body.getReader());
  let decoder;
  signal.addEventListener("abort", () => {
    if (decoder?.state === "configured") decoder.close();
  }, { once: true });
  while (!signal.aborted) {
    const header = new DataView((await read(9)).buffer);
    const length = header.getUint32(0, true);
    const width = header.getUint16(4, true);
    const height = header.getUint16(6, true);
    const reset = header.getUint8(8);
    if (!length || length > 32 * 1024 * 1024) throw new Error("Invalid video packet.");
    const data = await read(length);
    if (signal.aborted) return;
    if (reset) {
      decoder?.close();
      decoder = new VideoDecoder({
        error() {
          if (!signal.aborted) stop("Unavailable", "The browser could not decode this " + label + " stream.", true);
        },
        output(frame) {
          try {
            if (signal.aborted) return;
            if (canvas.width !== width || canvas.height !== height) {
              canvas.width = width;
              canvas.height = height;
              byId("format").textContent = width + " × " + height + "  ·  " + label + "  ·  " + backend + "  ·  " + fps + " FPS target";
              byId("state").textContent = "Live";
              byId("placeholder").hidden = true;
              canvas.hidden = false;
              updateTitle();
              byId("fullscreen").disabled = !document.fullscreenEnabled;
            }
            context.drawImage(frame, 0, 0);
          } finally {
            frame.close();
          }
        }
      });
      decoder.configure({
        codec: path === "vulkan" ? vulkanCodec(selectedCodec, width, height, fps) : codec,
        optimizeForLatency: true
      });
    }
    // Flushing would require a fresh keyframe. Let fetch apply backpressure
    // while the decoder catches up, preserving all frame references.
    while (!signal.aborted && decoder.decodeQueueSize > 8) {
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    if (signal.aborted) return;
    decoder.decode(new EncodedVideoChunk({
      type: reset ? "key" : "delta", timestamp: Math.round(performance.now() * 1000), data
    }));
  }
}

async function refresh() {
  try {
    const rows = await (await get("/sessions", AbortSignal.timeout(12000))).json();
    byId("broker").textContent = rows.length ? "" : "No active sessions";
    byId("broker").classList.remove("error");
    if (JSON.stringify(sessions) === JSON.stringify(rows)) return;
    sessions = rows;
    list.replaceChildren(...rows.map(s => {
      const row = document.createElement("button");
      const status = document.createElement("small");
      row.textContent = s.name;
      row.dataset.id = s.id;
      row.disabled = !s.viewable;
      row.classList.toggle("attention", !!s.attention);
      row.classList.toggle("failed", s.status === "Failed");
      row.title = s.attention || s.task || s.name;
      status.textContent = s.status;
      row.append(status);
      row.onclick = () => {
        if (selected !== s.id || !active) select(s.id);
        if (narrow.matches) showSidebar(false);
      };
      return row;
    }));
    if (selected && !sessions.some(s => s.id === selected && s.viewable)) select(null);
    updateTitle();
  } catch (error) {
    byId("broker").classList.add("error");
    byId("broker").textContent = error.message;
  } finally {
    setTimeout(refresh, 2000);
  }
}

byId("retry").onclick = () => select(selected);
byId("close").onclick = () => {
  select(null);
  showSidebar(true);
};
byId("fullscreen").onclick = () => byId("stage").requestFullscreen();
window.addEventListener("pagehide", () => select(null));
document.addEventListener("visibilitychange", () => {
  if (document.hidden && active) {
    paused = true;
    stop("Paused", "Preview paused while the tab was hidden.", true);
  } else if (!document.hidden && paused) {
    select(selected);
  }
});
if (token) refresh();
else byId("broker").textContent = "Open the private URL printed by ncu web.";
