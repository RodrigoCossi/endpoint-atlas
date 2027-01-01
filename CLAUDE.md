# Endpoint Atlas — AI-Powered API Reverse Engineering and Security Reconnaissance Toolkit

Study project (created 2026-12-20 from a spec pasted by the user, in Portuguese).
GitHub: Endpoint Atlas (repository remote), **private — never make it public**. Commits with the identity from
`facts/user-git-identity.md`.

- Project venv: `.venv` (Python 3.14). Playwright Chromium in `~/.cache/ms-playwright/chromium-1260`.
- Run: `.venv/bin/python cli.py capture|analyze|run …` (see README). Tests: `.venv/bin/python -m pytest -q`.
- Layout: `core/` (har: reading + masking; plugin: interface/registry/dispatch; schema: JSON
  Schema inference), `plugins/` (rest, graphql, gql_lang = dependency-free GraphQL parser), `capture/`
  (Playwright explorer with YAML script; `profiles/nyt.yaml`), `llm/refine.py` (Sonnet,
  structured output, `fallbacks: "default"`), `nyt_capture.py` (original step 1, untouched).
- nytimes.com blocks this VPS: DataDome returns 403 + captcha (`t: bv`) right on the home page, headless.
  Whether to bypass it (or not) is the user's decision; the code only detects and stops.
- `*.har` in .gitignore; test fixtures are built in code (`tests/fixtures/builders.py`).
- NYT also blocks in headed mode (2026-12-20): DataDome's JS check detects the automation
  and serves a captcha. The user chose to switch sites; bypassing anti-bot is out of scope.
- Test sites that work (2026-12-20): **Wikipedia** (REST: search `/w/rest.php/v1/search/title`)
  and **Twitch** (GraphQL `gql.twitch.tv/gql`, 18 hash-only persisted queries, introspection refused).
  AniList does NOT work: the current version renders pages server-side, no GraphQL in the browser.
- Two-layer masking: by name (`is_sensitive_name`) and by value (`collect_secrets` + `scrub`:
  every sensitive value seen is erased wherever it reappears). A value only counts as a secret if it has a digit,
  ≥ 8 chars and is not a domain/URL — otherwise `cookieDomain: assets.twitch.tv` erased half the HAR.
- Explorer clicks links (SPAs only call the API on internal navigation) and declines consent
  banners; `run` filters by the site's domain (`--all-hosts` turns it off).
- `--llm` without an API key: `claude-code` backend (Claude Agent SDK, `tools=[]`, `setting_sources=[]`) with the
  token from `claude setup-token` in `~/.config/endpoint-atlas/claude-oauth-token` (600, created 2026-12-21, valid
  1 year). Tested for real on Wikipedia and Twitch (20 GraphQL operations described, 0 leaks).
- Quality review (2026-12-21): formats/enum/ID-keyed maps/real examples (core/schema.py,
  `finalize` mandatory before writing), discriminators (`action=`), securitySchemes, form
  bodies, multiple HARs, GraphQL inferred from responses (Twitch: 5→45 types), LLM `path_template`
  (only applied if it matches the seen paths), `report.html`, `robots.txt` respected, `hover_links`,
  `bin/endpoint-atlas`, integration test with a local site (`tests/fixtures/demo_site.py`). 83 tests.
- "keep fixing" (2026-12-21): `core/openapi.py` (repeated objects → components + $ref, named after the common
  parent); `endpoint-atlas login` + `--state` (`capture/session.py`, state in `~/.config/endpoint-atlas/state/`, 600);
  WebSocket → AsyncAPI 2.6 (`plugins/websocket.py`, frames in `<har>.ws.json`; Twitch only opens IRC chat);
  gRPC-web → .proto (`plugins/grpcweb.py`, `json_only = False` in dispatch). Pitfall: Playwright's HAR
  decodes binary request bodies as UTF-8 (bytes ≥ 0x80 become \ufffd); hence
  `<har>.bodies.json` stores the real bytes. AsyncAPI validated against the official 2.6.0 JSON Schema (outside
  the tests); `.proto` compiled with `grpc_tools.protoc` in the test. 93 tests.
- Extension `extension/` (2026-12-21): MV3, `chrome.debugger` + CDP Network (no Runtime/Page), HAR with
  `_webSocketMessages` and `postData._encoding: base64`; `endpoint-atlas serve` (`serve.py`, 127.0.0.1:8765, POST only
  without Origin or with `chrome-extension://`, Host checked, HAR saved in `~/.cache/endpoint-atlas/captures` 600,
  output in `out/<host>-<date>/`). Tested for real on Twitch (record → Analyze → report). Bug found
  and fixed: `scrub` replaced secrets in the serialized JSON and broke escapes (`\u0026<secret>`); now it
  walks the structure. 96 tests (`tests/test_extension.py` loads the extension in headless Chromium).
