# Endpoint Atlas

**AI-Powered API Reverse Engineering and Security Reconnaissance Toolkit**

**Turn any website into documented APIs: browse it, and Endpoint Atlas writes the spec.**

<p align="center"><img src="docs/images/architecture.svg" alt="Endpoint Atlas architecture: capture → HAR → masking → plugins → OpenAPI, GraphQL SDL, AsyncAPI, .proto, HTML report" width="100%"></p>

## Why it exists

Most of the web runs on APIs that were never documented in public. The page you see is a client:
behind it, the browser talks to REST endpoints, a GraphQL server, a WebSocket, sometimes binary
gRPC-web. If you want to build an integration, write tests, monitor a competitor's public data,
audit what a site sends about you, or just understand how something works, the usual answer is hours
in the DevTools Network tab, copying requests one by one and guessing at the schema.

Endpoint Atlas does that work for you. You (or a robot, or Claude) use the site normally; Endpoint Atlas records
every request and response and **reconstructs the API from the traffic**:

| Problem | What Endpoint Atlas gives you |
|---|---|
| "Which endpoints does this site call, and with what parameters?" | An **OpenAPI 3** file per host: paths with `{id}` templates, query/body parameters, which are fixed and which vary, enums, formats, response schemas with real examples. Opens in Swagger UI, Postman, Insomnia, or any code generator. |
| "It's GraphQL and introspection is turned off." | A **GraphQL SDL** rebuilt from the queries the client sent *and* from the responses, even for persisted queries that only travel as a hash. |
| "Half the data arrives over a WebSocket." | An **AsyncAPI 2.6** document: every message type in each direction, grouped by the field that names it, with schemas. |
| "The bodies are binary protobuf." | A reconstructed **.proto** (field numbers and wire types decoded with no access to the original). It compiles with `protoc`. |
| "The capture is full of my cookies and tokens." | Two-layer **masking**: sensitive headers and fields by name, then every secret value erased wherever it reappears (URLs, bodies, frames). Tested: 0 leaks across Wikipedia and Twitch captures. |
| "I don't know where to click to find all of it." | **Explore with Claude**: the model looks at the page and picks the next click that reveals new endpoints. Safety rules live in code (it never logs out, buys, deletes or posts). |

Everything ends up in a single **HTML report** you can browse and share.

## See it

The screenshots below are historical captures from before the branding update; the displayed application name in those images may differ from the current name.

**GraphQL with introspection refused (Twitch).** 18 operations, 17 of them hash-only persisted queries, typed from the responses:

<img src="docs/images/report-graphql.png" alt="Report: Twitch GraphQL operations" width="100%">

**REST endpoint with inferred parameters (Wikipedia).** Endpoint Atlas knows `limit` never changed across 30 calls and `q` always did:

<img src="docs/images/report-rest-endpoint.png" alt="Report: Wikipedia search endpoint in Swagger UI" width="100%">

**WebSocket messages (Twitch chat).** IRC-over-WebSocket commands, split by direction; the `PASS` token is masked:

<img src="docs/images/report-websocket.png" alt="Report: Twitch WebSocket messages" width="100%">

**The browser extension.** It records while you browse, or lets Claude explore your tab:

<p>
<img src="docs/images/popup-exploring.png" alt="Extension popup while Claude explores" width="300">
&nbsp;&nbsp;
<img src="docs/images/popup-stopped.png" alt="Extension popup after recording" width="300">
</p>

### How "Explore with Claude" works

```mermaid
flowchart LR
    A[Page snapshot<br/>URL, title, numbered<br/>clickable elements] --> B{Safety filter<br/>in code}
    B -- "drops login, logout, buy,<br/>delete, post, off-site,<br/>robots.txt-disallowed" --> C[Claude picks one action<br/>click · hover · search ·<br/>scroll · back · done]
    C --> D[Action is validated<br/>and executed]
    D --> E[New requests recorded<br/>→ how many endpoints<br/>were new?]
    E -- history + novelty --> A
    E -- "6 actions with nothing new" --> F[Stop]
```

Claude chases new page *types* (list, detail, search, profile) rather than repeating one. Measured on
Twitch: 15 actions → **145 GraphQL operations and 177 types**, against 18 operations and 45 types from a
hand-written script.

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

