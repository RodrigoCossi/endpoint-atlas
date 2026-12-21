// "Explore with Claude": the extension observes and acts on the user's tab; Claude decides, through
// `endpoint-atlas serve` (POST /explore/step), which applies Endpoint Atlas's safety rules
// (capture/llm_explorer.ExploreState) before returning the action. Here we only execute what came back validated.
//
// Observation: the snapshot script comes from the server (single source, the same as --explore) and runs in an
// "isolated world" (Page.createIsolatedWorld): the page's JavaScript can neither see nor alter that code.
// Action: real mouse and keyboard events (Input.dispatch*), like a person.

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const jitter = (a, b) => sleep(a + Math.random() * (b - a));

function cdp(tabId, method, params = {}) {
  return chrome.debugger.sendCommand({ tabId }, method, params);
}

async function evalIsolated(tabId, expression) {
  const { frameTree } = await cdp(tabId, "Page.getFrameTree");
  const { executionContextId } = await cdp(tabId, "Page.createIsolatedWorld",
                                           { frameId: frameTree.frame.id, worldName: "endpoint-atlas" });
  const r = await cdp(tabId, "Runtime.evaluate", { expression, contextId: executionContextId,
                                                   returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) {
    throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text || "script error");
  }
  return r.result.value;
}

// Element center, after scrolling to it, re-verified right before acting: the element must still have the
// tag, text, link, effective type and form it had in the snapshot Claude chose from; otherwise the action is
// aborted ({changed: [...]}). If the page recreated the element, find it again by that same identity
// (Wikipedia swaps the search field on click, for example). `info` is a copy of _ELEMENT_INFO_JS in
// capture/llm_explorer.py; keep them identical (tests/test_review_explorer.py checks the round trip).
const LOCATE_JS = `async (target) => {
  const SEARCHY = /search|busca|pesquis|query|procur/i;
  const attr = (e, k) => e.getAttribute(k) || '';
  const isField = e => { const t = e.tagName.toLowerCase();
    return (t === 'input' && !/^(submit|button|reset|image)$/i.test(e.type)) || t === 'textarea' ||
           t === 'select' || e.isContentEditable; };
  const label = e => {
    let s;
    if (isField(e)) {
      const lab = e.labels && e.labels[0] ? e.labels[0].innerText : '';
      s = attr(e, 'aria-label') || attr(e, 'placeholder') || lab || e.title || attr(e, 'name');
    } else {
      s = attr(e, 'aria-label') || e.innerText || (e.tagName === 'INPUT' ? e.value : '') || e.title ||
          attr(e, 'placeholder') || attr(e, 'alt');
    }
    return (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  };
  // getAttribute, not form.action/form.id: an <input name="action"> shadows those properties.
  const isSearchForm = (f, e) => {
    if (attr(f, 'role') === 'search' || f.closest('[role=search]') || e.closest('[role=search]')) return true;
    if (attr(f, 'method').toLowerCase() === 'post') return false;
    const sig = attr(f, 'action') + ' ' + attr(f, 'id') + ' ' + attr(f, 'name') + ' ' + attr(f, 'class');
    if (/search|busca|pesquis|procur/i.test(sig)) return true;
    const fields = [...f.elements].filter(c => /^(INPUT|TEXTAREA|SELECT)$/.test(c.tagName) &&
                                               !/^(hidden|submit|button|reset|image)$/i.test(c.type));
    if (fields.some(c => c.tagName === 'TEXTAREA' || /^(password|email|tel|file)$/i.test(c.type))) return false;
    const text = fields.filter(c => c.tagName === 'INPUT' && !/^(checkbox|radio)$/i.test(c.type));
    return text.length === 1 && (text[0].type === 'search' || attr(text[0], 'role') === 'searchbox' ||
           SEARCHY.test(attr(text[0], 'name') + ' ' + attr(text[0], 'placeholder') + ' ' + attr(text[0], 'aria-label')));
  };
  const info = e => {
    const tag = e.tagName.toLowerCase();
    const f = e.form || e.closest('form');
    return { tag, text: label(e), href: tag === 'a' ? e.href : '',
             type: (tag === 'button' || tag === 'input') ? String(e.type || '').toLowerCase() : attr(e, 'type'),
             inForm: !!f, formSearch: f ? isSearchForm(f, e) : null };
  };
  const KEYS = ['tag', 'text', 'href', 'type', 'inForm', 'formSearch'];
  const diff = (e) => KEYS.filter(k => k in target && target[k] !== undefined && info(e)[k] !== target[k]);
  let e = document.querySelector('[data-endpoint-atlas-id="' + target.id + '"]');
  if (e) {
    const d = diff(e);
    if (d.length) return { changed: d };
  } else {
    e = [...document.querySelectorAll(target.tag)].find(c => diff(c).length === 0);
  }
  if (!e) return null;
  e.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  await new Promise(r => setTimeout(r, 300));
  if (diff(e).length) return { changed: diff(e) };
  const r = e.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return null;
  return { x: r.left + r.width / 2, y: r.top + Math.min(r.height / 2, 18) };
}`;

