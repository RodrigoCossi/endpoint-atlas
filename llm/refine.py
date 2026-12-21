"""Passo opcional com o Claude: revisa agrupamentos, sugere nomes de parâmetros e escreve descrições.

Só recebe o resumo estruturado dos plugins (métodos, templates, nomes de parâmetros, exemplos de
caminho, nomes de operações) — nunca headers, cookies, tokens nem corpos de resposta. Mesmo assim,
`sanitize` passa tudo pela máscara e derruba qualquer chave com cara de segredo antes do envio.
"""
from __future__ import annotations

import json
import re

import asyncio
import os
import shutil
import tempfile

from core.har import MASK, is_sensitive_name, mask_json

MODEL = "claude-sonnet-5-5"
TOKEN_FILE = os.path.expanduser("~/.config/apirev/claude-oauth-token")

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


def pick_backend(requested: str = "auto") -> str:
    """auto → API paga se houver ANTHROPIC_API_KEY; senão a assinatura do Claude Code."""
    if requested != "auto":
        return requested
    return "api" if os.environ.get("ANTHROPIC_API_KEY") else "claude-code"


def oauth_token() -> str | None:
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if tok:
        return tok.strip()
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip() or None
    return None


def review_via_claude_code(summaries: dict, model: str = MODEL, query_fn=None) -> dict:
    """Mesma revisão, pela assinatura do Claude Code (Claude Agent SDK), sem API key paga.

    - Credencial: token de longa duração do `claude setup-token`, em CLAUDE_CODE_OAUTH_TOKEN ou em
      ~/.config/apirev/claude-oauth-token. Não reaproveita o login da sessão interativa: um refresh
      feito por aqui pode deslogar o usuário do próprio Claude Code.
    - `tools=[]`: o modelo não tem ferramenta nenhuma. O texto vem de sites de terceiros e pode
      conter instruções; sem ferramentas, o pior caso é uma descrição ruim.
    - `setting_sources=[]` e cwd temporário: não carrega hooks, CLAUDE.md nem settings da máquina.
    """
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    token = oauth_token()
    if not token:
        raise RuntimeError(
            "sem token do Claude Code. Rode `claude setup-token` e salve o token em "
            f"{TOKEN_FILE} (chmod 600) ou em CLAUDE_CODE_OAUTH_TOKEN."
        )
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    payload = json.dumps(build_payload(summaries), ensure_ascii=False, indent=1)
    workdir = tempfile.mkdtemp(prefix="apirev-llm-")
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=SYSTEM,
        tools=[],
        setting_sources=[],
        max_turns=3,
        effort="medium",
        cwd=workdir,
        env=env,
        cli_path=shutil.which("claude"),
        output_format={"type": "json_schema", "schema": OUTPUT_SCHEMA},
    )

    async def run():
        result = None
        async for message in (query_fn or query)(prompt=payload, options=options):
            if isinstance(message, ResultMessage):
                result = message
        return result

    try:
        msg = asyncio.run(run())
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if msg is None:
        raise RuntimeError("o Claude Code não devolveu resultado")
    if msg.is_error:
        raise RuntimeError(f"o Claude Code falhou: {msg.subtype} {msg.errors or msg.result or ''}".strip())
    if msg.structured_output is not None:
        return msg.structured_output
    return json.loads(msg.result)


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
