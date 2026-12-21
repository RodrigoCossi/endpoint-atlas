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
    # wrong mimeType, but the body is JSON
    assert is_json_entry(entry("https://a.com/x", resp_body={"a": 1}, resp_mime="text/plain"))
    assert not is_json_entry(entry("https://a.com/", resp_body="<html></html>", resp_mime="text/html"))
    # HTML that starts with "[" must not be taken as JSON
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
    assert h["Cookie"] == h["csrf-token"] == MASK
    assert h["Authorization"] == "Bearer ***"  # the scheme stays, the token does not
    assert h["X-Custom"] == "keep"
    assert m["response"]["headers"][0]["value"] == MASK
    assert m["request"]["cookies"][0]["value"] == MASK
    assert "abc123" not in m["request"]["url"] and "page=2" in m["request"]["url"]
    q = {x["name"]: x["value"] for x in m["request"]["queryString"]}
    assert q == {"access_token": MASK, "page": "2"}
    assert json.loads(m["response"]["content"]["text"])["user"] == {"id": 1, "sessionToken": MASK}
    # original untouched
    assert e["request"]["headers"][0]["value"] == "s=1"


def test_integrity_header_is_sensitive():
    from core.har import is_sensitive_name
    assert is_sensitive_name("Client-Integrity") and not is_sensitive_name("Client-Id")
    assert is_sensitive_name("X-Device-Id") and is_sensitive_name("targetDeviceID")
    assert is_sensitive_name("Client-Session-Id")


def test_mask_json_keeps_structure_of_sensitive_containers():
    # everything under a sensitive key is masked (review R01)...
    assert mask_json({"auth": {"user": "a"}, "token": "x"}) == {"auth": {"user": MASK}, "token": MASK}
    # ...so look-alike names must not count: "author", "sessions", "tokenizer"
    from core.har import is_sensitive_name
    for name in ("author", "authorName", "sessions", "sessionCount", "tokenizer"):
        assert not is_sensitive_name(name), name
    for name in ("auth", "oauth_token", "Authorization", "session", "sessionId", "X-Session-Id", "sessionToken",
                 "client_session", "csrfToken", "access_token"):
        assert is_sensitive_name(name), name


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


def test_secret_reappearing_elsewhere_is_scrubbed(tmp_path):
    dev = "16464bfb88454d878531"
    entries = [
        entry("https://gql.x.tv/gql", "POST", req_headers={"X-Device-Id": dev, "Authorization": "OAuth tok123456789"},
              req_body={"query": "{a}"},
              resp_body={"identityURL": f"https://ads.example/iu?cs={dev}&cu=1", "note": "tok123456789 here"}),
        entry("https://x.tv/other", resp_body={"msg": f"device {dev}", "lang": "en"}),
    ]
    p = tmp_path / "s.har"
    p.write_text(json.dumps(har(entries)))
    text = json.dumps(load_masked(str(p)))
    assert dev not in text and "tok123456789" not in text
    from core.har import response_json
    other = load_masked(str(p))[1]
    assert response_json(other) == {"msg": "device ***", "lang": "en"}  # the rest stays untouched


def test_set_cookie_attributes_are_not_secrets():
    from core.har import collect_secrets
    e = entry("https://www.x.tv/", resp_body={},
              resp_headers={"Set-Cookie": "sid=abcdefgh12345; Domain=.www.x.tv; Path=/; Expires=Thu, 01 Jan 2027 00:00:00 GMT"})
    s = collect_secrets([e])
    assert "abcdefgh12345" in s and ".www.x.tv" not in s
    # standalone attributes never become secrets (only the whole header, which is replaced as a whole)
    assert not any(x.startswith(("Thu", "01 Jan", "/")) for x in s)


def test_hosts_and_words_are_not_secrets():
    from core.har import collect_secrets
    e = entry("https://gql.x.tv/gql", "POST", req_headers={"Authorization": "OAuth undefined"},
              req_body={"query": "{a}"}, resp_body={"cookieDomain": "assets.x.tv", "sessionUrl": "https://a.b/c1",
                                                    "authToken": "a1b2c3d4e5"})
    s = collect_secrets([e])
    assert "a1b2c3d4e5" in s
    assert not {"undefined", "OAuth undefined", "assets.x.tv", "https://a.b/c1"} & s
