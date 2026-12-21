# apirev

Engenharia reversa de APIs privadas de sites a partir do tráfego do navegador (projeto de estudo).
Captura com Playwright → HAR (+ frames de WebSocket e corpos binários) → plugins → **OpenAPI 3** (REST),
**GraphQL SDL**, **AsyncAPI 2.6** (WebSocket) e **.proto** (gRPC-web), mais um relatório HTML.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

bin/apirev run --profile profiles/wikipedia.yaml --har wiki.har --out out/wiki   # captura + análise
bin/apirev capture https://site.com --har site.har                              # roteiro padrão
bin/apirev analyze a.har b.har --out out/ [--domain site.com] [--llm]           # vários HARs somados
bin/apirev login https://site.com             # você entra no site uma vez, numa janela; a sessão fica salva
bin/apirev run https://site.com --state site.com --har s.har                    # captura já logado
.venv/bin/python -m pytest -q            # 99 testes (os de navegador: -m "not browser" para pular)
```

## Explorador automático com o Claude (`--explore N`)
```bash
bin/apirev run https://www.twitch.tv/directory --explore 15 --har t.har --out out/twitch
bin/apirev run https://site.com --explore 20 --goal "busca e páginas de produto"
```
A cada passo o Claude recebe a página (URL, título, lista numerada dos elementos clicáveis), o
histórico (ação → quantos endpoints **novos** ela revelou) e os endpoints já vistos, e escolhe uma
ação: clicar, passar o mouse, buscar, rolar, voltar ou parar. Ele procura *tipos* de página diferentes
(lista, detalhe, busca, perfil...) em vez de repetir o mesmo. Para sozinho depois de 6 ações sem nada
novo. Com roteiro (`--profile`), a exploração vem depois dele.

As regras ficam no código, não só no prompt (o texto da página é de terceiros): login/logout,
compra, pagamento, publicar, enviar, seguir, apagar, denunciar, configurações e conta nem chegam à
lista; só campos de busca são preenchidos; nada fora do domínio nem proibido pelo robots.txt; abas
novas são fechadas. Usa o mesmo backend do `--llm` (API ou assinatura do Claude Code).

Medido em 2026-12-21: Twitch, 15 ações → 145 operações GraphQL e 177 tipos no schema (o roteiro
manual dava 18 operações e 45 tipos); Wikipédia → os mesmos 3 endpoints do roteiro (a API dela é pequena).

## Extensão de navegador (você navega, ela grava)
`extension/` é uma extensão do Chromium/Chrome (Manifest V3). Ela grava o tráfego da aba enquanto
**você** navega, sem navegador automatizado, então não esbarra em anti-bot e funciona logado.

1. `chrome://extensions` → ligue o **Modo do desenvolvedor** → **Carregar sem compactação** → escolha
   `/root/Projects/apirev/extension`.
2. No terminal: `bin/apirev serve` (serviço local em 127.0.0.1:8765).
3. Abra o site, clique no ícone **apirev recorder** → **Gravar esta aba**, navegue, **Parar** →
   **Analisar no apirev**. O relatório abre numa aba nova. (Ou **Baixar HAR** e `apirev analyze`.)

**Explorar com o Claude** (botão no popup, durante a gravação): o Claude clica na sua aba procurando
endpoints novos, como o `--explore`, mas no seu navegador de verdade (logado, sem anti-bot de robô).
A extensão observa a página num mundo isolado (o JavaScript do site não vê) e age com mouse e teclado
reais; cada decisão passa pelo `apirev serve`, que aplica as mesmas regras do `--explore` antes de
devolver a ação. Abas abertas pelos cliques dele são fechadas; não mexa na aba enquanto ele explora.
Medido no Twitch (2026-12-21): 12 ações → 144 operações GraphQL e 2 canais WebSocket.

Ela usa o depurador do Chrome (protocolo DevTools, só o domínio Network): pega corpos das respostas,
frames de WebSocket e os bytes reais de corpos binários. Por isso o Chrome mostra a barra "começou a
depurar este navegador" durante a gravação; fechar a barra para a gravação. Abas abertas a partir da
gravada entram junto. Só Chromium/Chrome (o Firefox não tem a API `chrome.debugger`).
`apirev analyze` também lê HARs exportados pelo DevTools ("Save all as HAR with content"),
incluindo WebSocket.

## O que sai em `out/`
- `report.html` — tudo numa página: Swagger UI por host REST e, por endpoint GraphQL, schema,
  operações e queries persistidas. Abre em qualquer navegador (o visual do Swagger vem da CDN).
- `openapi-<host>.yaml` — OpenAPI 3.0.3 válido (checado com `openapi-spec-validator` nos testes);
  objetos repetidos viram `components/schemas` + `$ref`.
- `asyncapi-<host>.yaml` — WebSocket: um canal por URL, mensagens por direção agrupadas pelo campo de
  tipo (`type`, `op`, `event`, `method`...) ou pelo comando em protocolos de texto (IRC, STOMP).
- `grpc-<host>.proto` — gRPC-web: serviços e métodos pelo caminho, mensagens decodificadas sem schema
  (números de campo e tipos de fio reais; nomes `field_N` inventados). Compila com `protoc`.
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
`pause`. WebSocket: os frames vão para `<har>.ws.json`; corpos binários de requisição (o HAR do
Playwright os estraga) para `<har>.bodies.json` — os dois são lidos junto com o HAR. Respeita o `robots.txt` nas navegações (`--ignore-robots` para forçar). `run` analisa só o
domínio do site (`--all-hosts` desliga).

**Sessão logada**: `apirev login <url>` abre o navegador; você entra no site e fecha a aba. Cookies e
localStorage ficam em `~/.config/apirev/state/<domínio>.json` (modo 600, fora do repositório);
`capture`/`run --state <nome>` reaproveitam. E-mails nas respostas viram `user@example.com` nos exemplos.

## Segurança e limites
- Segredos viram `***` em duas camadas: pelo nome (headers, cookies, query, JSON) e pelo valor
  (o mesmo token reaparecendo em qualquer lugar), inclusive em frames de WebSocket (JSON aninhado em
  string, `PASS oauth:…` do IRC, `passcode:` do STOMP). `*.har`, `*.ws.json`, `*.bodies.json` e `out/`
  nunca entram no git.
- Sites com anti-bot (ex.: DataDome no nytimes.com) bloqueiam o navegador automatizado; a captura
  detecta, avisa e para. O apirev não contorna essas proteções.
- Novo tipo de API = novo módulo em `plugins/` com `@register`, `priority`, `detect/ingest/emit`.
