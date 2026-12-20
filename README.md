# apirev

Engenharia reversa de APIs privadas de sites a partir do tráfego do navegador (projeto de estudo).
Captura com Playwright → HAR → plugins → **OpenAPI 3** (REST) e **GraphQL SDL**.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

.venv/bin/python cli.py capture https://site.com --har site.har            # roteiro padrão
.venv/bin/python cli.py capture --profile profiles/nyt.yaml --har nyt.har  # roteiro próprio
.venv/bin/python cli.py analyze site.har --out out/ [--no-introspect] [--llm]
.venv/bin/python cli.py run https://site.com --out out/                    # os dois
.venv/bin/python -m pytest -q
```

Saída em `out/`: `openapi-<host>.yaml` por host; `graphql-<endpoint>/` com `schema.graphql` (introspecção)
ou `schema.partial.graphql` (reconstruído), `operations.json` e `persisted_queries.json`; `summary.json`;
`llm_review.json` com `--llm`.

- Segredos (cookies, `Authorization`, CSRF, tokens em query/corpo) viram `***` antes de qualquer análise.
  `*.har` nunca entra no git.
- `--llm`: manda só o resumo estruturado (sem headers nem corpos) para o Claude Sonnet revisar
  agrupamentos, sugerir nomes de parâmetros e escrever descrições. Credencial: `ant auth login` ou `ANTHROPIC_API_KEY`.
- Sites com anti-bot (ex.: DataDome no nytimes.com) bloqueiam o navegador automatizado; a captura
  detecta, avisa e para. O apirev não contorna essas proteções.
- Novo tipo de API = novo módulo em `plugins/` com `@register`, `priority`, `detect/ingest/emit`.
