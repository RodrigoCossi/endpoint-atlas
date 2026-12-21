"""Optional Claude step: reviews grouping, suggests parameter names and writes descriptions.

It only receives the plugins' structured summary (methods, templates, parameter names, example
paths, operation names) — never headers, cookies, tokens or response bodies. Even so,
`sanitize` runs everything through the mask and drops any secret-looking key before sending.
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
Write descriptions in English. Never invent endpoints that are not in the input."""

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
    """Mask + removal of any sensitive key or masked value. Defense in depth."""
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
    """Same review, through the Claude Code subscription (Claude Agent SDK), without a paid API key.

    Credential: long-lived token from `claude setup-token` (CLAUDE_CODE_OAUTH_TOKEN or
    ~/.config/endpoint-atlas/claude-oauth-token); it doesn't reuse the interactive session's login, because a
    refresh done from here could log the user out of Claude Code itself. No tools: the text
    comes from third-party sites and may contain instructions; the worst case is a bad description.
    """
    payload = json.dumps(build_payload(summaries), ensure_ascii=False, indent=1)
    return call_claude_code(SYSTEM, payload, OUTPUT_SCHEMA, effort="medium", model=model, query_fn=query_fn)


def review(summaries: dict, client=None, model: str = MODEL) -> dict:
    """Calls Claude through the API and returns the review (dict shaped like OUTPUT_SCHEMA)."""
    payload = json.dumps(build_payload(summaries), ensure_ascii=False, indent=1)
    return call_api(SYSTEM, payload, OUTPUT_SCHEMA, effort="medium", client=client, model=model)


def apply_review(rest_plugin, result: dict, graphql_plugin=None) -> list[str]:
    """Applies the review: path templates (only if they match the seen paths), descriptions,
    parameter renames and GraphQL operation descriptions. Returns the log of what changed."""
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
                log.append(f"template refused (does not match the seen paths): {path} → {new}")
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
