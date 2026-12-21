// Service worker: attaches Chrome's debugger to the tab, assembles the network events into a HAR and
// hands it to the popup (download) or to the local `endpoint-atlas serve` (analyze).
//
// With the debugger attached Chrome shows the bar "Endpoint Atlas recorder started debugging this browser".
// That is expected; closing the bar ends the recording (onDetach). The attached debugger also keeps
// the service worker alive (Chrome 118+), so the in-memory recording is not lost.

import { HarBuilder } from "./har.js";
import { explore } from "./explore.js";

export const SERVER = "http://127.0.0.1:8765";
const VERSION = chrome.runtime.getManifest().version;

let rec = null; // {site, startedAt, tabs:Set, builder, state: "starting"|"recording"|"stopped", follow}
let lastError = null; // why the last start failed (reported by status() while idle)

// start/stop/discard run one at a time: a stop issued during a start waits for it, and vice versa.
let queue = Promise.resolve();
function serial(fn) {
  return (...args) => {
    const p = queue.then(() => fn(...args));
    queue = p.catch(() => {});
    return p;
  };
}

function siteOf(url) {
  try { return new URL(url).hostname; } catch { return "capture"; }
}

async function badge() {
  if (rec?.state === "recording") {
    await chrome.action.setBadgeBackgroundColor({ color: "#dc2626" });
    await chrome.action.setBadgeText({ text: "REC" });
  } else if (rec?.state === "stopped") {
    await chrome.action.setBadgeBackgroundColor({ color: "#2563eb" });
    await chrome.action.setBadgeText({ text: String(rec.builder.stats.api || rec.builder.stats.requests) });
  } else {
    await chrome.action.setBadgeText({ text: "" });
  }
}

// Attaches and enables Network; the tab joins `r.tabs` only when both succeed. If enabling fails,
// the half-attached debugger is detached again.
async function attach(r, tabId) {
  const target = { tabId };
  await chrome.debugger.attach(target, "1.3");
  try {
    // Network domain only: without Runtime/Page, the page has no way to detect the recording from JS.
    await chrome.debugger.sendCommand(target, "Network.enable", {
      maxPostDataSize: 1024 * 1024,
      maxResourceBufferSize: 20 * 1024 * 1024,
      maxTotalBufferSize: 200 * 1024 * 1024,
    });
  } catch (e) {
    try { await chrome.debugger.detach(target); } catch {}
    throw e;
  }
  r.tabs.add(tabId);
}

async function _start(tabId, { follow = true, reload = false } = {}) {
  if (rec?.state === "recording") return status();
  const tab = await chrome.tabs.get(tabId);
  if (!/^https?:/.test(tab.url || "")) throw new Error("Open a website (http/https) in this tab before recording.");
  const r = { site: siteOf(tab.url), startUrl: tab.url, startedAt: Date.now(), tabs: new Set(),
              builder: new HarBuilder(), state: "starting", follow, mainTab: tabId,
              explore: null, stopExplore: false };
  rec = r;
  try {
    await attach(r, tabId);
    r.state = "recording"; // only once the debugger is attached and Network is enabled
    lastError = null;
    if (reload) await chrome.tabs.reload(tabId); // also captures the calls from the initial load
    await badge();
  } catch (e) {
    // Roll back to idle: nothing attached, no badge, and a retry starts from scratch.
    for (const t of r.tabs) {
      try { await chrome.debugger.detach({ tabId: t }); } catch {}
    }
    r.tabs.clear();
    if (rec === r) rec = null;
    lastError = String(e?.message || e);
    try { await badge(); } catch {}
    throw e;
  }
  return status();
}
export const start = serial(_start);

export async function startExplore({ steps = 15, goal = "" } = {}) {
  if (!rec || rec.state !== "recording") throw new Error("Start recording before exploring.");
  if (rec.explore?.running) return status();
  if (!rec.tabs.has(rec.mainTab)) throw new Error("The recorded tab was closed.");
  rec.stopExplore = false;
  rec.explore = { running: true, step: 0, steps, endpoints: 0, desc: "starting…", reason: "", error: null };
  const st = rec.explore;
  explore({ server: SERVER, tabId: rec.mainTab, builder: rec.builder, steps, goal, status: st,
            shouldStop: () => !rec || rec.stopExplore || rec.state !== "recording" })
    .catch((e) => {
      st.running = false;
      st.thinking = false;
      // Stopping the recording mid-action detaches the debugger and the action fails: not an error.
      if (rec && !rec.stopExplore && rec.state === "recording") st.error = String(e.message || e);
      else st.finished = st.finished || "stopped by user";
    });
  return status();
}

