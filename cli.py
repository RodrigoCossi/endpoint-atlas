"""Endpoint Atlas — reverse-engineer website APIs → OpenAPI 3 / GraphQL SDL.

    endpoint-atlas capture <url> [--profile script.yaml] [--out site.har] [--headed] [--var k=v]
    endpoint-atlas analyze <har> [--out out/] [--no-introspect] [--llm]
    endpoint-atlas run <url>     (capture + analyze)
    endpoint-atlas ask <url|har> "question"     (answers it with the site's own API)
    endpoint-atlas login <url> [--state name]   (log in by hand once; capture/run --state reuse it)
    endpoint-atlas serve [--port 8765]          (receives recordings from the Endpoint Atlas recorder extension)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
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
        print(f"Using logged-in session {state}")
    result = capture(args.url, args.har, load_profile(args.profile), args.headed, _vars(args.var),
                     ignore_robots=args.ignore_robots, state=state, explore=args.explore, goal=args.goal or "",
                     llm_backend=getattr(args, "llm_backend", "auto"))
    print(f"\nHAR saved to {result['har']}")
    return result


# Registrable domain (multi-label public suffixes, IPs, localhost): one implementation, shared with the explorer.
from capture.llm_explorer import base_domain  # noqa: E402,F401


def in_domain(entry: dict, domain: str) -> bool:
    host = urlparse(entry["request"]["url"]).hostname or ""
    return host == domain or host.endswith("." + domain)


KEEP_MARKER = "KEEP-CREDENTIALS.txt"
KEEP_WARNING = ("Kept credentials: this folder contains cookies, tokens and keys as the site received them. "
                "Do not share it, and do not put it in a git repository.")


def guard_keep_credentials(out_dir: str) -> None:
    """Refuses a folder inside a git repository: a public repo would publish the credentials."""
    probe = os.path.abspath(out_dir)
    while not os.path.isdir(probe):
        probe = os.path.dirname(probe)
    r = subprocess.run(["git", "-C", probe, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if r.returncode == 0:
        raise SystemExit(f"--keep-credentials: {out_dir} is inside the git repository {r.stdout.strip()}. "
                         "Choose a folder outside any repository.")


def mark_keep_credentials(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, KEEP_MARKER), "w", encoding="utf-8") as f:
        f.write(KEEP_WARNING + "\n")


def analyze(har: str | list[str], out_dir: str, introspect: bool = True, llm: bool = False, log=print,
            domain: str | None = None, llm_backend: str = "auto", keep_credentials: bool = False) -> dict:
    if keep_credentials:
        guard_keep_credentials(out_dir)
        mark_keep_credentials(out_dir)
        log(f"⚠ {KEEP_WARNING}")
    entries, sockets = load_capture(har, keep_credentials=keep_credentials)
    if domain:
        total = len(entries)
        entries = [e for e in entries if in_domain(e, domain)]
        sockets = [s for s in sockets if in_domain({"request": {"url": s["url"]}}, domain)]
        log(f"Domain filter {domain}: {len(entries)} of {total} requests kept "
            "(third-party ads and trackers dropped).")
    plugins = []
    for cls in registered():
        opts = {"introspect": introspect} if cls.name == "graphql" else {}
        plugins.append(cls(**opts))
    claimed = dispatch(entries, plugins)

    log(f"{len(entries)} requests; " + ", ".join(f"{k}: {len(v)}" for k, v in claimed.items()))
    summaries = {p.name: p.summary() for p in plugins}

    if llm:
        from llm.refine import apply_review, pick_backend, review, review_via_claude_code

        backend = pick_backend(llm_backend)
        log(f"→ review with Claude (Sonnet, via {'API' if backend == 'api' else 'Claude Code subscription'})…")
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
            log(f"  grouping? {issue}")
        summaries = {p.name: p.summary() for p in plugins}  # reflects revised templates and names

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

    from core.report import build_report, copy_assets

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
    site = domain or (sorted(docs)[0] if docs else "capture")
    report_path = os.path.join(out_dir, "report.html")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(build_report(site, docs, gql_report, stats, ws.report(),
                             grpc_p.report() if grpc_p else []))
    copy_assets(out_dir)
    written.append(report_path)

    rest = summaries.get("rest", {}).get("endpoints", [])
    gql = summaries.get("graphql", {}).get("endpoints", [])
    log(f"\nREST: {len(rest)} endpoints on {len({e['host'] for e in rest})} hosts")
    for e in sorted(rest, key=lambda e: -e["count"])[:25]:
        log(f"{e['count']:4}  {e['method']:6} {e['host']}{e['path']}")
    log(f"GraphQL: {len(gql)} endpoints")
    for g in gql:
        mode = "introspection" if g["introspection"] else "reconstructed"
        log(f"  {g['endpoint']}  ({mode}; {len(g['operations'])} operations, "
            f"{len(g['persisted_hash_only'])} hash-only)")
    if grpc_p and grpc_p.methods:
        log(f"gRPC-web: {len(grpc_p.methods)} methods")
        for (h, svc, meth), m in sorted(grpc_p.methods.items()):
            log(f"  {m.count:4}  {h}/{svc}/{meth}")
    if ws.channels:
        log(f"WebSocket: {len(ws.channels)} channels")
        for ch in ws.summary()["channels"]:
            types = ", ".join(f"{g['name']}×{g['count']}" for g in ch["sent"] + ch["received"])
            log(f"  {ch['host']}{ch['path']}  ({ch['connections']} connections; {types[:200]})")
    log("\nFiles:")
    for w in written:
        log(f"  {os.path.relpath(w)}")
    return {"written": written, "summaries": summaries}


def cmd_ask(args) -> dict:
    from capture.playwright_explorer import Robots
    from llm.ask import AskSession, format_result, save_result

    domain = args.domain
    if os.path.isfile(args.target):
        har = args.target
    else:
        if "://" not in args.target:
            raise SystemExit(f"'{args.target}' is neither a URL (https://…) nor an existing HAR file")
        args.url, args.goal, har = args.target, f"find the data that answers: {args.question}", args.har
        args.profile = args.var = None
        cmd_capture(args)
        domain = domain or base_domain(args.target)
    robots = Robots("", ignore=args.ignore_robots)   # each API host's robots.txt is read when first used
    session = AskSession(har, domain=domain, robots_allowed=robots.allowed, max_calls=args.max_calls,
                         backend=args.llm_backend)
    print(f"\n{len(session.tools)} readable endpoints. Asking Claude…")
    result = session.run(args.question)
    print(format_result(result))
    print(f"\nSaved to {os.path.relpath(save_result(result, args.out))}")
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(prog="endpoint-atlas", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def capture_args(p):
        p.add_argument("url", nargs="?", help="start URL (optional if the profile has 'start')")
        p.add_argument("--profile", help="YAML action profile (e.g. profiles/nyt.yaml)")
        p.add_argument("--har", default="capture.har", help="output HAR file")
        p.add_argument("--headed", action="store_true", help="show the browser window")
        p.add_argument("--var", action="append", help="profile variable, e.g. --var query=climate")
        p.add_argument("--ignore-robots", action="store_true",
                       help="ignore the site's robots.txt (default: obey it)")
        p.add_argument("--state", help="session saved by 'endpoint-atlas login' (name or .json path)")
        p.add_argument("--explore", type=int, default=0, metavar="N",
                       help="let Claude explore the site on its own for up to N actions, looking for new endpoints")
        p.add_argument("--goal", help="exploration focus, e.g. 'search and product pages'")

    def analyze_args(p):
        p.add_argument("--out", default="out", help="output folder")
        p.add_argument("--no-introspect", action="store_true",
                       help="don't send the introspection query to GraphQL endpoints")
        p.add_argument("--llm", action="store_true",
                       help="optional review with Claude (needs ANTHROPIC_API_KEY)")
        p.add_argument("--llm-backend", choices=["auto", "api", "claude-code"], default="auto",
                       help="auto: API if ANTHROPIC_API_KEY is set, otherwise the Claude Code subscription")
        p.add_argument("--domain", help="only analyze this domain and its subdomains (e.g. anilist.co). "
                       "For run, defaults to the site's domain")
        p.add_argument("--all-hosts", action="store_true", help="don't filter by domain")
        p.add_argument("--keep-credentials", action="store_true",
                       help="keep cookies, tokens and keys in the outputs (for your own use, e.g. a pentest). "
                       "Off by default. The folder is marked and must be outside any git repository")

    p = sub.add_parser("capture", help="browse and record a HAR")
    capture_args(p)
    p.add_argument("--llm-backend", choices=["auto", "api", "claude-code"], default="auto")
    p = sub.add_parser("analyze", help="read one or more HARs and generate OpenAPI/SDL")
    p.add_argument("har", nargs="+", help="one or more HAR files (sessions are merged)")
    analyze_args(p)
    p = sub.add_parser("ask", help="answer a question with the site's own API (read-only)")
    p.add_argument("target", help="the site's URL, or a HAR already captured")
    p.add_argument("question", help="what you want to know, in plain words")
    p.add_argument("--explore", type=int, default=12, metavar="N",
                   help="actions Claude may take to find the right endpoints (default 12; URL only)")
    p.add_argument("--max-calls", type=int, default=60, help="API calls it may make (default 60)")
    p.add_argument("--har", default="ask.har", help="where to save the capture (default ask.har; URL only)")
    p.add_argument("--out", default="out", help="output folder (answer.json)")
    p.add_argument("--domain", help="only use this domain's endpoints (default for a URL: the site's domain)")
    p.add_argument("--headed", action="store_true", help="show the browser window")
    p.add_argument("--state", help="session saved by 'endpoint-atlas login' (name or .json path)")
    p.add_argument("--ignore-robots", action="store_true", help="ignore the site's robots.txt (default: obey it)")
    p.add_argument("--llm-backend", choices=["auto", "api", "claude-code"], default="auto")
    p = sub.add_parser("login", help="open the browser so you can log in to the site; saves the session")
    p.add_argument("url")
    p.add_argument("--state", help="session name (default: the site's domain)")
    p.add_argument("--timeout", type=float, default=15, help="minutes to wait (default 15)")
    p = sub.add_parser("serve", help="local service for the browser extension")
    p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("run", help="capture + analyze")
    capture_args(p)
    analyze_args(p)

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        from serve import serve
        serve(args.port)
    elif args.cmd == "ask":
        cmd_ask(args)
    elif args.cmd == "login":
        from capture.session import login
        login(args.url, args.state or base_domain(args.url), timeout_min=args.timeout)
    elif args.cmd == "capture":
        cmd_capture(args)
    elif args.cmd == "analyze":
        analyze(args.har, args.out, not args.no_introspect, args.llm,
                domain=None if args.all_hosts else args.domain, llm_backend=args.llm_backend,
                keep_credentials=args.keep_credentials)
    else:
        result = cmd_capture(args)
        if result["blocked"]:
            print("Analyzing anyway what was captured before the block.\n")
        from capture.playwright_explorer import load_profile
        start = args.url or load_profile(args.profile).get("start", "")
        domain = None if args.all_hosts else (args.domain or base_domain(start))
        analyze(args.har, args.out, not args.no_introspect, args.llm, domain=domain,
                llm_backend=args.llm_backend, keep_credentials=args.keep_credentials)


if __name__ == "__main__":
    main()
