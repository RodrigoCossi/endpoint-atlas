"""Site de demonstração para o teste de integração: uma página cujo JavaScript chama uma API REST
e uma GraphQL, com links para matérias, um botão "Show More" e um robots.txt que proíbe /secret."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PAGE = """<html><body><h1>Demo</h1>
<a href="/story/101">a</a> <a href="/story/202">b</a> <a href="/story/303">c</a>
<a href="/secret/1">segredo</a>
<button onclick="load()">Show More</button><div style="height:3000px"></div>
<script>
const id = location.pathname.split('/').pop();
if (/^\\d+$/.test(id)) fetch('/api/v1/stories/' + id + '?lang=en', {headers: {'Authorization': 'Bearer tok_ABC123456789'}});
fetch('/graphql', {method:'POST', headers:{'content-type':'application/json'},
  body: JSON.stringify({operationName:'Home', query:'query Home($n: Int!) { feed(first: $n) { __typename id headline } }', variables:{n:3}})});
fetch('/graphql', {method:'POST', headers:{'content-type':'application/json'},
  body: JSON.stringify({operationName:'Trending', variables:{}, extensions:{persistedQuery:{version:1, sha256Hash:'deadbeef'}}})});
fetch('/api/v1/me');
function load(){ fetch('/api/v1/feed?page=2&lang=en'); }
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    visited: list = []

    def _send(self, body: bytes, ctype: str, status: int = 200):
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path).path
        Handler.visited.append(p)
        if p == "/robots.txt":
            return self._send(b"User-agent: *\nDisallow: /secret\n", "text/plain")
        if p.startswith("/api/v1/stories/"):
            sid = int(p.rsplit("/", 1)[1])
            body = {"id": sid, "title": f"t{sid}", "published": "2026-12-20T10:00:00Z", "byline": None}
            return self._send(json.dumps(body).encode(), "application/json")
        if p == "/api/v1/me":
            # Só responde com a conta se a sessão (cookie sid) veio junto: simula um site logado.
            if "sid=sess_XYZ98765432" not in (self.headers.get("cookie") or ""):
                return self._send(b'{"error": "login required"}', "application/json", 401)
            body = {"name": "Ana Silva", "email": "ana.silva@corp.example", "plan": "pro"}
            return self._send(json.dumps(body).encode(), "application/json")
        if p == "/api/v1/feed":
            return self._send(json.dumps({"items": [{"id": 1}], "next": None}).encode(), "application/json")
        return self._send(PAGE.encode(), "text/html")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "__schema" in (body.get("query") or ""):
            return self._send(json.dumps({"errors": [{"message": "introspection disabled"}]}).encode(),
                              "application/json")
        if body.get("operationName") == "Trending":
            data = {"trending": [{"__typename": "Story", "id": "9", "views": 42}]}
        else:
            data = {"feed": [{"__typename": "Story", "id": "1", "headline": "h"}]}
        return self._send(json.dumps({"data": data}).encode(), "application/json")

    def log_message(self, *a):
        pass


def serve():
    """Sobe numa porta livre em 127.0.0.1; devolve (url, server)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}", srv
