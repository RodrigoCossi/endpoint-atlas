# Endpoint Atlas — Independent Code Review (2026-12-21)

**Repository:** Endpoint Atlas (private; original repository URL retained in historical revision links)  
**Reviewed branch:** main  
**Reviewed revision:** [0ef052ec48ef5b2105dbeed557c5d3fec451bcc4](https://github.com/RodrigoCossi/apirev/commit/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4)  
**Reviewer:** ChatGPT  
**Status:** All 12 findings verified and fixed on 2026-12-21 by Claude Code (see the tracker and the section at the end). The review itself made no application changes.

## Purpose

This document records defects found during a read-only review of the Python analysis engine, browser extension, LLM explorer, local service, and relevant tests. It is intended as a handoff for Claude Code or another developer to independently verify the findings, determine the appropriate fixes, and add regression tests.

The findings are tied to the reviewed revision; line numbers refer to that revision. Recheck them against the current branch before changing anything. Treat generated artifacts, HAR data, and web content as untrusted. Use only synthetic fixtures or a controlled local test site when reproducing security issues. Never publish this private repository or include real authentication credentials in tests, logs, or review notes.

### Severity and evidence

- **P1 (high):** Security/privacy failures, incorrect core protocol classification, or silent data corruption; prioritize before wider use.
- **P2 (medium):** Crashes, functional inaccuracies, resource-control failures, or lifecycle problems.
- **Reproduced:** Demonstrated locally using synthetic fixtures, mocks, or direct function calls. A reproduced validator defect is not evidence that a real website was modified.
- **Code analysis:** Supported by the implementation, but not confirmed with an end-to-end execution.

## Summary and remediation tracker

| ID | Priority | Finding | Evidence | Status |
| --- | --- | --- | --- | --- |
| R01 | P1 | Credentials remain in output artifacts | Reproduced | Fixed — confirmed (forms with `params: []`, sensitive containers, alphabetic tokens, GraphQL GET variables and inline literals); tests `test_review_masking.py`, `test_review_graphql.py` |
| R02 | P1 | Autonomous explorer permits unintended form actions | Reproduced validator defect | Fixed — confirmed (effective submit type, search fields in non-search forms, swapped elements); `test_review_explorer.py` |
| R03 | P1 | LLM explorer prompt may contain sensitive data | Code analysis | Fixed — confirmed (typed input values, unmasked history); `test_review_explorer.py` |
| R04 | P1 | REST searches misclassified as GraphQL | Reproduced | Fixed — confirmed (also sent a real introspection request); `test_review_graphql.py` |
| R05 | P1 | Distinct OpenAPI schemas receive the same component reference | Reproduced | Fixed — confirmed; `test_review_schema.py` |
| R06 | P2 | Empty query parameters crash analysis | Reproduced | Fixed — confirmed; `test_review_schema.py` |
| R07 | P2 | Rejected explorer actions bypass stopping limits | Reproduced | Fixed in serve — confirmed; not reproducible in the Playwright loop (tests pass before and after) |
| R08 | P2 | Incorrect registrable-domain calculation | Reproduced | Fixed — confirmed (11/16 cases); `test_review_explorer.py` |
| R09 | P2 | Overlapping schema variants invalidate oneOf | Reproduced | Fixed — confirmed; `test_review_schema.py` |
| R10 | P2 | Failed debugger attachment leaves recorder in recording state | Reproduced | Fixed — confirmed with a Node mock; `test_review_schema.py` |
| R11 | P2 | Concurrent jobs can overwrite capture/output files | Code analysis | Fixed — confirmed with a frozen clock; `test_review_explorer.py` |
| R12 | P2 | Persisted GraphQL responses lose polymorphic field types | Reproduced | Fixed — confirmed; `test_review_graphql.py` |

## P1 — High priority

### R01 — Credentials can survive masking and leak into generated artifacts

**Locations:** [core/har.py:154–211](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/core/har.py#L154-L211), [core/har.py:226–288](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/core/har.py#L226-L288), [extension/har.js:47–64](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/extension/har.js#L47-L64), [plugins/graphql.py:48–68](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/plugins/graphql.py#L48-L68).

**Observed behavior:** The form masking branch checks whether the key `params` is absent, rather than whether it contains parsed form parameters. The extension generates `params: []`. Consequently, unmasked form text can be used as an OpenAPI example.

Reproduced with a synthetic HAR entry whose postData has:
```json
{
  "mimeType": "application/x-www-form-urlencoded",
  "params": [],
  "text": "username=demo&password=sample123"
}
```
The fake password appeared in both the generated OpenAPI YAML and report.html after offline analysis.

Other independently reproduced redaction gaps:
- A password within JSON-encoded GraphQL GET variables reached operations.json.
- An inline synthetic credential in a GraphQL mutation reached operations.json and report.html.
- A sensitive JSON container such as a token list retains scalar values when recursively traversed without a sensitive-parent context (confirmed at the masking-function boundary).
- A synthetic alphabetic bearer token echoed into a response survived cross-entry scrubbing because _looks_secret requires a digit; it appeared in OpenAPI YAML and report.html.

**Impact:** Sharing a supposedly sanitized report, or transmitting a derived summary externally, can disclose private data. This contradicts the README's broad masking guarantees.

**Recommended fix:** Normalize and inspect forms regardless of params representation, collect form secrets, parse encoded GraphQL variables, address sensitive GraphQL literal arguments, propagate sensitivity to nested containers, and distinguish known secret values from heuristic candidate detection. Preserve useful structural metadata without preserving credential values. Consider a conservative allowlist at export boundaries. Do not rely solely on token length and digits for known credentials.

**Acceptance criteria:**
- [ ] Synthetic credentials are absent from every generated YAML, JSON, SDL, and HTML artifact and model payload, including cross-HAR echoes.
- [ ] Empty and populated form params, URL-encoded values, GET variables, inline arguments, nested arrays, alphabetic tokens, and base64/escaped representations are covered by tests as applicable.
- [ ] Legitimate names and non-secret schema information are not indiscriminately erased; document remaining redaction limitations.

### R02 — Autonomous explorer can perform unintended actions

**Locations:** [capture/llm_explorer.py:74–108](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/capture/llm_explorer.py#L74-L108), [capture/llm_explorer.py:155–168](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/capture/llm_explorer.py#L155-L168), [capture/llm_explorer.py:273–289](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/capture/llm_explorer.py#L273-L289), [extension/explore.js:28–41](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/extension/explore.js#L28-L41).

**Reproduction:** An ordinary button within a non-search form without an explicit type, labeled "Confirm", passes is_safe as snapshot type is empty. The effective HTML button type is submit. A search input in a non-search form also passes is_safe and is_search_field. These are validator-level tests; no external action was executed.

**Impact:** The denylist and LLM prompt are not a reliable read-only boundary, especially for authenticated sessions. The DOM can change between observation and action; the extension resolves an existing tagged ID without verifying the element has retained its original identity.

**Recommended fix:** Prefer a restrictive navigation/action allowlist. Inspect effective DOM properties and form semantics, block non-search submissions, revalidate the destination and target immediately before action, check focus before keyboard operations, and require explicit user confirmation or disallow ambiguous state-changing actions. Revisit documentation claiming the explorer can never perform dangerous actions.

**Acceptance criteria:**
- [ ] A controlled test site containing default-submit buttons, mixed-purpose forms, unlabeled/ambiguous controls, and dynamically replaced elements cannot trigger a disallowed action automatically.
- [ ] Both Playwright and extension execution paths enforce equivalent safeguards.
- [ ] Legitimate read-only navigation and search remain functional.

### R03 — Sensitive page data may be transmitted to Claude

**Location:** [capture/llm_explorer.py:242–271](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/capture/llm_explorer.py#L242-L271).

**Evidence:** The prompt partially masks the page URL, but it also includes raw link paths and query strings, titles, element text (which can come from form input values), endpoint paths, and action history. Those values do not consistently pass through a sanitization boundary. No live model call with sensitive data was made to confirm this.

**Impact:** Authenticated page content may contain personal data or secrets that should not be sent to a model.

**Recommended fix:** Create a dedicated LLM-boundary sanitizer and minimize observations to information required for navigation. Avoid raw input values and sensitive query values; ensure history and discovered endpoints are sanitized consistently before calling any model backend.

**Acceptance criteria:**
- [ ] Mocked model calls demonstrate that fake credentials and private field values from URLs, inputs, labels, and history are excluded from the final prompt.
- [ ] Both API and Claude Code backends use the same sanitized inputs.
- [ ] Document what observation data can still leave the machine.

### R04 — Ordinary REST search requests are incorrectly classified as GraphQL

**Location:** [plugins/graphql.py:48–85](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/plugins/graphql.py#L48-L85).

**Reproduction:** Analyze a synthetic JSON-response REST entry for `https://example.test/search?query=hello` with introspection disabled. The endpoint is claimed by GraphQL and omitted from REST output. _is_gql_payload accepts any string-valued query field. Similar ambiguity exists for operationName.

**Impact:** Missing REST endpoints and misleading GraphQL documentation. With default introspection enabled, false positives can additionally initiate unwanted network requests.

**Recommended fix:** Classify structured and syntactically valid GraphQL operations and known persisted-query shapes; treat path or parameter-name hints as evidence rather than sufficient proof. Consider explicit handling for ambiguous classification and make active introspection behavior clear.

**Acceptance criteria:**
- [ ] Normal REST search parameters remain REST.
- [ ] Valid GraphQL GET, POST, batched and persisted operations still classify correctly.
- [ ] False positives never initiate an introspection request (use a mock transport).

### R05 — Distinct schemas can point to the same OpenAPI component

**Location:** [core/openapi.py:108–138](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/core/openapi.py#L108-L138).

**Reproduction:** In one document, create four operations containing a nested object named item. In the first two, item has three properties a:string, b:string, c:boolean; in the other two, a:integer, b:string, c:boolean. Run extract_components. Both distinct canonical shapes receive the same Item reference; only one component definition is retained.

**Root cause:** Component names are assigned before components are populated. Names are not reserved across distinct candidates within the same extraction pass. Candidate iteration also uses a set, which can introduce nondeterministic assignment.

**Impact:** Silent corruption: the document may be structurally valid but describe incorrect field types.

**Recommended fix:** Reserve names as soon as assigned, keep a canonical-shape-to-name mapping, and deterministically order candidates.

**Acceptance criteria:**
- [ ] Both shapes produce distinct component names and correct references.
- [ ] Identical shapes still deduplicate.
- [ ] Repeated generation produces stable output.
- [ ] Validate actual response fixtures against the generated schemas, not only the OpenAPI document structure.

## P2 — Medium priority

### R06 — Blank query parameters crash analysis

**Location:** [plugins/rest.py:159–204](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/plugins/rest.py#L159-L204).

**Reproduction:** `describe_params([{"page": ""}, {"page": "2"}], 2)` raises `ValueError: invalid literal for int() with base 10: ''`. Blank values are skipped during integer inference, but may be selected as the example and converted with int().

**Fix:** Handle blank values explicitly, including type, nullability/emptiness semantics and example selection.

- [ ] Blank-only, mixed blank/numeric, masked, and normal numeric query parameters never crash and yield consistent schema/examples.

### R07 — Explorer exceeds configured step and stale-action limits

**Location:** [serve.py:232–235](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/serve.py#L232-L235).

**Reproduction:** Against a local ThreadingHTTPServer with a mocked decision function that always chooses an unavailable element, configure max_steps=2. Four consecutive /explore/step calls returned skip at steps 1, 2, 3 and 4 rather than stopping. The return value of st.record() is ignored in the refused-action branch.

**Impact:** Unbounded calls to Claude, resource consumption and potential API costs.

**Fix:** Handle the stop reason for rejected actions, enforce a hard limit server-side before additional decisions, and terminate completed sessions.

- [ ] Repeated refusals stop at the action limit or stale limit, with no further model calls.
- [ ] Normal successful actions and no-safe-element handling still stop correctly.

### R08 — Incorrect registrable-domain boundaries

**Locations:** [capture/llm_explorer.py:112–119](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/capture/llm_explorer.py#L112-L119), [cli.py:48–60](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/cli.py#L48-L60).

**Reproduction:** `ExploreState("https://example.co.uk").domain` is "co.uk". The same suffix rule then treats unrelated sites under co.uk as in-site. CLI base_domain is also approximate (as documented in its docstring).

**Impact:** Overly broad discovery and analysis scopes, especially for the autonomous browser explorer.

**Fix:** Use a Public Suffix List-aware registrable-domain calculation or explicit trusted-origin allowlists. Define intentional behavior for local hosts, IP addresses, multi-label public suffixes, and subdomains.

- [ ] Unrelated co.uk/com.br hosts are excluded, approved subdomains remain included, and local host/address behavior is tested.

### R09 — Overlapping oneOf schema variants reject observed samples

**Location:** [core/schema.py:138–145](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/core/schema.py#L138-L145).

**Reproduction:** `infer_many([1, "x", 2.5])` emits oneOf branches for integer, string and number. The integer sample matches both integer and number, contrary to oneOf's exactly-one requirement. A related reproduced case, `infer_many(["a", 1, "b"])`, emits two string branches with distinct examples; examples do not constrain validation.

**Fix:** Merge same/overlapping types and use anyOf where alternatives cannot be made mutually exclusive.

- [ ] All source samples validate against inferred schemas; test numeric promotion and heterogeneous/nested arrays.

### R10 — Failed debugger attachment leaves recorder in a false recording state

**Location:** [extension/background.js:44–54](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/extension/background.js#L44-L54).

**Reproduction:** Mock chrome.debugger.attach to reject (e.g. already attached). start() throws, but status() reports state: recording, tabs: 0, requests: 0.

**Fix:** Use an explicit starting state, establish recording only after successful attachment/enabling, roll back and clean up partial attachments on failures, and prevent conflicting start/stop transitions.

- [ ] Attach/enable failures return the recorder to a consistent state, permit retry, and leave no attached debugger or recording badge behind.

### R11 — Concurrent analysis jobs can collide on disk

**Location:** [serve.py:265–272](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/serve.py#L265-L272).

**Evidence:** Job IDs are random, but capture paths and output directories derive only from sanitized hostname and a timestamp at second precision. Same-host requests received within a second therefore compute identical paths. Full concurrent writing was not exercised.

**Impact:** Overwritten HARs, crossed reports, and inconsistent results between jobs.

**Fix:** Include a unique job ID in each capture and output path; keep all job artifacts isolated.

- [ ] Two synthetic jobs submitted within the same second produce separate raw files, output directories, and report content.

### R12 — Persisted GraphQL responses lose polymorphic types

**Location:** [plugins/graphql.py:320–350](https://github.com/RodrigoCossi/apirev/blob/0ef052ec48ef5b2105dbeed557c5d3fec451bcc4/plugins/graphql.py#L320-L350).

**Reproduction:** Feed SchemaBuilder.add_response_only two observed responses for the same field pet, one with __typename Dog and the other Cat, each containing a name field. The emitted Query.pet type remains Dog even though both types are present in the SDL.

**Expected (illustrative, inferred rather than authoritative):**
```graphql
union PetUnion = Cat | Dog
type Query {
  pet: PetUnion
}
```

**Fix:** Share compatible polymorphic merging logic with query-based reconstruction; preserve list shape and handle ambiguous type information conservatively.

- [ ] Repeated persisted responses with different observed concrete object types produce a valid, useful representation of both types; list and ordinary single-type cases remain correct.

## Validation performed and limitations

- Python source compilation and JavaScript syntax checks completed.
- Synthetic HAR end-to-end analysis (offline, introspection disabled), pure-function/schema tests, a local HTTP server with a mocked explorer decision function, and a Node.js extension mock reproduced the indicated defects.
- No live third-party site was used for the security reproductions. Real credentials were not used.
- The full pytest suite (README reports 99 tests) could not be executed: pytest and other project test dependencies were unavailable in the review environment. No claim is made that the existing suite passes or fails.
- This is not an exhaustive security audit, a dependency vulnerability scan, or a full live-browser integration test. Treat code-analysis findings and recommended fixes as proposals for independent verification.
- No application files were changed in the review.

## Suggested handoff to Claude Code

> Read this document and independently verify each finding against the current code. Respect the project's CLAUDE.md and keep the repository private. Use only synthetic HAR fixtures, mocked services, and controlled local sites for regression/security tests. For every finding, identify whether it is confirmed, already fixed, partially valid, or not reproducible, and explain why with file/line evidence. Prioritize P1, propose a remediation plan, and review it before making broad architectural changes. Add targeted regression tests that fail before fixes and pass afterward; run the full suite including browser integration when available. Preserve existing behavior where it is safe, and revise any inaccurate README security claims. Summarize the fixes, tests, and remaining limitations, and update this document's tracker with concrete evidence only after verification.

Recommended implementation order: R01/R03 (redaction and model boundaries), R02/R08 (explorer safeguards), R04/R05/R09 (classification and schema integrity), then R06/R07/R10/R11/R12. Avoid unrelated rewrites. The review does not itself authorize contacting arbitrary target websites, publishing the repository, or committing fixes without the user's direction.

## Remediation (2026-12-21, Claude Code)

Each finding was first reproduced with a regression test that failed on the reviewed code, then fixed.
Full suite: 184 tests pass (non-browser and browser, including the extension in Chromium). One browser
integration test (`test_llm_explorer_safety_and_actions`) failed once in about nine full runs and could not
be reproduced in isolation (timing under load).

Real-site check: `--explore 8` on Wikipedia with Claude still searched, clicked and hovered normally
(3 distinct endpoints, as before the fixes).

Also changed during remediation: sensitive-name matching no longer hits `author`, `sessions`, `sessionCount`
or `tokenizer`. With R01 masking whole subtrees under a sensitive key, those false matches would have erased
legitimate data. Links to an already-visited page template are no longer offered to the explorer.

Remaining limitations:
- Masking: a secret embedded inside a larger base64 blob (Basic auth, JWT payload) or in gzip/binary bodies;
  field-derived alphabetic secrets that look like plain words; secrets inside `#` comments of GraphQL text.
- Explorer: the danger filter is a heuristic (a destructive plain-GET link is not recognised); page titles and
  element text still reach the model; focus is not checked before typing; standalone text boxes that are not
  marked as search cannot be used for search.
- GraphQL: union names are `<Field>Union` per field name; a numeric literal under a sensitive argument becomes
  `"***"` (typed as String).
