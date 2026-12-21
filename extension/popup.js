const $ = (id) => document.getElementById(id);
const send = (cmd, extra = {}) => chrome.runtime.sendMessage({ cmd, ...extra });

let activeTab = null;
let timer = null;

function fmtClock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

function show(state) {
  for (const id of ["idle", "recording", "stopped"]) $(id).hidden = id !== state;
}

function fill(prefix, st) {
  $(prefix + "Req").textContent = st.requests ?? 0;
  $(prefix + "Api").textContent = st.api ?? 0;
  $(prefix + "Ws").textContent = st.frames ?? 0;
  $(prefix + "Hosts").textContent = st.hosts ?? 0;
}

function error(id, msg) {
  $(id).textContent = msg;
  $(id).hidden = !msg;
}

async function refresh() {
  const st = await send("status");
  $("server").classList.toggle("on", !!st.server);
  $("server").classList.toggle("off", !st.server);
  $("server").title = st.server ? "Endpoint Atlas serve is running on 127.0.0.1:8765"
                                : "Endpoint Atlas serve is off: run bin/endpoint-atlas serve";
  if (st.state === "recording") {
    show("recording");
    $("recSite").textContent = st.site;
    $("clock").textContent = fmtClock(Date.now() - st.startedAt);
    fill("s", st);
    const ex = st.explore;
    const running = !!ex?.running;
    $("exploreIdle").hidden = running;
    $("exploreRun").hidden = !running;
    $("exploreBtn").disabled = !st.server;
    $("exServerHint").hidden = !!st.server;
    if (running) {
      $("exTitle").textContent = ex.thinking ? "Claude thinking…" : "Claude exploring";
      $("exStep").textContent = `${ex.step}/${ex.steps}`;
      $("exDesc").textContent = ex.desc || "—";
      $("exReason").textContent = ex.reason || "";
      $("exEndpoints").textContent = ex.endpoints ?? 0;
    }
    $("exDone").hidden = !(ex && !running && ex.finished && !ex.error);
    if (ex && !running && ex.finished) {
      $("exDone").textContent = `Exploration finished (${ex.finished}): ${ex.step} actions, ${ex.endpoints} distinct endpoints.`;
    }
    error("exError", ex?.error ? `Exploration stopped: ${ex.error}` : "");
  } else if (st.state === "stopped") {
    show("stopped");
    $("doneSite").textContent = st.site;
    $("doneTime").textContent = fmtClock(st.stoppedAt - st.startedAt);
    fill("d", st);
    $("sendBtn").disabled = !st.server;
    $("serverHint").hidden = !!st.server;
  } else {
    show("idle");
    let host = "—";
    try { host = new URL(activeTab.url).hostname || "—"; } catch {}
    $("tabSite").textContent = host;
    $("startBtn").disabled = st.state === "starting" || !/^https?:/.test(activeTab?.url || "");
    error("idleError", st.error || "");
  }
}

$("startBtn").onclick = async () => {
  error("idleError", "");
  const r = await send("start", { tabId: activeTab.id,
                                  options: { reload: $("optReload").checked, follow: $("optFollow").checked } });
  if (!r.ok) error("idleError", r.error);
  refresh();
};

$("stopBtn").onclick = async () => { $("stopBtn").disabled = true; await send("stop"); $("stopBtn").disabled = false; refresh(); };

$("exploreBtn").onclick = async () => {
  error("exError", "");
  const steps = Math.max(1, Math.min(50, parseInt($("exSteps").value, 10) || 15));
  const r = await send("explore", { options: { steps, goal: $("exGoal").value.trim() } });
  if (!r.ok) error("exError", r.error);
  refresh();
};

$("exStopBtn").onclick = async () => { await send("stopExplore"); refresh(); };

$("discardBtn").onclick = async () => { await send("discard"); refresh(); };

$("downloadBtn").onclick = async () => {
  const r = await send("har");
  if (!r.ok) return error("stoppedError", r.error);
  const url = URL.createObjectURL(new Blob([r.har], { type: "application/json" }));
  const a = Object.assign(document.createElement("a"), { href: url, download: r.name });
  document.body.append(a);
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
};

$("sendBtn").onclick = async () => {
  error("stoppedError", "");
  $("sendBtn").disabled = true;
  $("sendBtn").lastChild.textContent = "Sending…";
  const r = await send("send", { options: { llm: $("optLlm").checked } });
  $("sendBtn").lastChild.textContent = "Analyze in Endpoint Atlas";
  $("sendBtn").disabled = false;
  if (!r.ok) error("stoppedError", r.error);
};

(async () => {
  [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await refresh();
  timer = setInterval(refresh, 1000);
})();