let mouse = { x: 40, y: 40 };

async function moveTo(tabId, x, y) {
  // A few intermediate steps: the cursor moves, it does not teleport.
  const steps = 6;
  for (let i = 1; i <= steps; i++) {
    const px = mouse.x + ((x - mouse.x) * i) / steps;
    const py = mouse.y + ((y - mouse.y) * i) / steps;
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: px, y: py });
    await sleep(15 + Math.random() * 25);
  }
  mouse = { x, y };
}

async function clickAt(tabId, x, y) {
  await moveTo(tabId, x, y);
  await jitter(80, 200);
  await cdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
  await jitter(50, 120);
  await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
}

async function key(tabId, spec) {
  await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", ...spec });
  await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key: spec.key, code: spec.code,
                                               windowsVirtualKeyCode: spec.windowsVirtualKeyCode,
                                               modifiers: spec.modifiers || 0 });
}

async function typeText(tabId, text) {
  for (const ch of text) {
    await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", key: ch, text: ch, unmodifiedText: ch });
    await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key: ch });
    await jitter(60, 160);
  }
}

function inSite(url, domain) {
  try {
    const h = new URL(url).hostname;
    return h === domain || h.endsWith("." + domain);
  } catch { return false; }
}

async function waitQuiet(builder, { min = 1500, quiet = 1200, max = 8000 } = {}) {
  // Wait for the page's network to settle: each action's response tends to arrive in waves.
  const t0 = Date.now();
  await sleep(min);
  while (Date.now() - t0 < max && Date.now() - builder.lastActivity < quiet) await sleep(200);
  await jitter(400, 1100);
}