bin/endpoint-atlas run --profile profiles/wikipedia.yaml --har wiki.har --out out/wiki   # capture + analysis
bin/endpoint-atlas capture https://site.com --har site.har                              # default script
bin/endpoint-atlas analyze a.har b.har --out out/ [--domain site.com] [--llm]           # several HARs combined
bin/endpoint-atlas login https://site.com             # you log into the site once, in a window; the session is saved
bin/endpoint-atlas run https://site.com --state site.com --har s.har                    # capture while logged in
.venv/bin/python -m pytest -q            # 99 tests (browser ones: -m "not browser" to skip)
```

Existing saved sessions and the Claude OAuth token are still read from the previous configuration directory if no replacement exists. New sessions and captures use the Endpoint Atlas configuration and cache directories.

## Automatic explorer with Claude (`--explore N`)
```bash
bin/endpoint-atlas run https://www.twitch.tv/directory --explore 15 --har t.har --out out/twitch
bin/endpoint-atlas run https://site.com --explore 20 --goal "search and product pages"
```
At each step Claude receives the page (URL, title, numbered list of clickable elements), the
history (action → how many **new** endpoints it revealed) and the endpoints already seen, and picks an
action: click, hover, search, scroll, go back or stop. It looks for different page *types*
(list, detail, search, profile...) instead of repeating the same one. It stops on its own after 6 actions with nothing
new. With a script (`--profile`), the exploration comes after it.

The rules live in the code, not only in the prompt (the page text is third-party): login/logout,
purchase, payment, publish, send, follow, delete, report, settings and account never even reach the
list; only search fields are filled in; nothing outside the domain or disallowed by robots.txt; new
tabs are closed. Uses the same backend as `--llm` (API or Claude Code subscription).

Measured on 2026-12-21: Twitch, 15 actions → 145 GraphQL operations and 177 types in the schema (the
manual script gave 18 operations and 45 types); Wikipedia → the same 3 endpoints as the script (its API is small).

## Ask a question (`ask`)
```bash
bin/endpoint-atlas ask https://shop.example "what does the cheapest ticket cost in each city?"
bin/endpoint-atlas ask capture.har "which events are under 30 euros?"     # reuse a capture, no browser
```
Endpoint Atlas explores the site to find the right endpoints, then Claude picks which of them to call, with
which parameters, until it can answer. You get a short answer, a table, the calls it rests on, and `out/answer.json`.
Numbers that do not appear in any response are flagged.

The rules live in the code:
- Claude picks a captured endpoint and fills in its parameters. It never writes a URL, a header or a GraphQL query.
- Reads only: REST `GET` and GraphQL operations known to be a `query`. Hash-only GraphQL operations are left out,
  since a hash does not say whether it changes anything, and so are paths that look like actions (`/cart/add`).
- Your tokens and cookies are added to the call by the code; Claude sees `***`.
- robots.txt is respected, redirects are not followed, calls are spaced out and capped (`--max-calls`, default 60),
  and it stops after 3 refusals in a row (401, 403, 429).

Limits: it can only answer from endpoints the capture saw. If something is missing it says so; capture that part of
the site (`--explore`, or the extension) and ask again. REST `POST` searches are not supported yet.

## Browser extension (you browse, it records)
`extension/` is a Chromium/Chrome extension (Manifest V3). It records the tab's traffic while
**you** browse, with no automated browser, so it doesn't run into anti-bot checks and works while logged in.

1. `chrome://extensions` → turn on **Developer mode** → **Load unpacked** → choose
   the `extension/` folder in your local clone.
2. In a terminal: `bin/endpoint-atlas serve` (local service on 127.0.0.1:8765).
3. Open the site, click the **Endpoint Atlas recorder** icon → **Record this tab**, browse, **Stop** →
   **Analyze in Endpoint Atlas**. The report opens in a new tab. (Or **Download HAR** and `endpoint-atlas analyze`.)

**Explore with Claude** (popup button, while recording): Claude clicks around your tab looking for
new endpoints, like `--explore`, but in your real browser (logged in, no bot anti-bot checks).
The extension observes the page in an isolated world (the site's JavaScript can't see it) and acts with real
mouse and keyboard; every decision goes through `endpoint-atlas serve`, which applies the same rules as `--explore` before
returning the action. Tabs opened by its clicks are closed; don't touch the tab while it explores.
Measured on Twitch (2026-12-21): 12 actions → 144 GraphQL operations and 2 WebSocket channels.

It uses Chrome's debugger (DevTools protocol, Network domain only): it gets response bodies,
WebSocket frames and the real bytes of binary bodies. That's why Chrome shows the "started
debugging this browser" bar while recording; closing the bar stops the recording. Tabs opened from the
recorded one are included. Chromium/Chrome only (Firefox has no `chrome.debugger` API).
`endpoint-atlas analyze` also reads HARs exported by DevTools ("Save all as HAR with content"),
including WebSocket.

## What ends up in `out/`
- `report.html` — everything on one page: Swagger UI per REST host and, per GraphQL endpoint, schema,
  operations and persisted queries. Opens in any browser, offline: Swagger UI is a pinned local copy
  in `assets/` (no CDN).
- `openapi-<host>.yaml` — valid OpenAPI 3.0.3 (checked with `openapi-spec-validator` in the tests);
  repeated objects become `components/schemas` + `$ref`.
- `asyncapi-<host>.yaml` — WebSocket: one channel per URL, messages per direction grouped by the
  type field (`type`, `op`, `event`, `method`...) or by the command in text protocols (IRC, STOMP).
