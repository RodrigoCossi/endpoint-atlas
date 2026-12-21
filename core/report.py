"""HTML report of an analysis: a single file that opens in any browser.

- One tab per REST host with Swagger UI (a pinned local copy, copied next to the report: no CDN).
- One tab per GraphQL endpoint: SDL schema, operations with text and hash-only persisted queries.
The data is embedded in the HTML (already masked), so the file can be sent to another device.
"""
from __future__ import annotations

import html
import json
import os
import shutil
from datetime import date


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor", "swagger-ui")


def copy_assets(out_dir: str) -> None:
    """Swagger UI 5.36.0 (pinned, verified copy in core/vendor) next to the report: works offline and does
    not run third-party code from a CDN."""
    dest = os.path.join(out_dir, "assets")
    os.makedirs(dest, exist_ok=True)
    for name in ("swagger-ui-bundle.js", "swagger-ui.css", "LICENSE", "NOTICE"):
        shutil.copyfile(os.path.join(VENDOR, name), os.path.join(dest, name))


def _script_json(obj) -> str:
    """JSON safe inside <script>: site data must not be able to close the tag ("</script>")."""
    return (json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _ws_rows(groups: list[dict], direction: str) -> str:
    rows = []
    for g in groups:
        ex = "" if g["example"] is None else json.dumps(g["example"], ensure_ascii=False, indent=1)
        kind = f"<code>{_esc(g['type_key'])} = {_esc(g['type_value'])}</code>" if g.get("type_value") else \
            f"<span class='muted'>{_esc(g['kind'])}</span>"
        rows.append(
            f"<tr><td><span class='dir {direction}'>{'→ sends' if direction == 'sent' else '← receives'}</span></td>"
            f"<td><code>{_esc(g['name'])}</code></td><td>{kind}</td><td>{g['count']}</td>"
            f"<td>{'<details><summary>example</summary><pre>' + _esc(ex) + '</pre></details>' if ex else ''}</td></tr>")
    return "\n".join(rows)


def build_report(site: str, openapi_docs: dict[str, dict], graphql: list[dict], stats: dict,
                 websockets: list[dict] | None = None, grpc: list[dict] | None = None) -> str:
    """openapi_docs: host → document. graphql: [{endpoint, sdl, operations, persisted, mode}].
    websockets: [{url, connections, query, sent, received}] (WebSocketAnalyzer.report())."""
    websockets = websockets or []
    grpc = grpc or []
    tabs = []
    for host in sorted(openapi_docs):
        n = sum(len(v) for v in openapi_docs[host]["paths"].values())
        tabs.append({"id": f"rest-{len(tabs)}", "kind": "REST", "label": host, "count": n})
    for g in graphql:
        n = len(g["operations"]) + len(g["persisted"])
        tabs.append({"id": f"gql-{len(tabs)}", "kind": "GraphQL", "label": g["endpoint"].split("://", 1)[-1],
                     "count": n})
    for w in websockets:
        tabs.append({"id": f"ws-{len(tabs)}", "kind": "WS", "label": w["url"].split("://", 1)[-1],
                     "count": len(w["sent"]) + len(w["received"])})
    for g in grpc:
        tabs.append({"id": f"grpc-{len(tabs)}", "kind": "gRPC", "label": g["host"], "count": len(g["methods"])})

    nav = "\n".join(
        f'<button class="tab" data-tab="{t["id"]}"><span class="kind {t["kind"].lower()}">{t["kind"]}</span>'
        f'<span class="lbl">{_esc(t["label"])}</span><span class="cnt">{t["count"]}</span></button>'
        for t in tabs) or '<p class="empty">No API found in this capture.</p>'

    panels = []
    rest_specs = {}
    i = 0
    for host in sorted(openapi_docs):
        tid = tabs[i]["id"]
        rest_specs[tid] = openapi_docs[host]
        panels.append(f'<section class="panel" id="{tid}"><div class="swagger" id="sw-{tid}"></div></section>')
        i += 1
    for g in graphql:
        tid = tabs[i]["id"]
        i += 1
        ops_rows = "\n".join(
            f"<tr><td><code>{_esc(o.get('operationName') or '(unnamed)')}</code></td><td>{o['count']}</td>"
            f"<td>{_esc(o.get('description', ''))}</td>"
            f"<td><details><summary>query</summary><pre>{_esc(o.get('query') or '')}</pre></details></td></tr>"
            for o in sorted(g["operations"], key=lambda o: -o["count"]))
        pq_rows = "\n".join(
            f"<tr><td><code>{_esc(p.get('operationName') or '(unnamed)')}</code></td><td>{p['count']}</td>"
            f"<td>{_esc(p.get('description', ''))}</td>"
            f"<td><code class='hash'>{_esc(p['sha256Hash'][:16])}…</code></td>"
            f"<td><details><summary>variables</summary><pre>"
            f"{_esc(json.dumps(p.get('variables_examples', [])[:1], ensure_ascii=False, indent=1))}</pre></details></td></tr>"
            for p in sorted(g["persisted"], key=lambda p: -p["count"]))
        mode = {
            "introspection": "Full schema (the server accepted introspection).",
            "refused": "Partial schema: the server refused introspection; rebuilt from queries and responses.",
        }.get(g["mode"], "Partial schema (introspection not attempted); rebuilt from queries and responses.")
        panels.append(f"""<section class="panel" id="{tid}">
  <div class="gql">
    <h2>{_esc(g['endpoint'])}</h2>
    <p class="muted">{mode}</p>
    <h3>Operations with text <span class="pill">{len(g['operations'])}</span></h3>
    {'<table><thead><tr><th>operation</th><th>count</th><th>description</th><th></th></tr></thead><tbody>' + ops_rows + '</tbody></table>' if ops_rows else '<p class="muted">None.</p>'}
    <h3>Hash-only persisted queries <span class="pill">{len(g['persisted'])}</span></h3>
    <p class="muted">The client sent only the query hash; the text does not appear in the traffic. The types of these
       operations were inferred from the responses and are marked in the schema.</p>
    {'<table><thead><tr><th>operation</th><th>count</th><th>description</th><th>hash</th><th></th></tr></thead><tbody>' + pq_rows + '</tbody></table>' if pq_rows else '<p class="muted">None.</p>'}
    <h3>Schema (SDL)</h3>
    <pre class="sdl">{_esc(g['sdl'])}</pre>
  </div>
</section>""")

    for w in websockets:
        tid = tabs[i]["id"]
        i += 1
        rows = _ws_rows(w["sent"], "sent") + "\n" + _ws_rows(w["received"], "received")
        q = (" URL parameters: " + ", ".join(f"<code>{_esc(k)}</code>" for k in w["query"]) + ".") if w["query"] else ""
        panels.append(f"""<section class="panel" id="{tid}">
  <div class="gql">
    <h2>{_esc(w['url'])}</h2>
    <p class="muted">WebSocket: {w['connections']} connection(s) seen.{q} Messages grouped by the field that
       indicates the type; the full schema of each one is in <code>asyncapi-*.yaml</code>.</p>
    <table><thead><tr><th>direction</th><th>message</th><th>type</th><th>count</th><th></th></tr></thead>
    <tbody>{rows}</tbody></table>
  </div>
</section>""")

    for g in grpc:
        tid = tabs[i]["id"]
        i += 1
        rows = "\n".join(
            f"<tr><td><code>{_esc(m.service)}/{_esc(m.method)}</code></td><td>{m.count}</td>"
            f"<td>{len(m.request.fields)} → {len(m.response.fields)}</td>"
            f"<td>{'stream' if m.streaming else 'unary'}</td>"
            f"<td>{_esc(', '.join(f'{k}×{v}' for k, v in sorted(m.statuses.items())))}</td></tr>"
            for m in g["methods"])
        panels.append(f"""<section class="panel" id="{tid}">
  <div class="gql">
    <h2>{_esc(g['host'])}</h2>
    <p class="muted">gRPC-web: binary protobuf decoded without the original .proto. Field numbers and wire types
       are the ones seen in the traffic; the names (<code>field_N</code>) are made up.</p>
    <table><thead><tr><th>method</th><th>count</th><th>fields (request → response)</th><th>mode</th><th>grpc-status</th></tr></thead>
    <tbody>{rows}</tbody></table>
    <h3>Reconstructed .proto</h3>
    <pre class="sdl">{_esc(g['proto'])}</pre>
  </div>
</section>""")

    chips = "".join(f'<span class="chip">{c}</span>' for c in [
        f"<b>{stats.get('requests', 0)}</b> requests analyzed",
        f"<b>{stats.get('rest_endpoints', 0)}</b> REST endpoints",
        f"<b>{stats.get('graphql_ops', 0)}</b> GraphQL operations",
        *([f"<b>{stats['ws_channels']}</b> WebSocket channels"] if stats.get("ws_channels") else []),
        *([f"<b>{stats['grpc_methods']}</b> gRPC-web methods"] if stats.get("grpc_methods") else []),
        "reviewed by <b>Claude</b>" if stats.get("llm") else "no LLM review",
        "cookies and tokens <b>masked</b>",
    ])

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Endpoint Atlas · {_esc(site)}</title>
<link rel="stylesheet" href="assets/swagger-ui.css">
<style>
  :root {{ --bg:#f6f7f9; --ink:#0f172a; --muted:#64748b; --line:#e2e8f0; --rest:#2563eb; --gql:#db2777; --ws:#059669; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
         font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  .hero {{ background:#0f172a; color:#e2e8f0; padding:22px 24px 18px; }}
  .hero h1 {{ margin:0 0 4px; font-size:22px; font-weight:650; color:#fff; }}
  .hero p {{ margin:0; font-size:14px; color:#94a3b8; line-height:1.5; max-width:900px; }}
  .chips {{ margin-top:12px; display:flex; flex-wrap:wrap; gap:8px; }}
  .chip {{ font-size:12px; padding:4px 10px; border-radius:999px; background:#1e293b; color:#cbd5e1;
          border:1px solid #334155; }}
  .chip b {{ color:#fff; }}
  nav {{ display:flex; gap:8px; flex-wrap:wrap; padding:14px 24px; background:#fff;
        border-bottom:1px solid var(--line); position:sticky; top:0; z-index:5; }}
  .tab {{ display:flex; align-items:center; gap:8px; border:1px solid var(--line); background:#fff;
         border-radius:10px; padding:7px 12px; font-size:14px; cursor:pointer; color:var(--ink); }}
  .tab.on {{ border-color:var(--ink); box-shadow:0 1px 0 var(--ink); }}
  .kind {{ font-size:11px; font-weight:700; padding:2px 7px; border-radius:6px; color:#fff; }}
  .kind.rest {{ background:var(--rest); }} .kind.graphql {{ background:var(--gql); }}
  .kind.ws {{ background:var(--ws); }} .kind.grpc {{ background:#7c3aed; }}
  .dir {{ font-size:12px; font-weight:600; white-space:nowrap; }}
  .dir.sent {{ color:var(--rest); }} .dir.received {{ color:var(--ws); }}
  .cnt {{ font-size:12px; color:var(--muted); }}
  .panel {{ display:none; max-width:1120px; margin:0 auto; padding:8px 12px 48px; }}
  .panel.on {{ display:block; }}
  .swagger-ui .topbar {{ display:none; }}
  .gql h2 {{ font-size:20px; margin:22px 0 4px; word-break:break-all; }}
  .gql h3 {{ font-size:16px; margin:26px 0 8px; }}
  .muted {{ color:var(--muted); font-size:14px; line-height:1.5; margin:4px 0; }}
  .pill {{ font-size:12px; background:#fce7f3; color:var(--gql); padding:2px 8px; border-radius:999px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border:1px solid var(--line);
          border-radius:10px; overflow:hidden; font-size:14px; }}
  th, td {{ text-align:left; padding:9px 12px; border-bottom:1px solid var(--line); vertical-align:top; }}
  th {{ background:#f8fafc; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }}
  td code {{ font-size:13px; }} .hash {{ color:var(--muted); }}
  details summary {{ cursor:pointer; color:var(--rest); font-size:13px; }}
  pre {{ background:#0f172a; color:#e2e8f0; padding:14px; border-radius:10px; overflow:auto;
        font-size:12.5px; line-height:1.5; max-height:520px; }}
  pre.sdl {{ max-height:none; }}
  .empty {{ color:var(--muted); }}
</style></head><body>
<header class="hero">
  <h1>{_esc(site)} — reconstructed API</h1>
  <p>Documentation generated by <b>Endpoint Atlas</b> on {date.today().isoformat()} from traffic recorded in the browser. Nothing comes from official documentation: everything was derived from what the browser exchanged with the server.</p>
  <div class="chips">{chips}</div>
</header>
<nav>{nav}</nav>
{''.join(panels)}
<script src="assets/swagger-ui-bundle.js"></script>
<script>
  const specs = {_script_json(rest_specs)};
  const loaded = {{}};
  function show(id) {{
    document.querySelectorAll('.tab').forEach(t => t.classList.toggle('on', t.dataset.tab === id));
    document.querySelectorAll('.panel').forEach(p => p.classList.toggle('on', p.id === id));
    if (specs[id] && !loaded[id] && window.SwaggerUIBundle) {{
      loaded[id] = true;
      SwaggerUIBundle({{ spec: specs[id], dom_id: '#sw-' + id, docExpansion: 'list',
                         defaultModelsExpandDepth: 0, defaultModelExpandDepth: 3 }});
    }}
  }}
  document.querySelectorAll('.tab').forEach(t => t.addEventListener('click', () => show(t.dataset.tab)));
  const first = document.querySelector('.tab');
  if (first) show(first.dataset.tab);
</script>
</body></html>"""
