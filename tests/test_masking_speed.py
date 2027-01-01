"""The fast secret search finds exactly what the plain one did, and media bodies are dropped, never leaked."""
import base64
import json
import random
import re

from core.har import MASK, _trie_pattern, load_capture
from tests.fixtures.builders import entry, har


def _plain(words):
    return re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)))


def test_trie_matches_exactly_like_the_plain_alternation():
    rnd = random.Random(7)
    for _ in range(300):
        words = {"".join(rnd.choices("ab.+\\é\n", k=rnd.randint(1, 6))) for _ in range(rnd.randint(1, 25))}
        text = "".join(rnd.choices("ab.+\\é\nz", k=400))
        fast = re.compile(_trie_pattern(list(words)))
        assert fast.sub(MASK, text) == _plain(words).sub(MASK, text)
        assert [m.span() for m in fast.finditer(text)] == [m.span() for m in _plain(words).finditer(text)]


def test_the_longest_secret_wins_and_long_ones_compile():
    rx = re.compile(_trie_pattern(["tok_1", "tok_1234", "tok_12", "x" * 5000, "x" * 4999 + "y"]))
    assert rx.sub(MASK, "a tok_1234 tok_12 tok_19 " + "x" * 5000) == f"a {MASK} {MASK} {MASK}9 {MASK}"


def _load(tmp_path, entries):
    p = tmp_path / "a.har"
    p.write_text(json.dumps(har(entries)))
    return load_capture(str(p))[0]


def test_media_is_dropped_and_secrets_in_scripts_are_still_masked(tmp_path):
    token = "tok_ABC123456789xyz"
    img, js, api = _load(tmp_path, [
        _body("https://x.com/a.png", "image/png", "PNG " + token, b64=True),
        _body("https://x.com/a.js", "application/javascript", f"var t='{token}'"),
        entry("https://x.com/api", req_headers={"Authorization": "Bearer " + token}, resp_body={"echo": token})])
    assert img["response"]["content"]["text"] == ""
    assert js["response"]["content"]["text"] == f"var t='{MASK}'"
    assert token not in json.dumps([img, js, api])


def test_json_sent_with_an_image_type_is_kept(tmp_path):
    e, = _load(tmp_path, [_body("https://x.com/pixel", "image/gif", '{"price": 3}')])
    assert json.loads(e["response"]["content"]["text"]) == {"price": 3}


def _body(url, mime, text, b64=False):
    e = entry(url)
    e["response"]["content"] = {"mimeType": mime, "text": base64.b64encode(text.encode()).decode() if b64 else text}
    if b64:
        e["response"]["content"]["encoding"] = "base64"
    return e
