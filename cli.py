"""apirev — engenharia reversa de APIs de sites → OpenAPI 3 / GraphQL SDL.

    apirev capture <url> [--profile roteiro.yaml] [--out site.har] [--headed] [--var k=v]
    apirev analyze <har> [--out out/] [--no-introspect] [--llm]
    apirev run <url>     (capture + analyze)
    apirev login <url> [--state nome]   (login manual uma vez; capture/run --state reaproveitam)
    apirev serve [--port 8765]          (recebe gravações da extensão apirev recorder)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from core.har import load_capture  # noqa: E402
from core.plugin import dispatch, registered  # noqa: E402


def _vars(pairs):
    out = {}
    for p in pairs or []:
        k, _, v = p.partition("=")
        out[k] = v
    return out


def cmd_capture(args) -> dict:
    from capture.playwright_explorer import capture, load_profile

    state = None
    if args.state:
        from capture.session import load_state
        state = load_state(args.state)
        print(f"Usando a sessão logada {state}")
    result = capture(args.url, args.har, load_profile(args.profile), args.headed, _vars(args.var),
                     ignore_robots=args.ignore_robots, state=state, explore=args.explore, goal=args.goal or "",
                     llm_backend=getattr(args, "llm_backend", "auto"))
    print(f"\nHAR salvo em {result['har']}")
    return result


def base_domain(url: str) -> str:
    """Domínio "registrável" aproximado: os dois últimos rótulos (anilist.co, nytimes.com).

    Aproximação: erra em sufixos de dois níveis como .co.uk / .com.br (use --domain nesses casos).
    """
    host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def in_domain(entry: dict, domain: str) -> bool:
    host = urlparse(entry["request"]["url"]).hostname or ""
    return host == domain or host.endswith("." + domain)


def analyze(har: str | list[str], out_dir: str, introspect: bool = True, llm: bool = False, log=print,
            domain: str | None = None, llm_backend: str = "auto") -> dict:
    entries, sockets = load_capture(har)
    if domain:
        total = len(entries)
        entries = [e for e in entries if in_domain(e, domain)]
        sockets = [s for s in sockets if in_domain({"request": {"url": s["url"]}}, domain)]
        log(f"Filtro de domínio {domain}: {len(entries)} de {total} requisições ficam "
            "(anúncios e rastreadores de terceiros saem).")
    plugins = []
    for cls in registered():
        opts = {"introspect": introspect} if cls.name == "graphql" else {}
        plugins.append(cls(**opts))
    claimed = dispatch(entries, plugins)

    log(f"{len(entries)} requisições; " + ", ".join(f"{k}: {len(v)}" for k, v in claimed.items()))
    summaries = {p.name: p.summary() for p in plugins}

    if llm:
        from llm.refine import apply_review, pick_backend, review, review_via_claude_code

        backend = pick_backend(llm_backend)
        log(f"→ revisão com o Claude (Sonnet, via {'API' if backend == 'api' else 'assinatura do Claude Code'})…")
        result = review(summaries) if backend == "api" else review_via_claude_code(summaries)
        rest = next((p for p in plugins if p.name == "rest"), None)
        gql = next((p for p in plugins if p.name == "graphql"), None)
        for line in apply_review(rest, result, gql):
            log(f"  {line}")
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "llm_review.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
        llm_file = os.path.join(out_dir, "llm_review.json")
        for issue in result.get("grouping_issues", []):
            log(f"  agrupamento? {issue}")
        summaries = {p.name: p.summary() for p in plugins}  # reflete templates e nomes revisados

    from plugins.websocket import WebSocketAnalyzer

    ws = WebSocketAnalyzer()
    ws.ingest(sockets)
    if sockets:
        summaries["websocket"] = ws.summary()

    written = [llm_file] if llm else []
    for p in plugins:
        written += p.emit(out_dir)
    written += ws.emit(out_dir)
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summaries, f, indent=1, ensure_ascii=False)
    written.append(os.path.join(out_dir, "summary.json"))

    from core.report import build_report

    rest_p = next((p for p in plugins if p.name == "rest"), None)
    gql_p = next((p for p in plugins if p.name == "graphql"), None)
    gql_report = getattr(gql_p, "report", []) if gql_p else []
    docs = rest_p.openapi_by_host() if rest_p else {}
    stats = {
        "requests": len(entries),
        "rest_endpoints": sum(len(v) for d in docs.values() for v in d["paths"].values()),
        "graphql_ops": sum(len(g["operations"]) + len(g["persisted"]) for g in gql_report),
        "llm": llm,
        "ws_channels": len(ws.channels),
    }
    grpc_p = next((p for p in plugins if p.name == "grpc-web"), None)
    stats["grpc_methods"] = len(grpc_p.methods) if grpc_p else 0
    site = domain or (sorted(docs)[0] if docs else "captura")
    report_path = os.path.join(out_dir, "report.html")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(build_report(site, docs, gql_report, stats, ws.report(),
                             grpc_p.report() if grpc_p else []))
    written.append(report_path)

    rest = summaries.get("rest", {}).get("endpoints", [])
    gql = summaries.get("graphql", {}).get("endpoints", [])
    log(f"\nREST: {len(rest)} endpoints em {len({e['host'] for e in rest})} hosts")
    for e in sorted(rest, key=lambda e: -e["count"])[:25]:
        log(f"{e['count']:4}  {e['method']:6} {e['host']}{e['path']}")
    log(f"GraphQL: {len(gql)} endpoints")
    for g in gql:
        mode = "introspecção" if g["introspection"] else "reconstruído"
        log(f"  {g['endpoint']}  ({mode}; {len(g['operations'])} operações, "
            f"{len(g['persisted_hash_only'])} só por hash)")
    if grpc_p and grpc_p.methods:
        log(f"gRPC-web: {len(grpc_p.methods)} métodos")
        for (h, svc, meth), m in sorted(grpc_p.methods.items()):
            log(f"  {m.count:4}  {h}/{svc}/{meth}")
    if ws.channels:
        log(f"WebSocket: {len(ws.channels)} canais")
        for ch in ws.summary()["channels"]:
            types = ", ".join(f"{g['name']}×{g['count']}" for g in ch["sent"] + ch["received"])
            log(f"  {ch['host']}{ch['path']}  ({ch['connections']} conexões; {types[:200]})")
    log("\nArquivos:")
    for w in written:
        log(f"  {os.path.relpath(w)}")
    return {"written": written, "summaries": summaries}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="apirev", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def capture_args(p):
        p.add_argument("url", nargs="?", help="URL inicial (opcional se o roteiro tiver 'start')")
        p.add_argument("--profile", help="roteiro de ações em YAML (ex.: profiles/nyt.yaml)")
        p.add_argument("--har", default="capture.har", help="arquivo HAR de saída")
        p.add_argument("--headed", action="store_true", help="abre a janela do navegador")
        p.add_argument("--var", action="append", help="variável do roteiro, ex.: --var query=climate")
        p.add_argument("--ignore-robots", action="store_true",
                       help="não respeita o robots.txt do site (padrão: respeita)")
        p.add_argument("--state", help="sessão salva por 'apirev login' (nome ou caminho .json)")
        p.add_argument("--explore", type=int, default=0, metavar="N",
                       help="o Claude explora o site sozinho por até N ações, buscando endpoints novos")
        p.add_argument("--goal", help="foco da exploração, ex.: 'busca e páginas de produto'")

    def analyze_args(p):
        p.add_argument("--out", default="out", help="pasta de saída")
        p.add_argument("--no-introspect", action="store_true",
                       help="não manda a query de introspecção aos endpoints GraphQL")
        p.add_argument("--llm", action="store_true",
                       help="revisão opcional com o Claude (precisa de ANTHROPIC_API_KEY)")
        p.add_argument("--llm-backend", choices=["auto", "api", "claude-code"], default="auto",
                       help="auto: API se houver ANTHROPIC_API_KEY, senão a assinatura do Claude Code")
        p.add_argument("--domain", help="só analisa este domínio e subdomínios (ex.: anilist.co). "
                       "No run, o padrão é o domínio do site")
        p.add_argument("--all-hosts", action="store_true", help="não filtra por domínio")

    p = sub.add_parser("capture", help="navega e grava um HAR")
    capture_args(p)
    p.add_argument("--llm-backend", choices=["auto", "api", "claude-code"], default="auto")
    p = sub.add_parser("analyze", help="lê um ou mais HARs e gera OpenAPI/SDL")
    p.add_argument("har", nargs="+", help="um ou mais arquivos HAR (sessões somadas)")
    analyze_args(p)
    p = sub.add_parser("login", help="abre o navegador para você entrar no site; salva a sessão")
    p.add_argument("url")
    p.add_argument("--state", help="nome da sessão (padrão: domínio do site)")
    p.add_argument("--timeout", type=float, default=15, help="minutos de espera (padrão 15)")
    p = sub.add_parser("serve", help="serviço local para a extensão do navegador")
    p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("run", help="capture + analyze")
    capture_args(p)
    analyze_args(p)

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        from serve import serve
        serve(args.port)
    elif args.cmd == "login":
        from capture.session import login
        login(args.url, args.state or base_domain(args.url), timeout_min=args.timeout)
    elif args.cmd == "capture":
        cmd_capture(args)
    elif args.cmd == "analyze":
        analyze(args.har, args.out, not args.no_introspect, args.llm,
                domain=None if args.all_hosts else args.domain, llm_backend=args.llm_backend)
    else:
        result = cmd_capture(args)
        if result["blocked"]:
            print("Análise feita mesmo assim sobre o que foi capturado antes do bloqueio.\n")
        from capture.playwright_explorer import load_profile
        start = args.url or load_profile(args.profile).get("start", "")
        domain = None if args.all_hosts else (args.domain or base_domain(start))
        analyze(args.har, args.out, not args.no_introspect, args.llm, domain=domain,
                llm_backend=args.llm_backend)


if __name__ == "__main__":
    main()