- LLM explorer (2026-12-21): `capture/llm_explorer.py`, script action `explore_llm`, CLI
  `--explore N --goal`. Generic Claude call in `llm/client.py` (API or Agent SDK; inside Playwright's
  sync API the Agent SDK runs in a thread, otherwise `asyncio.run` fails). Pitfalls seen on
  Wikipedia: the search field is recreated on click (type via keyboard, not via the locator); links in
  unrendered sections have a box but don't receive the mouse (`checkVisibility`); menus are checkboxes.
  Twitch: 18 → 145 GraphQL operations, 45 → 177 types (output in `out/twitch-explore/`). 98 tests.
- "Explore with Claude" button in the extension (2026-12-21): `extension/explore.js` observes via
  `Page.createIsolatedWorld` + `Runtime.evaluate` (snapshot script comes from serve: single source) and acts with
  `Input.dispatchMouseEvent/KeyEvent`; decision and rules in `serve.py` `/explore/start|step` using
  `capture/llm_explorer.ExploreState` (the same brain as `--explore`). Only closes tabs opened during the
  explorer's action (`status.acting`), never the user's. Real Twitch: 12 actions → 144 operations. 99 tests.
- English (2026-12-21): the whole project was translated at the user's request (code, output, extension UI,
  docs, tests). Kept in Portuguese on purpose: `nyt_capture.py`, the Portuguese words in DENY_RE/SEARCH_RE/
  DEFAULT_BANNERS (they match Portuguese page text), demo-site link "segredo". README has an intro +
  `docs/images/` (architecture.svg, report/popup screenshots; regenerate from twitch.har/wikipedia.har with
  Playwright, popup via `page.route` + mocked `chrome`) and a Mermaid diagram of the explorer.
- Prompt-injection hardening (2026-12-21): account data (name/login/e-mail/phone from `/me`, `whoami`,
  `currentUser`, `viewer`... responses) is masked like secrets in `load_capture` (`core/har.py`
  `account_values`/`scrub_values`, whole words, values only) and replaced by `[you]` in the explorer prompt
  (`ExploreState.add_response/redact`, plus `[email]`, `[phone]`, masked link queries). The extension sends
  JSON responses to serve for this (`respLog`, never forwarded to Claude) and reloads the tab once at explore
  start if the recording began on an already loaded page (otherwise /me was missed: caught by the test).
  `report.html` escapes the embedded OpenAPI JSON (`_script_json`; a `</script>` in a response used to run
  JS in the report). Swagger UI is vendored in `core/vendor/swagger-ui` (5.36.0, sha512 in VERSION) and copied
  to `out/<dir>/assets/`; no CDN. 103 tests.
- Code review by ChatGPT (`docs/CODE_REVIEW_2026-12-21.md`, pushed by the user): all 12 findings reproduced
  and fixed the same day, tracker updated in the doc; regression tests in `tests/test_review_*.py`. Pitfall:
  masking whole subtrees under sensitive keys made the old name regex dangerous (`auth` matched `author`,
  `session` matched `sessions`), so it was tightened. Explorer search now needs a real search field
  (checked: Twitch and Wikipedia still OK). `test_llm_explorer_safety_and_actions` flaked once in ~9 full
  runs (timing). 184 tests.

- Branding: use Endpoint Atlas in display text, `endpoint-atlas` for the CLI and technical slugs, and `endpointAtlas` for the extension's JavaScript hooks. Older saved session and OAuth files are read as a compatibility fallback; new files use the new directory. Historical review links and screenshots are retained as evidence.
- `ask` (2027-01-01, branch `feature/ask`): `llm/ask.py`, CLI `ask <url|har> "question"`. Claude picks captured endpoints +
  parameters (`build` validates, `http_send` sends, responses masked before the prompt). Reads only. Tests: `tests/test_ask.py`
  with a scripted `decide`. Run for real on 2027-01-01 with Claude: crates.io (all figures matched its API) and Docker
  Hub (pulls and stars of 3 images matched). Docker Hub taught two things: React Router `.data` responses are one flat
  indexed list (`unflatten` rebuilds them before masking and `keep`), and field names may contain dots (`keep_fields`
  matches real keys). A `keep` that matches nothing is reported, never returned as an empty response.