export function stopExplore() {
  if (rec) rec.stopExplore = true;
  return status();
}

async function _stop() {
  if (!rec || rec.state !== "recording") return status();
  rec.stopExplore = true;
  rec.state = "stopped";
  rec.stoppedAt = Date.now();
  await rec.builder.settle();
  for (const tabId of rec.tabs) {
    try { await chrome.debugger.detach({ tabId }); } catch {}
  }
  rec.tabs.clear();
  await badge();
  return status();
}

export const stop = serial(_stop);

export const discard = serial(async () => {
  if (rec?.state === "recording") await _stop();
  rec = null;
  lastError = null;
  await badge();
  return status();
});

export function harText() {
  if (!rec) throw new Error("Nothing recorded.");
  return JSON.stringify(rec.builder.toHar(VERSION));
}

export function status() {
  if (!rec) return lastError ? { state: "idle", error: lastError } : { state: "idle" };
  return { state: rec.state, site: rec.site, startUrl: rec.startUrl, startedAt: rec.startedAt,
           stoppedAt: rec.stoppedAt || null, tabs: rec.tabs.size, ...rec.builder.summary(),
           explore: rec.explore ? { ...rec.explore } : null };
}

export async function sendToEndpointAtlas({ llm = false } = {}) {
  if (rec?.state === "recording") await stop();
  const body = harText();
  const q = new URLSearchParams({ site: rec.startUrl, llm: llm ? "1" : "0" });
  const r = await fetch(`${SERVER}/analyze?${q}`, { method: "POST", body,
                                                     headers: { "content-type": "application/json" } });
  if (!r.ok) throw new Error(`endpoint-atlas serve responded ${r.status}: ${await r.text()}`);
  const { job } = await r.json();
  await chrome.tabs.create({ url: `${SERVER}/jobs/${job}` });
  return { job };
}

export async function serverUp() {
  try {
    const r = await fetch(`${SERVER}/status`, { signal: AbortSignal.timeout(1500) });
    return r.ok;
  } catch {
    return false;
  }
}

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (!rec || rec.state !== "recording" || !rec.tabs.has(source.tabId)) return;
  rec.builder.handle(source.tabId, method, params,
                     (cmd, p) => chrome.debugger.sendCommand({ tabId: source.tabId }, cmd, p));
});

chrome.debugger.onDetach.addListener(async (source, reason) => {
  if (!rec || !rec.tabs.has(source.tabId)) return;
  rec.tabs.delete(source.tabId);
  // User closed the yellow debugger bar, or the tab: with no tabs left, stop.
  if (rec.state === "recording" && rec.tabs.size === 0) {
    rec.state = "stopped";
    rec.stoppedAt = Date.now();
    rec.stopReason = reason;
    await badge();
  }
});

chrome.tabs.onCreated.addListener(async (tab) => {
  // Tab opened by the explorer's own click (link with target=_blank): close it, Claude stays on the
  // main tab. Only during its action — tabs the user opens are left alone.
  if (rec?.explore?.acting && tab.openerTabId && rec.tabs.has(tab.openerTabId)) {
    try { await chrome.tabs.remove(tab.id); } catch {}
    return;
  }
  // Links opened in a new tab from a recorded tab are also recorded.
  if (rec?.state === "recording" && rec.follow && tab.openerTabId && rec.tabs.has(tab.openerTabId)) {
    const r = rec;
    try { await attach(r, tab.id); } catch { return; }
    // Recording stopped while attaching: do not leave this tab under the debugger.
    if (rec !== r || r.state !== "recording") {
      r.tabs.delete(tab.id);
      try { await chrome.debugger.detach({ tabId: tab.id }); } catch {}
    }
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  const run = {
    status: async () => ({ ...status(), server: await serverUp() }),
    start: () => start(msg.tabId, msg.options || {}),
    stop,
    discard,
    har: async () => ({ har: harText(), name: `${rec.site}-${new Date(rec.startedAt).toISOString().slice(0, 19).replace(/[:T]/g, "-")}.har` }),
    send: () => sendToEndpointAtlas(msg.options || {}),
    explore: () => startExplore(msg.options || {}),
    stopExplore: async () => stopExplore(),
  }[msg.cmd];
  if (!run) return false;
  Promise.resolve().then(run).then((r) => reply({ ok: true, ...r }), (e) => reply({ ok: false, error: String(e.message || e) }));
  return true; // async response
});

// Hooks for the automated test (tests/test_extension.py calls them through the service worker).
globalThis.endpointAtlas = { start, stop, discard, harText, status, sendToEndpointAtlas, serverUp, startExplore, stopExplore };