async function execute(tabId, a, domain, builder) {
  const t = a.target || {};
  const label = (t.text || "").slice(0, 40);
  if (a.action === "scroll") {
    for (let i = 0; i < 3; i++) {
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseWheel", x: mouse.x, y: mouse.y,
                                                    deltaX: 0, deltaY: 600 + Math.random() * 600 });
      await jitter(500, 1100);
    }
    return "scroll";
  }
  if (a.action === "back") {
    await chrome.tabs.goBack(tabId).catch(() => {});
    await waitQuiet(builder);
    return "back";
  }
  const ident = { id: t.id, tag: t.tag, text: t.text, href: t.href, type: t.type, inForm: t.inForm,
                  formSearch: t.formSearch };
  const pos = await evalIsolated(tabId, `(${LOCATE_JS})(${JSON.stringify(ident)})`);
  if (!pos) return `${a.action} failed (the element disappeared from the page)`;
  if (pos.changed) return `${a.action} aborted (the element changed since it was observed: ${pos.changed.join(", ")})`;
  if (a.action === "hover") {
    await moveTo(tabId, pos.x, pos.y);
    await jitter(1500, 2500);
    await moveTo(tabId, 5, 5);
    await waitQuiet(builder, { min: 300 });
    return `hover '${label}'`;
  }
  if (a.action === "search") {
    const text = (a.text || "").trim().slice(0, 60);
    await clickAt(tabId, pos.x, pos.y);
    await jitter(200, 400);
    await key(tabId, { key: "a", code: "KeyA", windowsVirtualKeyCode: 65, modifiers: 2, commands: ["selectAll"] });
    await key(tabId, { key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8 });
    await typeText(tabId, text);
    await sleep(800); // autocomplete usually calls the API while typing
    await key(tabId, { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: "\r" });
    await waitQuiet(builder);
    return `search '${text}'`;
  }
  // click
  await clickAt(tabId, pos.x, pos.y);
  await waitQuiet(builder);
  const tab = await chrome.tabs.get(tabId);
  if (!inSite(tab.url, domain)) {
    await chrome.tabs.goBack(tabId).catch(() => {});
    await waitQuiet(builder);
    return `click '${label}' (left the site; went back)`;
  }
  let path = "";
  try { path = t.href ? new URL(t.href).pathname : ""; } catch {}
  return `click '${label}'` + (path ? ` (${path})` : "");
}

async function post(server, path, body) {
  const r = await fetch(`${server}${path}`, { method: "POST", body: JSON.stringify(body),
                                               headers: { "content-type": "application/json" } });
  if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
  return r.json();
}

// status: mutable object read by the popup. shouldStop(): true when the user asks to stop.
export async function explore({ server, tabId, builder, steps, goal, status, shouldStop }) {
  const tab = await chrome.tabs.get(tabId);
  const start = await post(server, "/explore/start", { url: tab.url, steps, goal });
  Object.assign(status, { running: true, step: 0, steps: start.steps, endpoints: 0, desc: "", reason: "",
                          error: null, finished: null });
  if (!builder.sawDocument) {
    // Recording started on an already loaded page: the site's startup calls (e.g. /me, with the
    // user's name) were missed, so account data could not be hidden from Claude. Reload once.
    await chrome.tabs.reload(tabId);
    await waitQuiet(builder);
  }
  builder.takeApi(); // what came before the exploration does not count as new for it
  let result = null;
  while (!shouldStop()) {
    let snapshot;
    try {
      snapshot = await evalIsolated(tabId, `(${start.snapshot_js})({max: 140})`);
    } catch (e) {
      // page in the middle of a navigation: wait and retry
      await sleep(1500);
      snapshot = await evalIsolated(tabId, `(${start.snapshot_js})({max: 140})`);
    }
    status.thinking = true;
    const a = await post(server, "/explore/step", { session: start.session, snapshot,
                                                    requests: builder.takeApi(),
                                                    responses: builder.takeResponses(), result });
    status.thinking = false;
    Object.assign(status, { step: a.step, endpoints: a.endpoints, reason: a.reason || "" });
    if (a.last) status.lastNew = a.last.new;
    if (a.action === "done") { status.finished = a.reason || "end"; break; }
    if (a.action === "skip") { status.desc = a.reason; result = null; continue; }
    if (shouldStop()) break;
    status.desc = `${a.action}${a.target?.text ? ` '${a.target.text.slice(0, 40)}'` : ""}…`;
    let desc;
    status.acting = true;
    try {
      desc = await execute(tabId, a, start.domain, builder);
    } catch (e) {
      desc = `${a.action} failed (${String(e.message || e).slice(0, 100)})`;
    } finally {
      status.acting = false;
    }
    status.desc = desc;
    result = { desc, reason: a.reason || "" };
  }
  status.running = false;
  if (!status.finished) status.finished = shouldStop() ? "stopped by user" : "end";
  return status;
}
