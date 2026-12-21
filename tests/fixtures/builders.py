"""Builders for synthetic HAR entries (nothing here came from a real capture)."""
import base64
import json
from urllib.parse import parse_qsl, urlparse


def entry(url, method="GET", status=200, req_body=None, resp_body=None, resp_mime="application/json",
          req_headers=None, resp_headers=None, b64=False, cookies=None):
    u = urlparse(url)
    req = {
        "method": method,
        "url": url,
        "headers": [{"name": k, "value": v} for k, v in (req_headers or {}).items()],
        "queryString": [{"name": k, "value": v} for k, v in parse_qsl(u.query, keep_blank_values=True)],
        "cookies": [{"name": k, "value": v} for k, v in (cookies or {}).items()],
    }
    if req_body is not None:
        req["postData"] = {"mimeType": "application/json",
                           "text": req_body if isinstance(req_body, str) else json.dumps(req_body)}
    text = None
    if resp_body is not None:
        text = resp_body if isinstance(resp_body, str) else json.dumps(resp_body)
    content = {"mimeType": resp_mime, "size": len(text or "")}
    if text is not None:
        if b64:
            content["text"] = base64.b64encode(text.encode()).decode()
            content["encoding"] = "base64"
        else:
            content["text"] = text
    return {
        "request": req,
        "response": {"status": status, "headers": [{"name": k, "value": v} for k, v in (resp_headers or {}).items()],
                     "cookies": [], "content": content},
    }


def har(entries):
    return {"log": {"version": "1.2", "creator": {"name": "test"}, "entries": entries}}
