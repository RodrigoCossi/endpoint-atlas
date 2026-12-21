"""Uma chamada ao Claude que devolve JSON num schema fixo, pelos dois caminhos:

- `call_api`: API paga (ANTHROPIC_API_KEY ou `ant auth login`), structured output +
  `fallbacks: "default"` (beta server-side-fallback-2026-07-01) para recusas.
- `call_claude_code`: assinatura do Claude Code via Claude Agent SDK, sem ferramentas
  (`tools=[]`), sem settings/hooks da máquina (`setting_sources=[]`), em cwd temporário.

Usado pela revisão (llm/refine.py) e pelo explorador (capture/llm_explorer.py).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile

MODEL = "claude-sonnet-5-5"
TOKEN_FILE = os.path.expanduser("~/.config/apirev/claude-oauth-token")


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


def call_api(system: str, user: str, schema: dict, *, effort: str = "medium", max_tokens: int = 16000,
             client=None, model: str = MODEL) -> dict:
    import anthropic

    client = client or anthropic.Anthropic()
    response = client.beta.messages.create(
        model=model,
        max_tokens=max_tokens,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("o modelo recusou o pedido")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("resposta cortada por max_tokens (entrada grande demais para uma chamada)")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def call_claude_code(system: str, user: str, schema: dict, *, effort: str = "medium",
                     model: str = MODEL, query_fn=None) -> dict:
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    token = oauth_token()
    if not token:
        raise RuntimeError(
            "sem token do Claude Code. Rode `claude setup-token` e salve o token em "
            f"{TOKEN_FILE} (chmod 600) ou em CLAUDE_CODE_OAUTH_TOKEN."
        )
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    workdir = tempfile.mkdtemp(prefix="apirev-llm-")
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=system,
        tools=[],
        setting_sources=[],
        max_turns=3,
        effort=effort,
        cwd=workdir,
        env=env,
        cli_path=shutil.which("claude"),
        output_format={"type": "json_schema", "schema": schema},
    )

    async def run():
        result = None
        async for message in (query_fn or query)(prompt=user, options=options):
            if isinstance(message, ResultMessage):
                result = message
        return result

    try:
        msg = _run_coro(run)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if msg is None:
        raise RuntimeError("o Claude Code não devolveu resultado")
    if msg.is_error:
        raise RuntimeError(f"o Claude Code falhou: {msg.subtype} {msg.errors or msg.result or ''}".strip())
    if msg.structured_output is not None:
        return msg.structured_output
    return json.loads(msg.result)


def _run_coro(factory):
    """asyncio.run, mas funciona também dentro de quem já tem um event loop rodando nesta thread
    (a API síncrona do Playwright tem um): nesse caso roda numa thread separada."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


def ask_json(system: str, user: str, schema: dict, backend: str = "auto", **kw) -> dict:
    if pick_backend(backend) == "api":
        return call_api(system, user, schema, **kw)
    kw.pop("max_tokens", None)
    kw.pop("client", None)
    return call_claude_code(system, user, schema, **kw)
