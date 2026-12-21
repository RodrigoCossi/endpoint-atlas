# apirev

Engenharia reversa de APIs privadas de sites a partir do tráfego do navegador (projeto de estudo).
Captura com Playwright → HAR → plugins → **OpenAPI 3** (REST) e **GraphQL SDL**, mais um relatório HTML.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

bin/apirev run --profile profiles/wikipedia.yaml --har wiki.har --out out/wiki   # captura + análise
bin/apirev capture https://site.com --har site.har                              # roteiro padrão
bin/apirev analyze a.har b.har --out out/ [--domain site.com] [--llm]           # vários HARs somados
.venv/bin/python -m pytest -q            # 83 testes (o de navegador: -m "not browser" para pular)
```

## O que sai em `out/`
- `report.html` — tudo numa página: Swagger UI por host REST e, por endpoint GraphQL, schema,
  operações e queries persistidas. Abre em qualquer navegador (o visual do Swagger vem da CDN).
- `openapi-<host>.yaml` — OpenAPI 3.0.3 válido (checado com `openapi-spec-validator` nos testes).
- `graphql-<endpoint>/` — `schema.graphql` (introspecção) ou `schema.partial.graphql` (reconstruído),
  `operations.json`, `persisted_queries.json`.
- `summary.json`; `llm_review.json` com `--llm`.

## O que ele deduz
- **Caminhos**: `/articles/123` → `/articles/{articleId}`; números, UUIDs, hashes, tokens e slugs;
  caminhos que só diferem num segmento (≥ 3 variantes) viram um template.
- **Schemas**: campos opcionais e nulos, `format` (date-time, date, uri, email, uuid, ipv4), `enum` para
  poucos valores repetidos, mapas indexados por ID como `additionalProperties`, exemplos reais (encurtados).
- **Parâmetros**: fixos × variáveis × vistos uma vez; corpos JSON e de formulário.
- **Endpoints multiuso**: `api.php?action=…`, JSON-RPC `method` — cada valor documentado como variante.
- **Autenticação**: `Authorization: Bearer/Basic/…` e chaves de API viram `securitySchemes`.
- **GraphQL**: introspecção quando permitida; senão, schema reconstruído das queries **e das respostas**
  (queries persistidas só por hash ainda revelam tipos e campos, marcados `# ← resposta`).
- **`--llm`** (Claude Sonnet): descrições, nomes de parâmetros e templates para caminhos vistos uma vez.
  Sem API key, usa a assinatura do Claude Code (token de `claude setup-token` em
  `~/.config/apirev/claude-oauth-token`). O modelo recebe só um resumo sem segredos e não tem ferramentas.

## Captura
Roteiro YAML: `goto`, `scroll`, `click`, `fill`, `follow_links` (clica de verdade: SPAs só chamam a API
na navegação interna), `hover_links` (prévias e menus), `dismiss_banners` (recusa consentimento),
`pause`. Respeita o `robots.txt` nas navegações (`--ignore-robots` para forçar). `run` analisa só o
domínio do site (`--all-hosts` desliga).

## Segurança e limites
- Segredos viram `***` em duas camadas: pelo nome (headers, cookies, query, JSON) e pelo valor
  (o mesmo token reaparecendo em qualquer lugar). `*.har` e `out/` nunca entram no git.
- Sites com anti-bot (ex.: DataDome no nytimes.com) bloqueiam o navegador automatizado; a captura
  detecta, avisa e para. O apirev não contorna essas proteções.
- Novo tipo de API = novo módulo em `plugins/` com `@register`, `priority`, `detect/ingest/emit`.
