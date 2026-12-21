"""Passo opcional com o Claude: revisa agrupamentos, sugere nomes de parâmetros e escreve descrições.

Só recebe o resumo estruturado dos plugins (métodos, templates, nomes de parâmetros, exemplos de
caminho, nomes de operações) — nunca headers, cookies, tokens nem corpos de resposta. Mesmo assim,
`sanitize` passa tudo pela máscara e derruba qualquer chave com cara de segredo antes do envio.
"""
from __future__ import annotations

import json
import re

from core.har import MASK, is_sensitive_name, mask_json
from llm.client import MODEL, TOKEN_FILE, call_api, call_claude_code, oauth_token, pick_backend  # noqa: F401

SYSTEM = """You review API documentation that was reverse-engineered from captured browser traffic.
You receive endpoint groups produced by heuristics: REST endpoints (host, method, path template with
{params}, example concrete paths, query parameter names) and GraphQL operations.

For each REST endpoint:
- Write a one-line summary and a short description of what it most likely does, judging from the
  path, the examples and the parameters. Say "probably" when you are inferring.
- For each {param} in the template, propose a better camelCase name if the current one is generic
  (id, hash, slug, param, token...). Keep the current name if it is already good.
- path_template: if a literal path segment is clearly a variable value (an article title, a username,
  a slug, a date) even though it was seen only once, return the path with that segment replaced by a
  {camelCaseName}. Otherwise return the path unchanged. Every example path must still match it.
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
                    "path_template": {"type": "string"},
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
                "required": ["host", "method", "path", "summary", "description", "path_template",
                             "param_renames"],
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


def review_via_claude_code(summaries: dict, model: str = MODEL, query_fn=None) -> dict:
    """Mesma revisão, pela assinatura do Claude Code (Claude Agent SDK), sem API key paga.

    Credencial: token de longa duração do `claude setup-token` (CLAUDE_CODE_OAUTH_TOKEN ou
    ~/.config/apirev/claude-oauth-token); não reaproveita o login da sessão interativa, porque um
    refresh feito por aqui pode deslogar o usuário do próprio Claude Code. Sem ferramentas: o texto
    vem de sites de terceiros e pode conter instruções; o pior caso é uma descrição ruim.
    """
    payload = json.dumps(build_payload(summaries), ensure_ascii=False, indent=1)
    return call_claude_code(SYSTEM, payload, OUTPUT_SCHEMA, effort="medium", model=model, query_fn=query_fn)


def review(summaries: dict, client=None, model: str = MODEL) -> dict:
    """Chama o Claude pela API e devolve a revisão (dict no formato OUTPUT_SCHEMA)."""
    payload = json.dumps(build_payload(summaries), ensure_ascii=False, indent=1)
    return call_api(SYSTEM, payload, OUTPUT_SCHEMA, effort="medium", client=client, model=model)


def apply_review(rest_plugin, result: dict, graphql_plugin=None) -> list[str]:
    """Aplica a revisão: templates de caminho (só se casarem com os caminhos vistos), descrições,
    renomeação de parâmetros e descrições das operações GraphQL. Devolve o log do que mudou."""
    log: list[str] = []
    overrides = {}
    for item in result.get("rest", []):
        host, method, path = item["host"], item["method"].upper(), item["path"]
        new = item.get("path_template") or path
        if rest_plugin is not None and new != path:
            if rest_plugin.retemplate(host, method, path, new):
                log.append(f"template: {method} {path} → {new}")
                path = new
            else:
                log.append(f"template recusado (não casa com os caminhos vistos): {path} → {new}")
        renames = {r["from"]: r["to"] for r in item.get("param_renames", [])
                   if r["from"] != r["to"] and _PARAM_RE.match(r["to"])}
        overrides[(host, method, path)] = {
            "summary": item.get("summary"),
            "description": item.get("description"),
            "param_renames": renames,
        }
    if rest_plugin is not None:
        rest_plugin.overrides = overrides
    if graphql_plugin is not None:
        for g in result.get("graphql", []):
            graphql_plugin.descriptions[(g["endpoint"], g["operation"])] = g["description"]
    return log
