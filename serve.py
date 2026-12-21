"""`apirev serve`: serviço local que recebe gravações da extensão e devolve o relatório.

    POST /analyze?site=<url>&llm=0|1   corpo = HAR  → {"job": id}
    GET  /jobs/<id>                    página de progresso (vira o relatório quando termina)
    GET  /jobs/<id>.json               estado em JSON
    GET  /reports/<id>/<arquivo>       arquivos gerados (report.html, openapi-*.yaml...)
    GET  /status                       {"ok": true}
    POST /explore/start  {url, steps, goal}             → {session, snapshot_js}
    POST /explore/step   {session, snapshot, requests, result} → próxima ação (já validada)

O explorador da extensão ("Explorar com o Claude"): a extensão observa a aba do usuário e executa as
ações; quem decide é o Claude, e quem aplica as regras de segurança é capture/llm_explorer.ExploreState,
o mesmo código do `--explore` — a extensão só executa ações que passaram por aqui.

Segurança: escuta só em 127.0.0.1. POST só sem Origin (programa local) ou com Origin de extensão
(chrome-extension://); um site aberto no navegador não consegue mandar trabalho para cá. O Host
precisa ser 127.0.0.1/localhost (contra DNS rebinding). O HAR recebido tem cookies: é gravado em
~/.cache/apirev/captures com modo 600 e nunca dentro do repositório.
"""
from __future__ import annotations

import html
import json
import mimetypes
import os
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8765
CAPTURES = os.path.expanduser("~/.cache/apirev/captures")
OUT_ROOT = os.path.join(HERE, "out")
MAX_BODY = 500 * 1024 * 1024

JOBS: dict[str, dict] = {}
EXPLORE: dict[str, dict] = {}
MAX_EXPLORE_STEPS = 50


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() or c in ".-" else "-" for c in text)[:60] or "captura"


