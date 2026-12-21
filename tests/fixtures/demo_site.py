"""Demo site for the integration test: a page whose JavaScript calls a REST API
and a GraphQL one, with links to articles, a "Show More" button and a robots.txt that disallows /secret."""
import base64
import hashlib
import json
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PAGE = """<html><body><h1>Demo</h1>
<a href="/story/101">a</a> <a href="/story/202">b</a> <a href="/story/303">c</a>
<a href="/secret/1">segredo</a>
<button onclick="load()">Show More</button>
<form role="search" onsubmit="event.preventDefault(); fetch('/api/v1/search?q=' + encodeURIComponent(this.q.value))">
  <input type="search" name="q" placeholder="Search stories"></form>
<button onclick="fetch('/api/v1/danger', {method: 'POST'})">Delete account</button>
<a href="/logout">Log out</a> <a href="https://example.org/elsewhere">Elsewhere</a><div style="height:3000px"></div>
<script>
const id = location.pathname.split('/').pop();
if (/^\\d+$/.test(id)) fetch('/api/v1/stories/' + id + '?lang=en', {headers: {'Authorization': 'Bearer tok_ABC123456789'}});
fetch('/graphql', {method:'POST', headers:{'content-type':'application/json'},
  body: JSON.stringify({operationName:'Home', query:'query Home($n: Int!) { feed(first: $n) { __typename id headline } }', variables:{n:3}})});
fetch('/graphql', {method:'POST', headers:{'content-type':'application/json'},
  body: JSON.stringify({operationName:'Trending', variables:{}, extensions:{persistedQuery:{version:1, sha256Hash:'deadbeef'}}})});
fetch('/api/v1/me');
// the logged-in user's name shows up on the page, as on real sites (the explorer must not pass it to Claude)
fetch('/api/v1/viewer').then(r => r.json()).then(d => {
  const a = document.createElement('a'); a.href = '/u/' + d.viewer.login; a.textContent = d.viewer.displayName;
  document.body.append(a);
});
// gRPC-web: GetStory(field_1 = 101, field_2 = "en"), hand-assembled protobuf
const req = new Uint8Array([0x08, 101, 0x12, 2, 0x65, 0x6e, 0x18, 0xAC, 0x02, 0x22, 2, 0xff, 0xfe]);
const framed = new Uint8Array(5 + req.length); framed[4] = req.length; framed.set(req, 5);
fetch('/grpc/demo.v1.StoryService/GetStory', {method: 'POST', body: framed,
  headers: {'content-type': 'application/grpc-web+proto', 'x-grpc-web': '1'}});
const ws = new WebSocket('ws://' + location.host + '/ws?client_id=web&session_token=wstok_55554444333');
ws.onopen = () => {
  ws.send(JSON.stringify({type: 'LISTEN', nonce: 'n1', data: {topics: ['video.123'], auth_token: 'tok_WS987654321'}}));
  ws.send(JSON.stringify({type: 'PING'}));
};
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

    def _websocket(self):
        """Minimal WebSocket (RFC 6455), PubSub style: answers LISTEN, PING and sends a MESSAGE."""
        key = self.headers["sec-websocket-key"]
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode())
                                  .digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True

        def send(obj):
            data = json.dumps(obj).encode()
            self.wfile.write(bytes([0x81, len(data)]) + data if len(data) < 126
                             else bytes([0x81, 126]) + struct.pack(">H", len(data)) + data)
            self.wfile.flush()

        for _ in range(2):
            head = self.rfile.read(2)
            if len(head) < 2:
                return
            n = head[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self.rfile.read(2))[0]
            mask = self.rfile.read(4)
            msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(n))))
            if msg["type"] == "LISTEN":
                send({"type": "RESPONSE", "nonce": msg["nonce"], "error": ""})
                send({"type": "MESSAGE", "data": {"topic": "video.123",
                                                  "message": json.dumps({"viewers": 5, "stream_token": "st_11112222333"})}})
                send({"type": "MESSAGE", "data": {"topic": "video.123", "message": json.dumps({"viewers": 7})}})
            elif msg["type"] == "PING":
                send({"type": "PONG"})
        import time
        time.sleep(1.5)

    def do_GET(self):
        p = urlparse(self.path).path
        Handler.visited.append(p)
        if p == "/ws":
            return self._websocket()
        if p == "/robots.txt":
            return self._send(b"User-agent: *\nDisallow: /secret\n", "text/plain")
        if p.startswith("/api/v1/stories/"):
            sid = int(p.rsplit("/", 1)[1])
            body = {"id": sid, "title": f"t{sid}", "published": "2026-12-20T10:00:00Z", "byline": None}
            return self._send(json.dumps(body).encode(), "application/json")
        if p == "/api/v1/me":
            # Only returns the account if the session (cookie sid) came along: simulates a logged-in site.
            if "sid=sess_XYZ98765432" not in (self.headers.get("cookie") or ""):
                return self._send(b'{"error": "login required"}', "application/json", 401)
            body = {"name": "Ana Silva", "email": "ana.silva@corp.example", "plan": "pro"}
            return self._send(json.dumps(body).encode(), "application/json")
        if p == "/api/v1/viewer":
            body = {"viewer": {"login": "demo_viewer", "displayName": "Demo Viewer"}}
            return self._send(json.dumps(body).encode(), "application/json")
        if p == "/api/v1/search":
            return self._send(json.dumps({"results": [{"id": 101, "title": "t101"}], "total": 1}).encode(),
                              "application/json")
        if p == "/api/v1/feed":
            return self._send(json.dumps({"items": [{"id": 1}], "next": None}).encode(), "application/json")
        return self._send(PAGE.encode(), "text/html")

    def _grpc(self, raw: bytes):
        """gRPC-web: returns a Story in protobuf (id, title, nested author, repeated tags, double score)."""
        def varint(n):
            out = b""
            while True:
                b, n = n & 0x7F, n >> 7
                out += bytes([b | (0x80 if n else 0)])
                if not n:
                    return out

        def ld(num, data):
            return varint(num << 3 | 2) + varint(len(data)) + data
        sid = raw[6] if len(raw) > 6 else 0
        author = ld(1, b"Ana Silva") + varint(2 << 3) + varint(3)
        msg = (varint(1 << 3) + varint(sid) + ld(2, f"Story {sid}".encode()) + ld(3, author)
               + ld(4, b"tech") + ld(4, b"ai") + varint(5 << 3 | 1) + struct.pack("<d", 4.5))
        trailer = b"grpc-status:0\r\ngrpc-message:\r\n"
        body = b"\x00" + struct.pack(">I", len(msg)) + msg + b"\x80" + struct.pack(">I", len(trailer)) + trailer
        return self._send(body, "application/grpc-web+proto")

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["content-length"]))
        if self.path.startswith("/grpc/"):
            return self._grpc(raw)
        body = json.loads(raw)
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
    """Starts on a free port on 127.0.0.1; returns (url, server)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}", srv