- `grpc-<host>.proto` — gRPC-web: services and methods from the path, messages decoded without a schema
  (real field numbers and wire types; invented `field_N` names). Compiles with `protoc`.
- `graphql-<endpoint>/` — `schema.graphql` (introspection) or `schema.partial.graphql` (reconstructed),
  `operations.json`, `persisted_queries.json`.
- `summary.json`; `llm_review.json` with `--llm`.

## What it infers
- **Paths**: `/articles/123` → `/articles/{articleId}`; numbers, UUIDs, hashes, tokens and slugs;
  paths that differ only in one segment (≥ 3 variants) become a template.
- **Schemas**: optional and nullable fields, `format` (date-time, date, uri, email, uuid, ipv4), `enum` for
  few repeated values, ID-keyed maps as `additionalProperties`, real examples (shortened).
- **Parameters**: fixed × variable × seen once; JSON and form bodies.
- **Multi-purpose endpoints**: `api.php?action=…`, JSON-RPC `method` — each value documented as a variant.
- **Authentication**: `Authorization: Bearer/Basic/…` and API keys become `securitySchemes`.
- **GraphQL**: introspection when allowed; otherwise, schema reconstructed from the queries **and the responses**
  (hash-only persisted queries still reveal types and fields, marked `# ← from response`).
- **`--llm`** (Claude Sonnet): descriptions, parameter names and templates for paths seen once.
  Without an API key, it uses the Claude Code subscription (token from `claude setup-token` in
  `~/.config/endpoint-atlas/claude-oauth-token`). The model receives only a secret-free summary and has no tools.

## Capture
YAML script: `goto`, `scroll`, `click`, `fill`, `follow_links` (really clicks: SPAs only call the API
on internal navigation), `hover_links` (previews and menus), `dismiss_banners` (declines consent),
`pause`. WebSocket: frames go to `<har>.ws.json`; binary request bodies (Playwright's HAR
mangles them) to `<har>.bodies.json` — both are read together with the HAR. Respects `robots.txt` on navigations (`--ignore-robots` to override). `run` analyzes only the
site's domain (`--all-hosts` turns this off).

**Logged-in session**: `endpoint-atlas login <url>` opens the browser; you log into the site and close the tab. Cookies and
localStorage are stored in `~/.config/endpoint-atlas/state/<domain>.json` (mode 600, outside the repository);
`capture`/`run --state <name>` reuse them. Emails in responses become `user@example.com` in the examples.

## Security and limits
- Secrets become `***` in two layers: by name (headers, cookies, query, JSON) and by value
  (the same token reappearing anywhere), including in WebSocket frames (JSON nested in a
  string, IRC's `PASS oauth:…`, STOMP's `passcode:`). `*.har`, `*.ws.json`, `*.bodies.json` and `out/`
  never go into git.
- Logged-in captures: the logged-in user's name, login, e-mail and phone are found in "current user"
  responses (`/me`, `/whoami`, `currentUser`, `viewer`...) and masked everywhere too (URLs, examples,
  frames), so they don't end up in the generated files or in what Claude reads.
- **Prompt injection.** Web pages are untrusted: a site can write text meant to hijack the AI. Defences,
  all enforced in code rather than in the prompt:
  - Claude runs with no tools (no shell, files or network) and can only answer in a fixed format (one of six
    actions on a numbered element); every answer is validated before it runs.
  - Elements that look dangerous (login/logout, buy, pay, delete, post, settings, account) never reach it;
    neither do submit buttons outside search forms (a `<button>` with no type inside a form counts as submit).
  - It only types into real search fields, never leaves the site (public-suffix aware: `example.co.uk` is not
    all of `co.uk`) and respects robots.txt. Right before acting, the element is checked again: if the page
    swapped it for something else, the action is cancelled.
  - It never sees cookies or tokens; account data, e-mails, phone numbers, typed input values and sensitive
    URL parameters are replaced by `[you]`, `[email]`, `[phone]`, `***`.
  - Refused actions count toward the step limit, so a page can't make it loop forever.

  Limits: the danger filter is a word list plus form semantics, not a guarantee. A destructive action behind
  an innocent-looking link (a plain `GET /delete?id=1`) would not be recognised. Page titles and link/button
  text still go to Claude. Use `--explore` on accounts you can afford to touch, and prefer recording while you
  browse yourself for sensitive accounts.
- `report.html` escapes everything that came from the site (including the OpenAPI JSON embedded in
  its script), so a response can't run JavaScript in the report.
- Sites with anti-bot protection (e.g. DataDome on nytimes.com) block the automated browser; the capture
  detects it, warns and stops. Endpoint Atlas does not bypass these protections.
- New API type = new module in `plugins/` with `@register`, `priority`, `detect/ingest/emit`.
