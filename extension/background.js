// Service worker: liga o depurador do Chrome na aba, junta os eventos de rede num HAR e
// entrega para o popup (baixar) ou para o `apirev serve` local (analisar).
//
// Com o depurador ligado o Chrome mostra a barra "apirev recorder começou a depurar este navegador".
// Isso é esperado; fechar a barra encerra a gravação (onDetach). O depurador ligado também mantém
// o service worker vivo (Chrome 118+), então a gravação em memória não se perde.

import { HarBuilder } from "./har.js";

export const SERVER = "http://127.0.0.1:8765";
const VERSION = chrome.runtime.getManifest().version;

let rec = null; // {site, startedAt, tabs:Set, builder, state: "recording"|"stopped", follow}

function siteOf(url) {
  try { return new URL(url).hostname; } catch { return "captura"; }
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

async function attach(tabId) {
  const target = { tabId };
  await chrome.debugger.attach(target, "1.3");
  // Só o domínio Network: sem Runtime/Page, a página não tem como perceber a gravação pelo JS.
  await chrome.debugger.sendCommand(target, "Network.enable", {
    maxPostDataSize: 1024 * 1024,
    maxResourceBufferSize: 20 * 1024 * 1024,
    maxTotalBufferSize: 200 * 1024 * 1024,
  });
  rec.tabs.add(tabId);
}

export async function start(tabId, { follow = true, reload = false } = {}) {
  if (rec?.state === "recording") return status();
  const tab = await chrome.tabs.get(tabId);
  if (!/^https?:/.test(tab.url || "")) throw new Error("Abra um site (http/https) nesta aba antes de gravar.");
  rec = { site: siteOf(tab.url), startUrl: tab.url, startedAt: Date.now(), tabs: new Set(),
          builder: new HarBuilder(), state: "recording", follow };
  await attach(tabId);
  if (reload) await chrome.tabs.reload(tabId); // pega também as chamadas do carregamento inicial
  await badge();
  return status();
}

export async function stop() {
  if (!rec || rec.state !== "recording") return status();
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

export async function discard() {
  if (rec?.state === "recording") await stop();
  rec = null;
  await badge();
  return status();
}

export function harText() {
  if (!rec) throw new Error("Nada gravado.");
  return JSON.stringify(rec.builder.toHar(VERSION));
}

export function status() {
  if (!rec) return { state: "idle" };
  return { state: rec.state, site: rec.site, startUrl: rec.startUrl, startedAt: rec.startedAt,
           stoppedAt: rec.stoppedAt || null, tabs: rec.tabs.size, ...rec.builder.summary() };
}

export async function sendToApirev({ llm = false } = {}) {
  if (rec?.state === "recording") await stop();
  const body = harText();
  const q = new URLSearchParams({ site: rec.startUrl, llm: llm ? "1" : "0" });
  const r = await fetch(`${SERVER}/analyze?${q}`, { method: "POST", body,
                                                     headers: { "content-type": "application/json" } });
  if (!r.ok) throw new Error(`apirev serve respondeu ${r.status}: ${await r.text()}`);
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
  // Usuário fechou a barra amarela do depurador, ou a aba: com nenhuma aba sobrando, para.
  if (rec.state === "recording" && rec.tabs.size === 0) {
    rec.state = "stopped";
    rec.stoppedAt = Date.now();
    rec.stopReason = reason;
    await badge();
  }
});

chrome.tabs.onCreated.addListener(async (tab) => {
  // Links abertos em aba nova a partir de uma aba gravada também entram na gravação.
  if (rec?.state === "recording" && rec.follow && tab.openerTabId && rec.tabs.has(tab.openerTabId)) {
    try { await attach(tab.id); } catch {}
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  const run = {
    status: async () => ({ ...status(), server: await serverUp() }),
    start: () => start(msg.tabId, msg.options || {}),
    stop,
    discard,
    har: async () => ({ har: harText(), name: `${rec.site}-${new Date(rec.startedAt).toISOString().slice(0, 19).replace(/[:T]/g, "-")}.har` }),
    send: () => sendToApirev(msg.options || {}),
  }[msg.cmd];
  if (!run) return false;
  Promise.resolve().then(run).then((r) => reply({ ok: true, ...r }), (e) => reply({ ok: false, error: String(e.message || e) }));
  return true; // resposta assíncrona
});

// Ganchos para o teste automático (tests/test_extension.py chama pelo service worker).
globalThis.apirev = { start, stop, discard, harText, status, sendToApirev, serverUp };
