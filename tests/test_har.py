import json

from core.har import (
    MASK,
    is_json_entry,
    load_masked,
    mask_entry,
    mask_json,
    response_json,
)
from core.plugin import Plugin, dispatch
from tests.fixtures.builders import entry, har


def test_json_detection_by_mime_and_by_content():
    assert is_json_entry(entry("https://a.com/x", resp_body={"a": 1}))
    # mimeType errado, mas o corpo é JSON
    assert is_json_entry(entry("https://a.com/x", resp_body={"a": 1}, resp_mime="text/plain"))
    assert not is_json_entry(entry("https://a.com/", resp_body="<html></html>", resp_mime="text/html"))
    # HTML que começa com "[" não pode virar JSON
    assert not is_json_entry(entry("https://a.com/", resp_body="[1]", resp_mime="text/html"))


def test_base64_body_is_decoded():
    e = entry("https://a.com/x", resp_body={"ok": True}, b64=True)
    assert response_json(e) == {"ok": True}


def test_mask_headers_cookies_and_query():
    e = entry(
        "https://a.com/x?access_token=abc123&page=2",
        req_headers={"Cookie": "s=1", "Authorization": "Bearer xyz", "csrf-token": "t",
                     "X-Custom": "keep"},
        resp_headers={"Set-Cookie": "s=2"},
        cookies={"nyt-s": "secret"},
        resp_body={"user": {"id": 1, "sessionToken": "zzz"}},
    )
    m = mask_entry(e)
    h = {x["name"]: x["value"] for x in m["request"]["headers"]}
    assert h["Cookie"] == h["Authorization"] == h["csrf-token"] == MASK
    assert h["X-Custom"] == "keep"
    assert m["response"]["headers"][0]["value"] == MASK
    assert m["request"]["cookies"][0]["value"] == MASK
    assert "abc123" not in m["request"]["url"] and "page=2" in m["request"]["url"]
    q = {x["name"]: x["value"] for x in m["request"]["queryString"]}
    assert q == {"access_token": MASK, "page": "2"}
    assert json.loads(m["response"]["content"]["text"])["user"] == {"id": 1, "sessionToken": MASK}
    # original intacto
    assert e["request"]["headers"][0]["value"] == "s=1"


def test_mask_json_keeps_structure_of_sensitive_containers():
    assert mask_json({"auth": {"user": "a"}, "token": "x"}) == {"auth": {"user": "a"}, "token": MASK}


def test_mask_post_body(tmp_path):
    p = tmp_path / "a.har"
    p.write_text(json.dumps(har([entry("https://a.com/login", "POST",
                                       req_body={"user": "u", "password": "hunter2"}, resp_body={})])))
    (e,) = load_masked(str(p))
    assert "hunter2" not in json.dumps(e)


class _Claim(Plugin):
    def __init__(self, name, prio, pred):
        super().__init__()
        self.name, self.priority, self.pred, self.got = name, prio, pred, None

    def detect(self, entry):
        return self.pred(entry)

    def ingest(self, entries):
        self.got = entries

    def emit(self, out_dir):
        return []


def test_dispatch_priority_and_json_prefilter():
    a = entry("https://a.com/graphql", "POST", req_body={"query": "{a}"}, resp_body={"data": {}})
    b = entry("https://a.com/api/x", resp_body={"x": 1})
    c = entry("https://a.com/", resp_body="<html>", resp_mime="text/html")
    specific = _Claim("specific", 10, lambda e: "graphql" in e["request"]["url"])
    generic = _Claim("generic", 100, lambda e: True)
    dispatch([a, b, c], [generic, specific])
    assert specific.got == [a]
    assert generic.got == [b]
