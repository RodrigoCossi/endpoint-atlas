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
- NYT também bloqueia em modo com janela (2026-12-20): a checagem JS do DataDome detecta a automação
  e manda captcha. O usuário escolheu trocar de site; contornar anti-bot está fora do escopo.
- Sites de teste que funcionam (2026-12-20): **Wikipédia** (REST: busca `/w/rest.php/v1/search/title`)
  e **Twitch** (GraphQL `gql.twitch.tv/gql`, 18 queries persistidas só por hash, introspecção recusada).
  AniList NÃO serve: a versão atual monta as páginas no servidor, sem GraphQL no navegador.
- Máscara em duas camadas: por nome (`is_sensitive_name`) e por valor (`collect_secrets` + `scrub`:
  todo valor sensível visto é apagado onde reaparecer). Valor só conta como segredo se tiver dígito,
  ≥ 8 chars e não for domínio/URL — senão `cookieDomain: assets.twitch.tv` apagava metade do HAR.
- Explorador clica nos links (SPAs só chamam a API na navegação interna) e recusa banners de
  consentimento; `run` filtra pelo domínio do site (`--all-hosts` desliga).
- `--llm` sem API key: backend `claude-code` (Claude Agent SDK, `tools=[]`, `setting_sources=[]`) com o
  token de `claude setup-token` em `~/.config/apirev/claude-oauth-token` (600, criado 2026-12-21, vale
  1 ano). Testado de verdade na Wikipédia e no Twitch (20 operações GraphQL descritas, 0 vazamentos).
- Revisão de qualidade (2026-12-21): formatos/enum/mapas por ID/exemplos reais (core/schema.py,
  `finalize` obrigatório antes de escrever), discriminadores (`action=`), securitySchemes, corpos de
  formulário, vários HARs, GraphQL deduzido de respostas (Twitch: 5→45 tipos), `path_template` do LLM
  (só aplicado se casar com os caminhos vistos), `report.html`, `robots.txt` respeitado, `hover_links`,
  `bin/apirev`, teste de integração com site local (`tests/fixtures/demo_site.py`). 83 testes.
- "keep fixing" (2026-12-21): `core/openapi.py` (objetos repetidos → components + $ref, nome pelo pai em
  comum); `apirev login` + `--state` (`capture/session.py`, estado em `~/.config/apirev/state/`, 600);
  WebSocket → AsyncAPI 2.6 (`plugins/websocket.py`, frames em `<har>.ws.json`; Twitch só abre o chat IRC);
  gRPC-web → .proto (`plugins/grpcweb.py`, `json_only = False` no dispatch). Armadilha: o HAR do
  Playwright decodifica corpo binário de requisição como UTF-8 (bytes ≥ 0x80 viram \ufffd); por isso
  `<har>.bodies.json` guarda os bytes reais. AsyncAPI validado contra o JSON Schema oficial 2.6.0 (fora
  dos testes); `.proto` compilado com `grpc_tools.protoc` no teste. 93 testes.
- Extensão `extension/` (2026-12-21): MV3, `chrome.debugger` + CDP Network (sem Runtime/Page), HAR com
  `_webSocketMessages` e `postData._encoding: base64`; `apirev serve` (`serve.py`, 127.0.0.1:8765, POST só
  sem Origin ou com `chrome-extension://`, Host checado, HAR salvo em `~/.cache/apirev/captures` 600,
  saída em `out/<host>-<data>/`). Testada de verdade no Twitch (gravar → Analisar → relatório). Bug achado
  e corrigido: `scrub` trocava segredos no JSON serializado e quebrava escapes (`\u0026<segredo>`); agora
  percorre a estrutura. 96 testes (`tests/test_extension.py` carrega a extensão no Chromium headless).
- Explorador com LLM (2026-12-21): `capture/llm_explorer.py`, ação de roteiro `explore_llm`, CLI
  `--explore N --goal`. Chamada genérica ao Claude em `llm/client.py` (API ou Agent SDK; dentro da API
  síncrona do Playwright o Agent SDK roda numa thread, senão `asyncio.run` falha). Armadilhas vistas na
  Wikipédia: o campo de busca é recriado ao clicar (digitar pelo teclado, não pelo locator); links em
  seções não renderizadas têm caixa mas não recebem mouse (`checkVisibility`); menus são checkboxes.
  Twitch: 18 → 145 operações GraphQL, 45 → 177 tipos (saída em `out/twitch-explore/`). 98 testes.
- Botão "Explorar com o Claude" na extensão (2026-12-21): `extension/explore.js` observa via
  `Page.createIsolatedWorld` + `Runtime.evaluate` (script de snapshot vem do serve: fonte única) e age com
  `Input.dispatchMouseEvent/KeyEvent`; decisão e regras em `serve.py` `/explore/start|step` usando
  `capture/llm_explorer.ExploreState` (o mesmo cérebro do `--explore`). Só fecha abas abertas durante a
  ação do explorador (`status.acting`), nunca as do usuário. Twitch real: 12 ações → 144 operações. 99 testes.

