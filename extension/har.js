// Builds a HAR 1.2 from Chrome DevTools Protocol events (Network domain).
//
// Why CDP and not chrome.webRequest: webRequest delivers neither response bodies nor
// WebSocket frames. CDP delivers both, plus the exact bytes of request bodies
// (postDataEntries), which Playwright's HAR mangles when they are binary (gRPC-web).
//
// HAR extensions (the same as Chrome DevTools' "Save all as HAR", which Endpoint Atlas reads):
//   _resourceType, _webSocketMessages [{type: send|receive, time, opcode, data}]
//   request.postData._encoding = "base64" when the body is not valid UTF-8.

const BODY_TYPES = new Set(["XHR", "Fetch", "Document", "EventSource", "Other", "Preflight", "Ping"]);
const BODY_MIME = /json|graphql|grpc|protobuf|x-www-form|text\/plain|xml/i;
const MAX_BODY = 10 * 1024 * 1024;
const MAX_FRAMES = 5000;

const utf8 = new TextDecoder("utf-8", { fatal: true });

function b64ToBytes(b64) {
  const s = atob(b64);
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

function bytesToB64(bytes) {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function headerList(obj) {
  // CDP joins repeated headers (Set-Cookie) with "\n"; HAR wants one line per value.
  const out = [];
  for (const [name, value] of Object.entries(obj || {})) {
    for (const v of String(value).split("\n")) out.push({ name, value: v });
  }
  return out;
}

function httpVersion(protocol) {
  if (!protocol) return "HTTP/1.1";
  if (protocol === "h2") return "HTTP/2";
  if (protocol === "h3" || protocol.startsWith("h3")) return "HTTP/3";
  return protocol.toUpperCase();
}

function postData(request) {
  if (!request.hasPostData && !request.postData) return undefined;
  const mimeType = Object.entries(request.headers || {})
    .find(([k]) => k.toLowerCase() === "content-type")?.[1] || "";
  const entries = request.postDataEntries || [];
  if (entries.length && entries.every((e) => e.bytes)) {
    const parts = entries.map((e) => b64ToBytes(e.bytes));
    const total = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let off = 0;
    for (const p of parts) { total.set(p, off); off += p.length; }
    try {
      const text = utf8.decode(total);
      return { mimeType, text, params: formParams(mimeType, text) };
    } catch {
      return { mimeType, text: bytesToB64(total), _encoding: "base64", params: [] };
    }
  }
  const text = request.postData || "";
  return { mimeType, text, params: formParams(mimeType, text) };
}

function formParams(mimeType, text) {
  // HAR `params` for urlencoded forms, so readers that trust `params` see the fields too
  // (Endpoint Atlas masks from both `params` and `text`).
  if (!/x-www-form-urlencoded/i.test(mimeType) || !text) return [];
  try {
    return [...new URLSearchParams(text)].map(([name, value]) => ({ name, value }));
  } catch {
    return [];
  }
}

export class HarBuilder {
  constructor() {
    this.recs = new Map();       // "tab:requestId" → request in progress
    this.extraReq = new Map();   // real headers sent (with Cookie), sometimes arrive first
    this.extraResp = new Map();  // real headers received (with Set-Cookie)
    this.entries = [];
    this.sockets = new Map();
    this.pending = new Set();
    this.stats = { requests: 0, api: 0, frames: 0, sockets: 0, hosts: new Set() };
    this.apiLog = [];            // API calls since the last read (for the explorer to measure novelty)
    this.respLog = [];           // JSON API responses since the last read (Endpoint Atlas serve finds account data in them)
    this.lastActivity = Date.now();
  }

  takeResponses() {
    const out = this.respLog;
    this.respLog = [];
    return out;
  }

  takeApi() {
    const out = this.apiLog;
    this.apiLog = [];
    return out;
  }

  handle(tabId, method, p, send) {
    const k = `${tabId}:${p.requestId}`;
    if (method === "Network.requestWillBeSent" || method === "Network.loadingFinished" ||
        method === "Network.loadingFailed") this.lastActivity = Date.now();
    switch (method) {
      case "Network.requestWillBeSent": {
        const prev = this.recs.get(k);
        if (prev && p.redirectResponse) {
          prev.response = p.redirectResponse;
          prev.redirectURL = p.request.url;
          prev.endTs = p.timestamp;
          this._finish(k, prev);
        }
        const rec = { request: p.request, type: p.type || "Other", wallTime: p.wallTime, ts: p.timestamp };
        if (p.type === "Document") this.sawDocument = true;
        const ctype = Object.entries(p.request.headers || {})
          .find(([h]) => h.toLowerCase() === "content-type")?.[1] || "";
        if (["XHR", "Fetch", "EventSource"].includes(p.type) || /grpc/i.test(ctype)) {
          this.apiLog.push({ method: p.request.method, url: p.request.url, type: (p.type || "").toLowerCase(),
                             postData: (p.request.postData || "").slice(0, 4000), contentType: ctype });
        }
        if (this.extraReq.has(k)) { rec.extraReq = this.extraReq.get(k); this.extraReq.delete(k); }
        this.recs.set(k, rec);
        break;
      }
      case "Network.requestWillBeSentExtraInfo": {
        const rec = this.recs.get(k);
        if (rec && !rec.extraReq) rec.extraReq = p.headers; else this.extraReq.set(k, p.headers);
        break;
      }
      case "Network.responseReceivedExtraInfo": {
        const rec = this.recs.get(k);
        if (rec) rec.extraResp = p.headers; else this.extraResp.set(k, p.headers);
        break;
      }
      case "Network.responseReceived": {
        const rec = this.recs.get(k);
        if (!rec) break;
        rec.response = p.response;
        rec.type = p.type || rec.type;
        if (!rec.extraResp && this.extraResp.has(k)) { rec.extraResp = this.extraResp.get(k); this.extraResp.delete(k); }
        break;
      }
      case "Network.loadingFinished": {
        const rec = this.recs.get(k);
        if (!rec) break;
        rec.endTs = p.timestamp;
        rec.encoded = p.encodedDataLength;
        if (this._wantsBody(rec) && p.encodedDataLength <= MAX_BODY) {
          const job = send("Network.getResponseBody", { requestId: p.requestId })
            .then((b) => {
              rec.body = b;
              if (["XHR", "Fetch"].includes(rec.type) && !b.base64Encoded && /json/i.test(rec.response?.mimeType || "")) {
                if (this.respLog.length >= 150) this.respLog.shift();   // keep the latest ones
                this.respLog.push({ url: rec.request.url, text: b.body.slice(0, 100000) });
              }
            })
            .catch(() => {})
            .finally(() => { this.pending.delete(job); this._finish(k, rec); });
          this.pending.add(job);
        } else {
          this._finish(k, rec);
        }
        break;
      }
      case "Network.loadingFailed": {
        const rec = this.recs.get(k);
        if (!rec) break;
        rec.endTs = p.timestamp;
        rec.failed = p.errorText;
        this._finish(k, rec);
        break;
      }
      case "Network.webSocketCreated":
        this.sockets.set(k, { url: p.url, frames: [], wallTime: Date.now() / 1000, status: 101 });
        this.apiLog.push({ method: "GET", url: p.url, type: "websocket", postData: "", contentType: "" });
        this.stats.sockets++;
        break;
      case "Network.webSocketWillSendHandshakeRequest": {
        const ws = this.sockets.get(k);
        if (ws) { ws.wallTime = p.wallTime; ws.reqHeaders = p.request.headers; }
        break;
      }
      case "Network.webSocketHandshakeResponseReceived": {
        const ws = this.sockets.get(k);
        if (ws) { ws.status = p.response.status; ws.respHeaders = p.response.headers; }
        break;
      }
      case "Network.webSocketFrameSent":
      case "Network.webSocketFrameReceived": {
        const ws = this.sockets.get(k);
        if (!ws || ws.frames.length >= MAX_FRAMES) break;
        ws.frames.push({
          type: method.endsWith("Sent") ? "send" : "receive",
          time: ws.wallTime + (p.timestamp - (ws.ts0 ??= p.timestamp)),
          opcode: p.response.opcode,
          data: p.response.payloadData,
        });
        this.stats.frames++;
        break;
      }
    }
  }

  _wantsBody(rec) {
    const mime = rec.response?.mimeType || "";
    return BODY_TYPES.has(rec.type) || BODY_MIME.test(mime);
  }

  _finish(k, rec) {
    if (rec.done) return;
    rec.done = true;
    this.recs.delete(k);
    if (rec.request.url.startsWith("data:") || rec.request.url.startsWith("blob:")) return;
    const entry = this._entry(rec);
    this.entries.push(entry);
    this.stats.requests++;
    if (rec.type === "XHR" || rec.type === "Fetch") this.stats.api++;
    try { this.stats.hosts.add(new URL(rec.request.url).hostname); } catch {}
  }

  _entry(rec) {
    const req = rec.request;
    const res = rec.response || { status: 0, statusText: rec.failed || "", headers: {}, mimeType: "" };
    const url = new URL(req.url);
    const content = { size: rec.encoded || 0, mimeType: res.mimeType || "" };
    if (rec.body) {
      content.text = rec.body.body;
      if (rec.body.base64Encoded) content.encoding = "base64";
    }
    const time = rec.endTs && rec.ts ? Math.max(0, (rec.endTs - rec.ts) * 1000) : 0;
    const pd = postData(req);
    return {
      startedDateTime: new Date((rec.wallTime || Date.now() / 1000) * 1000).toISOString(),
      time,
      request: {
        method: req.method,
        url: req.url,
        httpVersion: httpVersion(res.protocol),
        headers: headerList(rec.extraReq || req.headers),
        queryString: [...url.searchParams].map(([name, value]) => ({ name, value })),
        cookies: [],
        headersSize: -1,
        bodySize: pd ? pd.text.length : 0,
        ...(pd ? { postData: pd } : {}),
      },
      response: {
        status: res.status,
        statusText: res.statusText || "",
        httpVersion: httpVersion(res.protocol),
        headers: headerList(rec.extraResp || res.headers),
        cookies: [],
        content,
        redirectURL: rec.redirectURL || "",
        headersSize: -1,
        bodySize: rec.encoded || -1,
        ...(rec.failed ? { _error: rec.failed } : {}),
      },
      cache: {},
      timings: { blocked: -1, dns: -1, connect: -1, ssl: -1, send: 0, wait: time, receive: 0 },
      _resourceType: rec.type.toLowerCase(),
    };
  }

  async settle(timeoutMs = 4000) {
    // Wait for bodies requested from the browser (getResponseBody) before detaching the debugger.
    const all = Promise.allSettled([...this.pending]);
    await Promise.race([all, new Promise((r) => setTimeout(r, timeoutMs))]);
  }

  toHar(version) {
    const entries = [...this.entries];
    // Requests still open (streaming, long-poll): included with what is known so far.
    for (const rec of this.recs.values()) if (rec.response) entries.push(this._entry(rec));
    for (const ws of this.sockets.values()) {
      entries.push({
        startedDateTime: new Date(ws.wallTime * 1000).toISOString(),
        time: 0,
        request: { method: "GET", url: ws.url, httpVersion: "HTTP/1.1", headers: headerList(ws.reqHeaders),
                   queryString: [], cookies: [], headersSize: -1, bodySize: 0 },
        response: { status: ws.status, statusText: "Switching Protocols", httpVersion: "HTTP/1.1",
                    headers: headerList(ws.respHeaders), cookies: [], content: { size: 0, mimeType: "" },
                    redirectURL: "", headersSize: -1, bodySize: 0 },
        cache: {}, timings: { send: 0, wait: 0, receive: 0 },
        _resourceType: "websocket",
        _webSocketMessages: ws.frames,
      });
    }
    entries.sort((a, b) => a.startedDateTime.localeCompare(b.startedDateTime));
    return { log: { version: "1.2", creator: { name: "Endpoint Atlas recorder", version }, pages: [], entries } };
  }

  summary() {
    return { requests: this.stats.requests, api: this.stats.api, frames: this.stats.frames,
             sockets: this.stats.sockets, hosts: this.stats.hosts.size, pending: this.pending.size };
  }
}