def run_job(job: dict, har_bytes: bytes):
    import cli

    try:
        os.makedirs(CAPTURES, mode=0o700, exist_ok=True)
        fd = os.open(job["har"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(har_bytes)
        domain = cli.base_domain(job["site"]) if job["site"] else None
        job["log"].append(f"HAR recebido: {len(har_bytes) / 1e6:.1f} MB; domínio {domain or '(todos)'}")
        cli.analyze(job["har"], job["out"], introspect=True, llm=job["llm"],
                    log=lambda *a: job["log"].append(" ".join(map(str, a))), domain=domain)
        job["state"] = "done"
    except Exception as e:  # noqa: BLE001 — o erro vai para a página do job
        job["state"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"
    job["finished"] = time.time()


PAGE = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
{refresh}<title>apirev · {title}</title>
<style>
 body {{ margin:0; background:#0f172a; color:#e2e8f0; font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
 main {{ max-width:860px; margin:48px auto; padding:0 24px; }}
 h1 {{ font-size:22px; margin:0 0 6px; color:#fff; }}
 p {{ color:#94a3b8; margin:0 0 18px; }}
 .bar {{ height:4px; background:#1e293b; border-radius:4px; overflow:hidden; margin-bottom:18px; }}
 .bar i {{ display:block; height:100%; width:35%; background:#2563eb; animation:slide 1.4s ease-in-out infinite; }}
 @keyframes slide {{ 0% {{ margin-left:-35%; }} 100% {{ margin-left:100%; }} }}
 pre {{ background:#111c33; border:1px solid #23314f; border-radius:10px; padding:14px; font-size:12.5px;
       line-height:1.55; white-space:pre-wrap; max-height:60vh; overflow:auto; }}
 .err {{ color:#fecaca; background:rgba(220,38,38,.12); border:1px solid rgba(220,38,38,.35); padding:10px 12px; border-radius:8px; }}
 a {{ color:#93c5fd; }}
</style></head><body><main>
<h1>{title}</h1><p>{subtitle}</p>{bar}{error}<pre>{log}</pre></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "apirev-serve"

    def log_message(self, *a):
        pass

    # ------------------------------------------------------------ helpers

    def _allowed_host(self) -> bool:
        host = (self.headers.get("host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("origin")
        return origin is None or origin.startswith("chrome-extension://")

    def _send(self, code: int, body: bytes | str, ctype="text/plain; charset=utf-8", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        origin = self.headers.get("origin") or ""
        if origin.startswith("chrome-extension://"):
            self.send_header("access-control-allow-origin", origin)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    # ------------------------------------------------------------ rotas

    def do_OPTIONS(self):
        if not self._allowed_host() or not self._origin_ok():
            return self._send(403, "origem não permitida")
        self._send(204, b"", extra={"access-control-allow-methods": "GET, POST",
                                    "access-control-allow-headers": "content-type"})

    def do_GET(self):
        if not self._allowed_host():
            return self._send(403, "host não permitido")
        path = urlparse(self.path).path
        if path == "/status":
            return self._json(200, {"ok": True, "app": "apirev", "jobs": len(JOBS)})
        if path.startswith("/jobs/"):
            jid = path[len("/jobs/"):]
            as_json = jid.endswith(".json")
            jid = jid.removesuffix(".json")
            job = JOBS.get(jid)
            if not job:
                return self._send(404, "job não encontrado")
            if as_json:
                return self._json(200, {k: job[k] for k in ("state", "site", "log", "error")} |
                                  {"report": f"/reports/{jid}/report.html" if job["state"] == "done" else None})
            if job["state"] == "done":
                return self._send(303, "", extra={"location": f"/reports/{jid}/report.html"})
            running = job["state"] == "running"
            page = PAGE.format(
                refresh='<meta http-equiv="refresh" content="1.5">' if running else "",
                title=html.escape(f"Analisando {job['site_host']}…" if running else "A análise falhou"),
                subtitle=html.escape("O relatório abre sozinho quando terminar." +
                                     (" A revisão com o Claude leva um ou dois minutos." if job["llm"] else ""))
                if running else "Veja o erro abaixo.",
                bar='<div class="bar"><i></i></div>' if running else "",
                error=f'<p class="err">{html.escape(job.get("error") or "")}</p>' if job.get("error") else "",
                log=html.escape("\n".join(job["log"][-400:])) or "…",
            )
            return self._send(200, page, "text/html; charset=utf-8")
        if path.startswith("/reports/"):
            parts = path.split("/", 3)
            if len(parts) < 4 or parts[2] not in JOBS:
                return self._send(404, "não encontrado")
            base = os.path.realpath(JOBS[parts[2]]["out"])
            target = os.path.realpath(os.path.join(base, parts[3]))
            if not target.startswith(base + os.sep) or not os.path.isfile(target):
                return self._send(404, "não encontrado")
            ctype = mimetypes.guess_type(target)[0] or "text/plain"
            if ctype.startswith("text/") or target.endswith((".yaml", ".graphql", ".proto", ".json")):
                ctype = ("text/html" if target.endswith(".html") else "text/plain") + "; charset=utf-8"
            with open(target, "rb") as f:
                return self._send(200, f.read(), ctype)
        if path == "/":
            items = "".join(
                f'<li><a href="/jobs/{jid}">{html.escape(j["site_host"])}</a> — {j["state"]}</li>'
                for jid, j in sorted(JOBS.items(), key=lambda kv: -kv[1]["created"]))
            return self._send(200, f"<h1>apirev serve</h1><ul>{items or '<li>nenhuma análise ainda</li>'}</ul>",
                              "text/html; charset=utf-8")
        return self._send(404, "não encontrado")

    def _read_json(self, limit=20 * 1024 * 1024):
        n = int(self.headers.get("content-length") or 0)
        if n <= 0 or n > limit:
            raise ValueError("corpo vazio ou grande demais")
        return json.loads(self.rfile.read(n))

    def _explore_start(self):
        from capture.llm_explorer import SNAPSHOT_JS, ExploreState
        from capture.playwright_explorer import Robots

        body = self._read_json()
        start = str(body.get("url") or "")
        if not start.startswith(("http://", "https://")):
            return self._send(400, "url inválida")
        steps = max(1, min(int(body.get("steps") or 15), MAX_EXPLORE_STEPS))
        robots = Robots(start, log=lambda *a: None)
        state = ExploreState(start, steps, str(body.get("goal") or "")[:200], robots.allowed,
                             backend=body.get("backend") or "auto", decide=EXPLORE_DECIDE)
        sid = uuid.uuid4().hex[:10]
        EXPLORE[sid] = {"state": state, "before": 0, "created": time.time()}
        return self._json(200, {"session": sid, "snapshot_js": SNAPSHOT_JS, "domain": state.domain,
                                "steps": steps})

    def _explore_step(self):
        body = self._read_json()
        sess = EXPLORE.get(str(body.get("session")))
        if not sess:
            return self._send(404, "sessão de exploração não encontrada")
        st = sess["state"]
        for r in body.get("requests") or []:
            st.add_request(str(r.get("method") or "GET"), str(r.get("url") or ""), str(r.get("type") or ""),
                           r.get("postData"), str(r.get("contentType") or ""))
        stats = lambda: {"step": len(st.history), "steps": st.max_steps, "endpoints": len(st.endpoints)}  # noqa: E731
        result = body.get("result")
        if result:
            new = len(st.endpoints) - sess["before"]
            stop = st.record(str(result.get("desc") or "?")[:200], new, str(result.get("reason") or "")[:200])
            sess["last"] = {"desc": result.get("desc"), "new": new}
            if stop:
                return self._json(200, {"action": "done", "reason": stop, "last": sess["last"], **stats()})
        snap = body.get("snapshot") or {}
        if not isinstance(snap.get("elements"), list):
            return self._send(400, "snapshot inválido")
        filtered = st.filter(snap)
        if not filtered["elements"]:
            sess["before"] = len(st.endpoints)
            return self._json(200, {"action": "back", "reason": "nenhum elemento seguro nesta página",
                                    "last": sess.get("last"), **stats()})
        try:
            action = st.decide(st.describe(filtered))
        except Exception as exc:  # noqa: BLE001
            return self._send(502, f"o Claude não respondeu: {exc}")
        if action.get("action") == "done":
            return self._json(200, {"action": "done", "reason": action.get("reason", ""),
                                    "last": sess.get("last"), **stats()})
        refused = st.check(action)
        if refused:
            st.record(refused, 0, action.get("reason", ""))
            return self._json(200, {"action": "skip", "reason": refused, "last": sess.get("last"), **stats()})
        sess["before"] = len(st.endpoints)
        el = st.offered.get(action.get("element", -1))
        return self._json(200, {**action, "target": el, "last": sess.get("last"), **stats()})

    def do_POST(self):
        if not self._allowed_host():
            return self._send(403, "host não permitido")
        if not self._origin_ok():
            return self._send(403, "origem não permitida: só a extensão apirev recorder ou programas locais")
        url = urlparse(self.path)
        if url.path in ("/explore/start", "/explore/step"):
            try:
                return self._explore_start() if url.path == "/explore/start" else self._explore_step()
            except (ValueError, TypeError) as exc:
                return self._send(400, f"pedido inválido: {exc}")
        if url.path != "/analyze":
            return self._send(404, "não encontrado")
        n = int(self.headers.get("content-length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._send(413, "HAR vazio ou grande demais")
        body = self.rfile.read(n)
        try:
            har = json.loads(body)
            assert isinstance(har.get("log", {}).get("entries"), list)
        except Exception:
            return self._send(400, "o corpo não é um HAR")
        q = parse_qs(url.query)
        site = (q.get("site") or [""])[0]
        host = urlparse(site).hostname or "captura"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        jid = uuid.uuid4().hex[:10]
        name = f"{_slug(host)}-{stamp}"
        job = {"state": "running", "site": site, "site_host": host, "llm": (q.get("llm") or ["0"])[0] == "1",
               "har": os.path.join(CAPTURES, name + ".har"), "out": os.path.join(OUT_ROOT, name),
               "log": [], "error": None, "created": time.time()}
        JOBS[jid] = job
        threading.Thread(target=run_job, args=(job, body), daemon=True).start()
        return self._json(202, {"job": jid, "out": job["out"]})


# Testes trocam por uma função roteirizada; None = o Claude de verdade.
EXPLORE_DECIDE = None


def serve(port: int = PORT, log=print):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log(f"apirev serve em http://127.0.0.1:{port} — esperando gravações da extensão (Ctrl+C para sair)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
