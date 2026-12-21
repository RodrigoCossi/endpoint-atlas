"""One Claude call that returns JSON in a fixed schema, through either path:

- `call_api`: paid API (ANTHROPIC_API_KEY or `ant auth login`), structured output +
  `fallbacks: "default"` (beta server-side-fallback-2026-07-01) for refusals.
- `call_claude_code`: Claude Code subscription via the Claude Agent SDK, with no tools
  (`tools=[]`), no machine settings/hooks (`setting_sources=[]`), in a temporary cwd.

Used by the review (llm/refine.py) and the explorer (capture/llm_explorer.py).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile

MODEL = "claude-sonnet-5-5"
TOKEN_FILE = os.path.expanduser("~/.config/endpoint-atlas/claude-oauth-token")
LEGACY_TOKEN_FILE = os.path.expanduser("~/.config/apirev/claude-oauth-token")  # read-only compatibility


def pick_backend(requested: str = "auto") -> str:
    """auto → paid API if ANTHROPIC_API_KEY is set; otherwise the Claude Code subscription."""
    if requested != "auto":
        return requested
    return "api" if os.environ.get("ANTHROPIC_API_KEY") else "claude-code"


def oauth_token() -> str | None:
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if tok:
        return tok.strip()
    for path in (TOKEN_FILE, LEGACY_TOKEN_FILE):
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                token = f.read().strip()
            if token:
                return token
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
        raise RuntimeError("the model refused the request")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("response cut off by max_tokens (input too large for one call)")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def call_claude_code(system: str, user: str, schema: dict, *, effort: str = "medium",
                     model: str = MODEL, query_fn=None) -> dict:
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    token = oauth_token()
    if not token:
        raise RuntimeError(
            "no Claude Code token. Run `claude setup-token` and save the token to "
            f"{TOKEN_FILE} (chmod 600) or to CLAUDE_CODE_OAUTH_TOKEN."
        )
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    workdir = tempfile.mkdtemp(prefix="endpoint-atlas-llm-")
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
        raise RuntimeError("Claude Code returned no result")
    if msg.is_error:
        raise RuntimeError(f"Claude Code failed: {msg.subtype} {msg.errors or msg.result or ''}".strip())
    if msg.structured_output is not None:
        return msg.structured_output
    return json.loads(msg.result)


def _run_coro(factory):
    """asyncio.run, but also works inside a caller that already has an event loop running in this thread
    (Playwright's sync API has one): in that case it runs in a separate thread."""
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
