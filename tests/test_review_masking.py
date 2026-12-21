"""Regression tests for review finding R01 (credentials surviving masking). All values are synthetic."""
import base64
import json
from urllib.parse import quote

from core.har import MASK, collect_secrets, load_masked, mask_entry, mask_json, scrub
from tests.fixtures.builders import entry, har


def _form_entry(params, text="username=demo&password=sample123"):
    e = entry("https://a.example/login", "POST", resp_body={})
    e["request"]["postData"] = {"mimeType": "application/x-www-form-urlencoded", "params": params, "text": text}
    return e


def _load(tmp_path, entries):
    p = tmp_path / "r01.har"
    p.write_text(json.dumps(har(entries)))
    return load_masked(str(p))


# 1. forms ---------------------------------------------------------------

def test_form_with_empty_params_is_masked():
    out = json.dumps(mask_entry(_form_entry([])))
    assert "sample123" not in out
    assert "username=demo" in out  # non-secret fields stay


def test_form_with_populated_params_masks_text_too():
    e = _form_entry([{"name": "username", "value": "demo"}, {"name": "password", "value": "sample123"}])
    assert "sample123" not in json.dumps(mask_entry(e))


def test_form_without_params_key_is_masked():
    e = _form_entry([])
    del e["request"]["postData"]["params"]
    assert "sample123" not in json.dumps(mask_entry(e))


def test_form_secret_is_scrubbed_from_other_entries(tmp_path):
    echo = entry("https://a.example/debug", resp_body={"lastInput": "sample123"})
    assert "sample123" in collect_secrets([_form_entry([])])
    assert "sample123" not in json.dumps(_load(tmp_path, [_form_entry([]), echo]))


# 2. sensitive containers ----------------------------------------------------

def test_sensitive_list_container_is_masked_and_collected():
    data = {"tokens": ["abcXYZ1", "defUVW2"], "auth": {"value": "xQwErTyAsD"}, "name": "ok"}
    assert mask_json(data) == {"tokens": [MASK, MASK], "auth": {"value": MASK}, "name": "ok"}
    s = collect_secrets([entry("https://a.example/x", resp_body=data)])
    assert {"abcXYZ1", "defUVW2", "xQwErTyAsD"} <= s


def test_sensitive_container_echo_is_scrubbed(tmp_path):
    a = entry("https://a.example/x", resp_body={"tokens": ["kQzRtYwPbN"]})
    b = entry("https://a.example/y", resp_body={"note": "token kQzRtYwPbN"})
    assert "kQzRtYwPbN" not in json.dumps(_load(tmp_path, [a, b]))


# 3. known (alphabetic) secrets -------------------------------------------

def test_alphabetic_bearer_token_echo_is_scrubbed(tmp_path):
    a = entry("https://a.example/api", req_headers={"Authorization": "Bearer AbcdefGhijkLmnop"}, resp_body={})
    b = entry("https://a.example/echo", resp_body={"seen": "AbcdefGhijkLmnop"})
    assert "AbcdefGhijkLmnop" not in json.dumps(_load(tmp_path, [a, b]))


def test_alphabetic_cookie_and_query_secret_are_known():
    e = entry("https://a.example/x?session=PqRsTuVwXy", cookies={"sid": "ZyXwVuTsRq"}, resp_body={})
    s = collect_secrets([e])
    assert {"PqRsTuVwXy", "ZyXwVuTsRq"} <= s


def test_guards_still_hold():
    e = entry("https://gql.x.tv/gql", "POST", req_headers={"Authorization": "OAuth undefined", "X-Api-Key": "null"},
              req_body={"query": "{a}"},
              resp_body={"cookieDomain": "assets.twitch.tv", "sessionUrl": "https://a.b/c", "token": "abc",
                         "tokenType": "Bearer", "authStatus": "required", "passwordFlag": True,
                         "csrfToken": "false", "sessionTimeout": 3600})
    s = collect_secrets([e])
    assert not {"undefined", "OAuth undefined", "null", "assets.twitch.tv", "https://a.b/c", "abc",
                "Bearer", "required", "True", "false", "3600"} & s


# 4. encoded representations ----------------------------------------------

def test_url_encoded_and_base64_echoes_are_scrubbed(tmp_path):
    tok = "Ab+cd/EF=gh12xyz"
    a = entry("https://a.example/api", req_headers={"X-Api-Key": tok}, resp_body={})
    b64 = base64.b64encode(tok.encode()).decode()
    b = entry(f"https://a.example/ad?k={quote(tok, safe='')}", resp_body={"blob": b64, "esc": quote(tok)})
    out = json.dumps(_load(tmp_path, [a, b]))
    assert quote(tok, safe="") not in out and b64 not in out and quote(tok) not in out


def test_base64_text_response_echo_is_scrubbed(tmp_path):
    a = entry("https://a.example/api", req_headers={"Authorization": "Bearer AbcdefGhijkLmnop"}, resp_body={})
    b = entry("https://a.example/page", resp_body="<p>AbcdefGhijkLmnop</p>", resp_mime="text/html", b64=True)
    out = json.dumps(_load(tmp_path, [a, b]))
    assert base64.b64encode(b"<p>AbcdefGhijkLmnop</p>").decode() not in out
    assert "AbcdefGhijkLmnop" not in out


def test_scrub_masks_url_encoded_variant():
    assert scrub({"u": "x?a=" + quote("p@ss w0rd!", safe="")}, {"p@ss w0rd!"}) == {"u": "x?a=" + MASK}


def test_json_query_param_values_are_masked_in_urls():
    """GraphQL GET ?variables={"password": …} must not keep the password in the stored URL."""
    from urllib.parse import unquote
    from core.har import _mask_url
    url = _mask_url('https://a.com/gql?query=q&variables=%7B%22password%22%3A%22hunter22%22%2C%22n%22%3A1%7D')
    assert "hunter22" not in unquote(url) and '"n":1' in unquote(url)
    assert _mask_url("https://a.com/s?q=%5Bnot+json") == "https://a.com/s?q=%5Bnot+json"
