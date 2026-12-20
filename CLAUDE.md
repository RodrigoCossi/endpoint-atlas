# apirev — engenharia reversa de APIs → OpenAPI / GraphQL SDL

Projeto de estudo (criado 2026-12-20 a partir de um spec colado pelo usuário, em português).
GitHub: RodrigoCossi/apirev, **privado — nunca tornar público**. Commits com a identidade de
`facts/user-git-identity.md`.

- venv do projeto: `.venv` (Python 3.14). Chromium do Playwright em `~/.cache/ms-playwright/chromium-1260`.
- Rodar: `.venv/bin/python cli.py capture|analyze|run …` (ver README). Testes: `.venv/bin/python -m pytest -q`.
- Layout: `core/` (har: leitura + máscara; plugin: interface/registro/dispatch; schema: inferência JSON
  Schema), `plugins/` (rest, graphql, gql_lang = parser GraphQL sem dependências), `capture/`
  (explorador Playwright com roteiro YAML; `profiles/nyt.yaml`), `llm/refine.py` (Sonnet,
  structured output, `fallbacks: "default"`), `nyt_capture.py` (passo 1 original, intocado).
- O nytimes.com bloqueia este VPS: DataDome devolve 403 + captcha (`t: bv`) já na home, em headless.
  Decisão sobre contornar (ou não) é do usuário; o código só detecta e para.
- `*.har` no .gitignore; fixtures de teste são construídas em código (`tests/fixtures/builders.py`).
- Estado: fases 2–6 do spec implementadas e testadas com HARs sintéticos + um site local;
  fase 1 (decidir REST vs GraphQL no NYT) pendente por causa do bloqueio.
