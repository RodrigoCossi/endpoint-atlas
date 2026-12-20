"""Leitura de HAR, filtro de JSON e máscara de segredos.

Todo o resto do apirev lê o tráfego por aqui. Nada sai deste módulo com cookie ou token em claro
se passar por `mask_entry`.
"""
from __future__ import annotations

import base64
import copy
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlparse

MASK = "***"

# Headers cujo valor nunca pode aparecer em nada gerado nem ir para o LLM.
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

# Nomes de campos/params/headers que parecem segredo (token, sessão, chave...).
SENSITIVE_NAME_RE = re.compile(
    r"(token|secret|passw|session|sess_id|sid$|^sid|auth|api[-_]?key|apikey|csrf|xsrf|signature|"
    r"^sig$|bearer|cookie|credential|private[-_]?key)",
    re.I,
)


def is_sensitive_name(name: str) -> bool:
    n = name.lower()
    return n in SENSITIVE_HEADERS or bool(SENSITIVE_NAME_RE.search(n))


# ---------------------------------------------------------------- leitura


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


def is_json_entry(entry: dict) -> bool:
    """Resposta JSON (pelo mimeType ou pelo conteúdo), ou requisição com corpo JSON."""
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
    """Headers como dict em minúsculas; HTTP/2 pseudo-headers (`:path`) ficam de fora."""
    out: dict[str, str] = {}
    for h in headers or []:
        name = h.get("name", "")
        if not name or name.startswith(":"):
            continue
        out[name.lower()] = h.get("value", "")
    return out


# ---------------------------------------------------------------- máscara


def mask_json(value: Any) -> Any:
    """Mascara recursivamente os valores cujas chaves parecem segredo."""
    if isinstance(value, dict):
        return {
            k: (MASK if is_sensitive_name(k) and not isinstance(v, (dict, list)) else mask_json(v))
            for k, v in value.items()
        }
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
    if not any(is_sensitive_name(k) for k, _ in pairs):
        return url
    from urllib.parse import urlencode

    q = urlencode([(k, MASK if is_sensitive_name(k) else v) for k, v in pairs])
    return u._replace(query=q).geturl()


def mask_entry(entry: dict) -> dict:
    """Cópia da entrada com cookies, tokens e similares trocados por `***`."""
    e = copy.deepcopy(entry)
    for side in ("request", "response"):
        part = e.get(side) or {}
        for h in part.get("headers") or []:
            if is_sensitive_name(h.get("name", "")):
                h["value"] = MASK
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
    content = e["response"].get("content") or {}
    if content.get("text") is not None:
        text = _content_text(content)
        masked = _mask_text_body(text)
        if masked is not text:
            content["text"] = masked
            content.pop("encoding", None)
    return e


def load_masked(path: str) -> list[dict]:
    return [mask_entry(e) for e in load_entries(path)]
