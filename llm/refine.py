"""Passo opcional com o Claude: revisa agrupamentos, sugere nomes de parâmetros e escreve descrições.

Só recebe o resumo estruturado dos plugins (métodos, templates, nomes de parâmetros, exemplos de
caminho, nomes de operações) — nunca headers, cookies, tokens nem corpos de resposta. Mesmo assim,
`sanitize` passa tudo pela máscara e derruba qualquer chave com cara de segredo antes do envio.
"""
from __future__ import annotations

import json
import re

from core.har import MASK, is_sensitive_name, mask_json

MODEL = "claude-sonnet-5-5"

SYSTEM = """You review API documentation that was reverse-engineered from captured browser traffic.
You receive endpoint groups produced by heuristics: REST endpoints (host, method, path template with
{params}, example concrete paths, query parameter names) and GraphQL operations.

For each REST endpoint:
- Write a one-line summary and a short description of what it most likely does, judging from the
  path, the examples and the parameters. Say "probably" when you are inferring.
- For each {param} in the template, propose a better camelCase name if the current one is generic
  (id, hash, slug, param, token...). Keep the current name if it is already good.
For GraphQL operations, write a one-line description each.
Under grouping_issues, list templates that look wrongly merged (different resources collapsed into one
{param}) or wrongly split (the same resource under several templates). Empty list if none.
Write descriptions in Portuguese (Brazil). Never invent endpoints that are not in the input."""

_PARAM_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "rest": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "host": {"type": "string"},
                    "method": {"type": "string"},
                    "path": {"type": "string"},
                    "summary": {"type": "string"},
                    "description": {"type": "string"},
                    "param_renames": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                            "required": ["from", "to"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["host", "method", "path", "summary", "description", "param_renames"],
                "additionalProperties": False,
            },
        },
        "graphql": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "endpoint": {"type": "string"},
                    "operation": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["endpoint", "operation", "description"],
                "additionalProperties": False,
            },
        },
        "grouping_issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["rest", "graphql", "grouping_issues"],
    "additionalProperties": False,
}


def sanitize(obj):
    """Máscara + remoção de qualquer chave sensível ou valor mascarado. Defesa em profundidade."""
    obj = mask_json(obj)

    def strip(v):
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items()
                    if not is_sensitive_name(k) and k.lower() not in ("headers", "cookies") and x != MASK}
        if isinstance(v, list):
            return [strip(x) for x in v if x != MASK]
        return v

    return strip(obj)


def build_payload(summaries: dict) -> dict:
    return sanitize(summaries)


def review(summaries: dict, client=None, model: str = MODEL) -> dict:
    """Chama o Claude e devolve a revisão (dict no formato OUTPUT_SCHEMA).

    A chave vem de ANTHROPIC_API_KEY (ou de um login `ant auth login`), resolvida pelo SDK.
    """
    import anthropic

    client = client or anthropic.Anthropic()
    payload = build_payload(summaries)
    response = client.beta.messages.create(
        model=model,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={
            "effort": "medium",
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
        system=SYSTEM,
        messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("o modelo recusou a revisão")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("revisão cortada por max_tokens (captura grande demais para uma chamada)")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def apply_review(rest_plugin, result: dict) -> None:
    """Aplica descrições e renomeações de parâmetros ao plugin REST (o agrupamento não muda)."""
    overrides = {}
    for item in result.get("rest", []):
        renames = {r["from"]: r["to"] for r in item.get("param_renames", [])
                   if r["from"] != r["to"] and _PARAM_RE.match(r["to"])}
        overrides[(item["host"], item["method"].upper(), item["path"])] = {
            "summary": item.get("summary"),
            "description": item.get("description"),
            "param_renames": renames,
        }
    rest_plugin.overrides = overrides
