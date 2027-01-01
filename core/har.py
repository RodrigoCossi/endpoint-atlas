"""HAR reading, JSON filtering and secret masking.

The rest of Endpoint Atlas reads traffic through here. Nothing that goes through `mask_entry` leaves this module
with a cookie or token in clear text.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlparse

MASK = "***"

# Headers whose value must never appear in generated output or be sent to the LLM.
SENSITIVE_HEADERS = {
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "csrf-token",
    "x-csrf-token",
    "x-xsrf-token",
    "xsrf-token",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-access-token",
    "x-session-id",
    "x-amz-security-token",
}

# Field/param/header names that look like secrets (token, session, key...).
SENSITIVE_NAME_RE = re.compile(
    # "auth" but not "author"; "session"/"session_id" but not "sessions" or "sessionCount"; "token" but not
    # "tokenizer": since everything under a sensitive key is masked, a false match erases a whole subtree.
    r"(token(?!iz)|secret|pass(?:w|code|phrase)|session(?:[-_]?(?:id|token|key|data))?$|sess_id|sid$|^sid|"
    r"auth(?!or)|api[-_]?key|apikey|csrf|xsrf|signature|"
    r"^sig$|bearer|cookie|credential|private[-_]?key|integrity|device[-_]?id|client[-_]?session)",
    re.I,
)


def is_sensitive_name(name: str) -> bool:
    n = name.lower()
    return n in SENSITIVE_HEADERS or bool(SENSITIVE_NAME_RE.search(n))


# ---------------------------------------------------------------- reading


def load_entries(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)["log"]["entries"]


def _content_text(content: dict | None) -> str | None:
    if not content:
        return None
    text = content.get("text")
    if text is None:
        return None
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text).decode("utf-8", errors="replace")
        except Exception:
            return None
    return text


def _try_json(text: str | None) -> Any:
    if not text:
        return None
    t = text.lstrip()
    if not t or t[0] not in "{[":
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def mime(entry: dict, side: str = "response") -> str:
    if side == "response":
        return (entry["response"].get("content") or {}).get("mimeType", "") or ""
    return (entry["request"].get("postData") or {}).get("mimeType", "") or ""


def request_text(entry: dict) -> str | None:
    pd = entry["request"].get("postData") or {}
    return pd.get("text")


def request_json(entry: dict) -> Any:
    return _try_json(request_text(entry))


def response_json(entry: dict) -> Any:
    return _try_json(_content_text(entry["response"].get("content")))


def request_form(entry: dict) -> dict[str, str] | None:
    """application/x-www-form-urlencoded body as a dict (None if it is not a form)."""
    pd = entry["request"].get("postData") or {}
    if "x-www-form-urlencoded" not in (pd.get("mimeType") or "").lower():
        return None
    if pd.get("params"):
        return {p["name"]: p.get("value", "") for p in pd["params"]}
    return dict(parse_qsl(pd.get("text") or "", keep_blank_values=True))


def mask_header_value(name: str, value: str) -> str:
    """`Authorization: Bearer xyz` becomes `Bearer ***`: the scheme documents the auth, the token does not."""
    if name.lower() in ("authorization", "proxy-authorization") and " " in value.strip():
        return value.strip().split(" ", 1)[0] + " " + MASK
    return MASK


def is_json_entry(entry: dict) -> bool:
    """JSON response (by mimeType or by content), or a request with a JSON body."""
    m = mime(entry).lower()
    if "json" in m:
        return True
    if response_json(entry) is not None and "html" not in m and "javascript" not in m:
        return True
    return "json" in mime(entry, "request").lower()


def url_parts(entry: dict):
    return urlparse(entry["request"]["url"])


def query_params(entry: dict) -> list[tuple[str, str]]:
    qs = entry["request"].get("queryString")
    if qs is not None:
        return [(q["name"], q.get("value", "")) for q in qs]
    return parse_qsl(url_parts(entry).query, keep_blank_values=True)


def header_map(headers: list[dict]) -> dict[str, str]:
    """Headers as a lowercase dict; HTTP/2 pseudo-headers (`:path`) are left out."""
    out: dict[str, str] = {}
    for h in headers or []:
        name = h.get("name", "")
        if not name or name.startswith(":"):
            continue
        out[name.lower()] = h.get("value", "")
    return out


# ---------------------------------------------------------------- masking


def _mask_all(value: Any) -> Any:
    """Every scalar inside a container under a sensitive key becomes ***; keys and nesting stay."""
    if isinstance(value, dict):
        return {k: _mask_all(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_all(v) for v in value]
    return value if value is None else MASK


def mask_json(value: Any) -> Any:
    """Recursively masks values whose keys look like secrets, including everything nested under them
    (`{"tokens": [...]}`, `{"auth": {"value": ...}}`)."""
    if isinstance(value, dict):
        return {k: (_mask_all(v) if is_sensitive_name(k) else mask_json(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_json(v) for v in value]
    return value


def _mask_text_body(text: str | None) -> str | None:
    data = _try_json(text)
    if data is None:
        return text
    return json.dumps(mask_json(data), ensure_ascii=False)


def _mask_url(url: str) -> str:
    u = urlparse(url)
    if not u.query:
        return url
    pairs = parse_qsl(u.query, keep_blank_values=True)
    out, changed = [], False
    for k, v in pairs:
        if is_sensitive_name(k):
            out.append((k, MASK)); changed = True
            continue
        data = _try_json(v) if v[:1] in "{[" else None   # e.g. GraphQL GET ?variables={"password":…}
        if isinstance(data, (dict, list)):
            masked = mask_json(data)
            if masked != data:
                v, changed = json.dumps(masked, ensure_ascii=False, separators=(",", ":")), True
        out.append((k, v))
    if not changed:
        return url
    from urllib.parse import urlencode

    return u._replace(query=urlencode(out)).geturl()


def _is_form(pd: dict) -> bool:
    return "x-www-form-urlencoded" in (pd.get("mimeType") or "").lower()


def _form_pairs(pd: dict) -> list[tuple[str, str]]:
    """Every name=value of a form body: from `params` and from `text` (either may be empty or missing)."""
    pairs = [(p.get("name", ""), p.get("value", "")) for p in pd.get("params") or []]
    if isinstance(pd.get("text"), str) and pd.get("_encoding") != "base64":
        pairs += parse_qsl(pd["text"], keep_blank_values=True)
    return pairs


def mask_entry(entry: dict) -> dict:
    """Copy of the entry with cookies, tokens and the like replaced by `***`."""
    e = copy.deepcopy(entry)
    for side in ("request", "response"):
        part = e.get(side) or {}
        for h in part.get("headers") or []:
            if is_sensitive_name(h.get("name", "")):
                h["value"] = mask_header_value(h.get("name", ""), h.get("value", ""))
        for c in part.get("cookies") or []:
            c["value"] = MASK
    req = e["request"]
    req["url"] = _mask_url(req.get("url", ""))
    for q in req.get("queryString") or []:
        if is_sensitive_name(q.get("name", "")):
            q["value"] = MASK
    pd = req.get("postData")
    if pd:
        if "text" in pd:
            pd["text"] = _mask_text_body(pd["text"])
        for p in pd.get("params") or []:
            if is_sensitive_name(p.get("name", "")):
                p["value"] = MASK
        # Forms are normalized whatever `params` holds: the extension writes `params: []` next to the text.
        if _is_form(pd) and isinstance(pd.get("text"), str) and pd.get("_encoding") != "base64":
            pairs = parse_qsl(pd["text"], keep_blank_values=True)
            if any(is_sensitive_name(k) for k, _ in pairs):
                pd["text"] = urlencode([(k, MASK if is_sensitive_name(k) else v) for k, v in pairs])
    content = e["response"].get("content") or {}
    if content.get("text") is not None:
        text = _content_text(content)
        masked = _mask_text_body(text)
        if masked is text and content.get("encoding") == "base64":
            # Text bodies stored as base64 (HTML, JS...) are decoded so `scrub` can see echoed secrets.
            try:
                masked = base64.b64decode(content["text"]).decode("utf-8")
            except Exception:
                masked = text
        if masked is not text:
            content["text"] = masked
            content.pop("encoding", None)
    return e


# Guessed candidates (numbers under a sensitive name, plain words) must look like a real token:
# long and with a digit. Short values would cause false positives ("1", "true", "en") when scrubbing.
MIN_SECRET_LEN = 8
# Known secrets (the value of a sensitive header, cookie, query param, form or JSON field) only need this.
MIN_KNOWN_LEN = 6
_NOT_SECRETS = {"undefined", "null", "none", "nil", "nan", "true", "false"}


def _json_secrets(value: Any, out: set[str], inside: bool = False, deep: bool = False) -> None:
    """Values under sensitive names, including every scalar nested in a sensitive container.

    Strings go into `out` as known secrets; numbers are tagged as guessed (see `_GUESS`)."""
    if isinstance(value, dict):
        for k, v in value.items():
            _json_secrets(v, out, inside or (isinstance(k, str) and is_sensitive_name(k)), deep)
    elif isinstance(value, list):
        for v in value:
            _json_secrets(v, out, inside, deep)
    elif isinstance(value, str):
        inner = _nested_json(value) if deep else None
        if inner is not None:
            _json_secrets(inner, out, inside, deep)
        elif inside:
            out.add(_FIELD + value)
    elif inside and isinstance(value, (int, float)) and not isinstance(value, bool):
        out.add(_GUESS + str(value))


# Tags on collected values: _GUESS must pass the digit/length heuristic; _FIELD (a field/param named like
# a secret) is known unless it is plain words. Untagged values (sensitive headers, cookies) are known.
_GUESS = "\x00guess:"
_FIELD = "\x00field:"


def collect_secrets(entries: list[dict]) -> set[str]:
    """Every sensitive value seen in headers, cookies, query, forms and JSON fields of any entry.

    Second masking layer: the same value often reappears where the name does not give it away
    (e.g. the X-Device-Id inside an ad URL in a response).
    """
    found: set[str] = set()
    for e in entries:
        for side in ("request", "response"):
            part = e.get(side) or {}
            for h in part.get("headers") or []:
                name, val = h.get("name", ""), h.get("value", "")
                if not is_sensitive_name(name):
                    continue
                lname = name.lower()
                if lname == "cookie":
                    found.add(val)
                    for piece in val.split(";"):
                        found.add(piece.partition("=")[2].strip())
                elif lname == "set-cookie":
                    # Only the name=value pair; Path/Domain/Expires are attributes, not secrets
                    # (scrubbing ".twitch.tv" would break every URL).
                    for line in val.split("\n"):
                        found.add(line.split(";", 1)[0].partition("=")[2].strip())
                elif " " in val.strip():  # "Bearer xyz", "OAuth xyz": the token, not the scheme
                    found.add(val.strip().split(" ", 1)[1].strip())
                else:
                    found.add(val)
            for c in part.get("cookies") or []:
                found.add(c.get("value", ""))
        for k, v in query_params(e):
            if is_sensitive_name(k):
                found.add(_FIELD + v)
        pd = e["request"].get("postData") or {}
        if _is_form(pd):
            for k, v in _form_pairs(pd):
                if is_sensitive_name(k):
                    found.add(_FIELD + v)
        _json_secrets(request_json(e), found)
        _json_secrets(response_json(e), found)
    return _accept(found)


def _accept(found: set[str]) -> set[str]:
    out = set()
    for s in found:
        if s.startswith(_GUESS):
            s = s[len(_GUESS):]
            if _looks_secret(s):
                out.add(s)
        elif s.startswith(_FIELD):
            s = s[len(_FIELD):]
            if _is_known_secret(s, by_field=True):
                out.add(s)
        elif _is_known_secret(s):
            out.add(s)
    return out


_HOST_RE = re.compile(r"^\.?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_WORD_PART_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")


def _plain_words(s: str) -> bool:
    """`Bearer`, `required`, `SESSION_EXPIRED`, `accessToken`, `not logged in`: words, not a token.

    Each part (split on separators and camelCase humps) has ≥ 3 letters and a vowel. Random alphabetic
    tokens (`AbCdEfGh`, `kxqzvbnmpl`) fail that."""
    if not re.fullmatch(r"[A-Za-z]+(?:[ _.\-][A-Za-z]+)*", s):
        return False
    parts = _WORD_PART_RE.findall(s)
    return all(len(p) >= 3 and re.search(r"[aeiouyAEIOUY]", p) for p in parts)


def _not_a_value(s: str) -> bool:
    """Shared guards: too short, placeholders, domains, URLs and paths are never secrets."""
    t = s.strip()
    return (len(t) < MIN_KNOWN_LEN or t == MASK or t.lower() in _NOT_SECRETS
            or bool(_HOST_RE.match(t)) or t.startswith(("http://", "https://", "/")))


def _is_known_secret(s: str, by_field: bool = False) -> bool:
    """A value taken from a sensitive header/cookie/field: a secret even when purely alphabetic.

    Field values that are plain words (`tokenType: "Bearer"`, `authStatus: "required"`) are metadata,
    not credentials: they only count if they also pass the token heuristic."""
    if _not_a_value(s):
        return False
    return not (by_field and _plain_words(s)) or _looks_secret(s)


def _looks_secret(s: str) -> bool:
    """Heuristic for guessed candidates: long, contains a digit, and is not a domain, URL or path.

    Fields like `cookieDomain` or `Authorization: OAuth undefined` would yield "secrets" such as
    `assets.twitch.tv` and `undefined`, which would wipe out half the HAR.
    """
    if len(s) < MIN_SECRET_LEN or _not_a_value(s):
        return False
    return any(c.isdigit() for c in s)


def _variants(s: str) -> set[str]:
    """The secret plus its cheap re-encodings: JSON-escaped, URL-encoded and standalone base64."""
    out = {s, json.dumps(s, ensure_ascii=False)[1:-1], quote(s, safe=""), quote(s), quote_plus(s)}
    raw = s.encode()
    for b in (base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()):
        out.add(b)
        if len(b.rstrip("=")) >= MIN_KNOWN_LEN:
            out.add(b.rstrip("="))
    return out


def _trie_pattern(words: list[str]) -> str:
    """Regex matching exactly what `w1|w2|…` (longest first) matches, with shared prefixes factored out.

    A plain alternation of thousands of values is tried value by value at every character of the text;
    here each character rules out all but a few branches, which is what makes large captures usable."""
    words = sorted(set(words))
    if not words:
        return ""
    prefix = os.path.commonprefix([words[0], words[-1]])
    rest = [w[len(prefix):] for w in words]
    ends_here = rest[0] == ""
    branches: dict[str, list[str]] = {}
    for w in rest[ends_here:]:
        branches.setdefault(w[0], []).append(w)
    if not branches:
        return re.escape(prefix)
    inner = "|".join(_trie_pattern(ws) for ws in branches.values())
    return re.escape(prefix) + "(?:" + inner + ")" + ("?" if ends_here else "")


def _secret_re(secrets: set[str]) -> re.Pattern:
    key = frozenset(secrets)
    if _SECRET_RE_CACHE.get("key") != key:
        every = {v for s in secrets for v in _variants(s)}
        _SECRET_RE_CACHE.update(key=key, re=re.compile(_trie_pattern(list(every))))
    return _SECRET_RE_CACHE["re"]


_SECRET_RE_CACHE: dict = {}


def scrub(entry: Any, secrets: set[str]) -> Any:
    """Replaces every occurrence of a known secret with *** in any text of the entry.

    Walks the structure and replaces inside the already-decoded strings. (The old version replaced in
    the serialized JSON text and broke the JSON when the secret came right after a backslash,
    as in `\\u0026<secret>` — seen in a real Twitch recording.)
    """
    if not secrets:
        return entry
    rx = _secret_re(secrets)

    def walk(v):
        if isinstance(v, str):
            return rx.sub(MASK, v) if rx.search(v) else v
        if isinstance(v, dict):
            return {walk(k) if isinstance(k, str) else k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v
    return walk(entry)


# ---------------------------------------------------------------- account data (logged-in captures)

# Responses that describe the logged-in user: by URL (/me, /whoami...) or by the JSON container
# (Twitch: data.currentUser). Inside them, fields with names, logins, e-mails and phones are
# "account values": they are masked wherever they reappear, like secrets.
ACCOUNT_URL_RE = re.compile(
    r"/(me|whoami|self|current[_-]?user|my[_-]?account|account|userinfo|viewer|session)(/|\.json)?$", re.I)
ACCOUNT_CONTAINER_RE = re.compile(
    r"^(me|viewer|self|whoami|current_?user|my_?account|logged_?in_?user|session_?user|authenticated_?user)$",
    re.I)
ACCOUNT_KEY_RE = re.compile(
    r"login|user_?name|screen_?name|display_?name|full_?name|first_?name|last_?name|given_?name|"
    r"family_?name|^name$|e_?mail|phone|mobile|handle|nick", re.I)
MIN_ACCOUNT_LEN = 3


def account_values(value: Any, inside: bool = False, out: set[str] | None = None) -> set[str]:
    """Names, logins, e-mails and phones of the logged-in user found in a JSON value."""
    out = set() if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            here = inside or bool(isinstance(k, str) and ACCOUNT_CONTAINER_RE.match(k))
            if here and isinstance(v, str) and isinstance(k, str) and ACCOUNT_KEY_RE.search(k):
                v = v.strip()
                if len(v) >= MIN_ACCOUNT_LEN and v != MASK and not v.startswith(("http://", "https://", "/")):
                    out.add(v)
            elif isinstance(v, (dict, list)):
                account_values(v, here, out)
    elif isinstance(value, list):
        for v in value:
            account_values(v, inside, out)
    return out


def account_values_from_response(url: str, text: str | None) -> set[str]:
    data = _try_json(text)
    if data is None:
        return set()
    return account_values(data, inside=bool(ACCOUNT_URL_RE.search(urlparse(url).path)))


def collect_account_values(entries: list[dict]) -> set[str]:
    found: set[str] = set()
    for e in entries:
        found |= account_values_from_response(e["request"]["url"], _content_text(e["response"].get("content")))
    return found


def account_re(values: set[str]) -> re.Pattern | None:
    """Whole-word, case-insensitive match of the account values (longest first)."""
    vals = sorted({v for v in values if len(v) >= MIN_ACCOUNT_LEN}, key=len, reverse=True)
    if not vals:
        return None
    return re.compile(r"(?<![\w@.])(?:" + "|".join(re.escape(v) for v in vals) + r")(?![\w@])", re.I)


def scrub_values(value: Any, rx: re.Pattern | None, repl: str = MASK) -> Any:
    """Replaces account values inside strings only (keys are left alone: they are structure)."""
    if rx is None:
        return value
    if isinstance(value, str):
        return rx.sub(repl, value)
    if isinstance(value, dict):
        return {k: scrub_values(v, rx, repl) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_values(v, rx, repl) for v in value]
    return value


def load_masked(path: str | list[str]) -> list[dict]:
    """One or more HARs, masked. Secrets are gathered from all files before scrubbing,
    so a token seen in one HAR is also removed wherever it reappears in another."""
    return load_capture(path)[0]


# ---------------------------------------------------------------- WebSocket (<har>.ws.json file)


def _nested_json(text: str) -> Any:
    """JSON inside a JSON string (e.g. PubSub sends `"message": "{\"x\": 1}"`)."""
    if isinstance(text, str) and text[:1] in "{[":
        try:
            return json.loads(text)
        except ValueError:
            return None
    return None


def mask_json_deep(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: (_mask_all(v) if is_sensitive_name(k) else mask_json_deep(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_json_deep(v) for v in value]
    inner = _nested_json(value)
    if inner is not None:
        return json.dumps(mask_json_deep(inner), ensure_ascii=False)
    return value


def _json_secrets_deep(value: Any, out: set[str]) -> None:
    _json_secrets(value, out, deep=True)


def load_sockets(har_path: str) -> list[dict]:
    path = har_path + ".ws.json"
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("sockets") or []


def sockets_from_entries(entries: list[dict]) -> list[dict]:
    """WebSocket in Chrome's format (DevTools "Save all as HAR" and the Endpoint Atlas recorder extension):
    an entry with `_webSocketMessages: [{type: send|receive, time, opcode, data}]`.

    The frames are removed from the entry and become connections in the same format as <har>.ws.json.
    """
    out = []
    for e in entries:
        msgs = e.pop("_webSocketMessages", None)
        if msgs is None:
            continue
        t0 = msgs[0]["time"] if msgs else 0
        frames = []
        for m in msgs:
            fr = {"dir": "sent" if m.get("type") == "send" else "received",
                  "t": round(float(m.get("time", t0)) - float(t0), 3)}
            data = m.get("data") or ""
            if m.get("opcode") == 2:
                fr["binary"], fr["size"] = data, len(data) * 3 // 4
            else:
                fr["text"], fr["size"] = data, len(data)
            frames.append(fr)
        out.append({"url": e["request"]["url"], "frames": frames, "dropped": 0})
    return out


def ws_secrets(sockets: list[dict]) -> set[str]:
    found: set[str] = set()
    for sock in sockets:
        for k, v in parse_qsl(urlparse(sock.get("url", "")).query, keep_blank_values=True):
            if is_sensitive_name(k):
                found.add(_FIELD + v)
        for fr in sock.get("frames") or []:
            data = _try_json(fr.get("text"))
            if data is not None:
                _json_secrets_deep(data, found)
    return _accept(found)


def _scrub_text(text: str, secrets: set[str]) -> str:
    return _secret_re(secrets).sub(MASK, text) if secrets else text


# Text protocols (IRC, STOMP...): `PASS oauth:abc`, `AUTH x`, `passcode:x` lines.
_TEXT_CRED_RES = [
    (re.compile(r"(?im)^((?:@\S+\s+)?(?::\S+\s+)?(?:PASS|AUTH|AUTHENTICATE|LOGIN)\s+)(\S.*?)(\r?)$"), r"\1***\3"),
    (re.compile(r"(?i)\b(oauth:)[A-Za-z0-9_\-]+"), r"\1***"),
]


def _mask_text_protocol(text: str) -> str:
    for rx, rep in _TEXT_CRED_RES:
        text = rx.sub(rep, text)

    def line(m):
        return f"{m.group(1)}:{MASK}" if is_sensitive_name(m.group(1)) else m.group(0)
    return re.sub(r"(?m)^([A-Za-z][\w-]*):(?!//)[^\r\n]*", line, text)


def mask_socket(sock: dict, secrets: set[str]) -> dict:
    out = {**sock, "url": _scrub_text(_mask_url(sock.get("url", "")), secrets), "frames": []}
    for fr in sock.get("frames") or []:
        fr = dict(fr)
        if "text" in fr:
            data = _try_json(fr["text"])
            text = _mask_text_protocol(fr["text"]) if data is None else \
                json.dumps(mask_json_deep(data), ensure_ascii=False)
            fr["text"] = _scrub_text(text, secrets)
        out["frames"].append(fr)
    return out


def restore_binary_bodies(entries: list[dict], har_path: str) -> list[dict]:
    """Restores the real bytes of binary bodies (<har>.bodies.json file, written during capture).

    Matches by method + URL, in order of appearance. The body comes back as base64 with `_encoding`.
    """
    path = har_path + ".bodies.json"
    if not os.path.exists(path):
        return entries
    with open(path, encoding="utf-8") as f:
        queue: dict[tuple, list] = {}
        for b in json.load(f).get("bodies") or []:
            queue.setdefault((b["method"], b["url"]), []).append(b["body"])
    for e in entries:
        req = e["request"]
        q = queue.get((req.get("method"), req.get("url")))
        if q and req.get("postData") is not None:
            req["postData"]["text"] = q.pop(0)
            req["postData"]["_encoding"] = "base64"
    return entries


_MEDIA_RE = re.compile(r"^\s*(image|video|audio|font)/|^\s*application/(wasm|(x-)?font|vnd\.ms-fontobject)", re.I)


def drop_media_bodies(entries: list[dict]) -> list[dict]:
    """Empties image, video, audio, font and wasm bodies: nothing reads them, and they are most of a capture.

    The body is removed, not just skipped by the masking, so no unmasked content goes further.
    A body that is really JSON under a wrong type stays."""
    for e in entries:
        content = e["response"].get("content") or {}
        if content.get("text") and _MEDIA_RE.match(content.get("mimeType") or "") and response_json(e) is None:
            content["text"] = ""
            content.pop("encoding", None)
    return entries


def load_capture(path: str | list[str]) -> tuple[list[dict], list[dict]]:
    """HARs + the WebSocket frames recorded alongside, all masked with the same set of secrets."""
    paths = [path] if isinstance(path, str) else list(path)
    raw = [e for p in paths for e in drop_media_bodies(restore_binary_bodies(load_entries(p), p))]
    sockets = [s for p in paths for s in load_sockets(p)] + sockets_from_entries(raw)
    secrets = collect_secrets(raw) | ws_secrets(sockets)
    acct = account_re(collect_account_values(raw))
    return ([scrub_values(scrub(mask_entry(e), secrets), acct) for e in raw],
            [scrub_values(mask_socket(s, secrets), acct) for s in sockets])
