# Implementation Tasks

Status: MVP implementation is complete except the separately authorized live publication check.

## Task audit

- Audit date: 2026-12-23
- Completed MVP implementation tasks: 56
- Completed multi-agent implementation tasks: 8
- Completed documentation audit tasks: 3
- Open MVP tasks: 1
- Open multi-agent implementation tasks: 1
- Deferred extensions (X01-X08): 8 open and excluded from MVP scope
- Live publication authorization: not granted

The 56 completed implementation checkboxes correspond to implemented and verified unit, integration, browser,
or demo work. The dedicated `pr_reviewer_test` PostgreSQL database is initialized and all 270
backend tests pass. The only open MVP item is H07, which requires separate authorization for a
live GitHub write to a designated test PR.

Use `[ ]` for open and `[x]` for done. For active/blocked work, retain the open checkbox and append `IN PROGRESS` or `BLOCKED: reason`. Complete phases in order unless an explicit dependency permits independent work. The acceptance statement after each task defines done.

## Phase 0 — Blueprint

- [x] D01 Draft README: overview, stack, planned setup/run/check commands, and current project status.
- [x] D02 Draft PRD: users, features, scope, flows, limits, and release criteria.
- [x] D03 Draft architecture: components, graph, persistence, APIs, retrieval, and publication handling.
- [x] D04 Draft AGENTS: conventions, constraints, commands, and verification expectations.
- [x] D05 Draft this backlog with implementation work left open.
- [x] D06 Update ARCHITECTURE.md for the implemented single-agent workflow and the distinct planned multi-agent architecture.
- [x] D07 Update PRD.md to distinguish implemented review behavior from planned specialist, aggregation, critic, and publication-verification requirements.
- [x] D08 Update TASKS.md to preserve MVP status and add explicit open multi-agent implementation tasks.

These checkmarks mean the draft documents exist, not that implementation or product validation has happened.

## Phase 1 — Project foundation

Dependency: Phase 0.

- [x] S01 Create the backend package and editable installation. Acceptance: `app` imports from the repository root in the documented environment; Python 3.12 is declared.
- [x] S02 Scaffold React/TypeScript/Vite/Tailwind. Acceptance: development server, lint, typecheck, unit-test, build, and e2e script names match README.
- [x] S03 Select compatible dependencies and generate Python/npm lockfiles. Clean Python 3.12 and npm installs were verified.
- [x] S04 Add `.env.example`, typed settings, and `.gitignore`. Acceptance: secrets are ignored; required configuration and numeric/model capacity limits validate at startup; publishing defaults to false.
- [x] S05 Add native local PostgreSQL configuration and backend database sessions. Readiness was verified on an isolated PostgreSQL 18 instance; the operator must configure credentials for the existing server.
- [x] S06 Add structured logging, redaction, liveness/readiness, and local origin/host controls. Acceptance: credentials stay out of errors/logs and disallowed browser mutation origins are rejected.
- [x] S07 Configure backend/frontend checks and CI. The CI workflow provisions PostgreSQL 18 and initializes the isolated test database; backend and frontend commands are configured. Hosted CI execution remains external to this local workspace.

## Phase 2 — Persistence and durable execution

Dependency: Phase 1.

- [x] P01 Implement application models and first migration from ARCHITECTURE. Verified initial upgrade, repeat upgrade, schema comparison, and a constraint test on isolated PostgreSQL 18.
- [x] P02 Integrate PostgreSQL checkpointer and `python -m app.cli init-db`. Verified twice on a fresh isolated PostgreSQL 18 database and exercised checkpoint write/read/delete.
- [x] P03 Implement review/job repositories and transactional submission. Verified commit and rollback after both inserts against isolated PostgreSQL 18. URL validation and the HTTP endpoint remain in G01 and U01.
- [x] P04 Implement job claiming, leases, heartbeat, and per-thread serialization. The worker implements leased claims, heartbeat renewal, per-thread advisory locking, and fenced dispatch; isolated PostgreSQL tests pass 73/73.
- [x] P05 Implement durable events and SSE replay. PostgreSQL tests verify reconnect cursor replay, retention-gap reset and no repeat scheduling; a read-only snapshot endpoint supports reset recovery. Production workflow events and dashboard reset handling remain in L04–L08 and U03; additional browser replay coverage remains.
- [x] P06 Implement status/checkpoint reconciliation. Fenced graph execution, save-local replay, checkpoint recovery, lease loss, and status reconciliation are implemented and covered by the isolated PostgreSQL suite.
- [x] P07 Implement cooperative cancellation and local deletion. Cancel/delete APIs, fenced cancellation, retryable deletion, unresolved-publication guards, and dashboard flows are implemented and tested.

## Phase 3 — GitHub snapshots and context

Dependency: P01–P04. Use recorded HTTP fixtures initially.

- [x] G01 Implement canonical PR URL parsing and allowlisted GitHub client. URL normalization, unsafe inputs, redirects, bounded responses, and credential containment are tested with fake HTTP. This read-only foundation is independent of the remaining P04 graph wiring; public-repository verification and snapshot capture remain in G02.
- [x] G02 Fetch PR metadata, capture base/merge-base/head and fork identities. Fake HTTP fixtures verify fork/same-repository comparisons, public-only validation, pinned revisions, and movement detection. A lease-fenced acquisition graph foundation now persists snapshot metadata; production graph wiring remains in L04.
- [x] G03 Fetch paginated changed files and enforce PR-wide file/diff limits. Fake HTTP tests cover pagination, missing/duplicate/extra pages, file and diff limits, unsafe paths, missing patches, and snapshot movement. Patch completeness and actual changed-line mapping remain in G04.
- [x] G04 Parse patches and location maps. Fixture tests cover additions, deletions, renames and forks, hunk boundaries, missing patches, and incomplete or inconsistent diffs. Patch completeness is a metadata consistency check, not independent verification against source blobs; blob retrieval remains G05.
- [x] G05 Retrieve bounded source blobs with cache and numbered ranges. Fake-GitHub and isolated PostgreSQL tests cover pinned changed-file evidence, durable binary/oversized/unavailable outcomes, retry, budgets, cancellation and lease fencing. Related-file retrieval and production graph integration remain in G06/G07 and L04; the broader Playwright workflow remains in V01.
- [x] G06 Implement bounded tree/path discovery and cached-text search. Fake-GitHub and isolated PostgreSQL tests verify pinned directory listings, truncation, excluded links, cached-only search scope, budgets, fork/revision isolation and cancellation. Production graph tool integration remains L04; this does not provide whole-repository search.
- [x] G07 Implement Python scope selection and related-file heuristics. Fixture tests cover changed functions, local helpers, discovered import/test candidates, renamed old-side files, skipped content, and patch/source mismatches without executing repository code. These are bounded heuristics, not a complete call graph; fetching related candidates and production graph integration remain L04.
- [x] G08 Verify snapshot consistency and GitHub error handling. Fake GitHub tests cover movement detection, sanitized rate-limit/permission/transient classification, bounded opt-in retries and per-attempt budget/cancellation checks. The worker, source cache, API and dashboard preserve safe failure categories; automated tests use fake HTTP and isolated PostgreSQL. Live GitHub and browser checks were not run.

## Phase 4 — Model adapter and review graph

Dependency: Phase 2 and G02–G07.

- [x] L01 Define typed graph state, finding/evidence schemas, and provider interface. Typed Pydantic contracts, runtime-only provider messages, strict tool schemas, and checkpoint-safe graph state are implemented.
- [x] L02 Implement initial configurable model adapter and deterministic fake. A hash-locked LangChain adapter targets Groq's OpenAI-compatible API, and a scripted fake exposes tool proposals, structured output, timeouts and usage; fake-client tests cover pairing and malformed results. A small repository-free live Groq diagnostic confirmed account access and a tool-call response for the selected model; it did not verify review quality.
- [x] L03 Implement centralized budgets. Admission, reservation, token/byte/tool/model/time accounting, and sanitized exhausted-budget outcomes are implemented and tested.
- [x] L04 Implement snapshot/scope/context nodes and read-only tools. Registered retrieval/context subgraphs and bounded read-only tool dispatch are implemented and covered by composed-graph and adversarial tests.
- [x] L05 Implement structured review node and evidence requests. The production graph requests bounded context, sends untrusted-content instructions, validates provider output, and handles no-findings/provider failures.
- [x] L06 Implement deterministic finding/evidence/location validation and deduplication. Lease-fenced validation, diff/location grounding, source integrity, evidence-range checks, deduplication, and edit revalidation are implemented and tested.
- [x] L07 Implement bounded context feedback loop and coverage report. Context feedback, partial-coverage reporting, provisional findings, crash recovery, and provider/budget termination are implemented and tested.
- [x] L08 Persist draft and pause with `interrupt()`. The registered graph persists and pauses drafts, resumes decision IDs, preserves replayed decisions, and validates no-findings and feedback coverage.
- [x] L09 Add graph scenario tests. Composed-graph tests with fake GitHub and model responses exercise supported findings and partial recovery, a clean review, unsupported files, malformed model output, exhausted budgets, cancellation during a model call, and provider failures. PostgreSQL tests include checkpoint restart and resume; no live GitHub/model or browser test is implied.

## Phase 5 — Review API and dashboard

Dependency: P03–P07 and L08. UI shells may begin against typed fixtures earlier.

- [x] U01 Implement submit/list/detail/evidence endpoints. Submission validates canonical URLs and atomically queues a review; history is filtered and paginated. Failed or stale reviews can be retried as fresh linked reviews using an idempotency key; unresolved publication blocks retry. Isolated PostgreSQL tests verify review-scoped snapshots, retry concurrency and bounded recorded evidence, including cross-review, stale snapshot, secret path and cache-integrity rejection.
- [x] U02 Build submission and history screens. The dashboard submits a public PR, discloses model-provider data use, displays history in pages of 10 and opens selected reviews. Component tests and fixture-backed Chromium tests cover submission and history selection; backend integration tests cover history pagination.
- [x] U03 Build progress and coverage views. The dashboard displays status, bounded sanitized stage and read-only-tool activity, captured head, partial coverage, captured file sides and source limitations. SSE progress, retention resets and reconnects trigger serialized snapshot refreshes. Isolated database tests cover durable activity events and worker presence; component and fixture-backed Chromium tests cover progress reset, scoped details and escaped paths.
- [x] U04 Build findings and source evidence views. Findings, originals, source locations and bounded evidence are rendered as escaped text. Component tests and a fixture-backed Chromium flow cover evidence retrieval and unsafe text; broader accessibility review remains in U07.
- [x] U05 Implement editing/disposition with optimistic concurrency. The dashboard distinguishes pending, accepted, dismissed, and edited findings; inline edits include severity and retain the original AI draft for comparison only when content differs. Revisioned edits preserve original content and immutable source references; accepted/edited findings remain preview-eligible while dismissed findings are excluded. PostgreSQL tests cover concurrent updates, stale revisions, original preservation, and rejection after a decision; component and fixture-backed Chromium tests cover accept, dismiss, edit, validation, and preview filtering.
- [x] U06 Implement save-local decision and graph resume. The dashboard previews selected content and snapshot, submits an idempotent save-local decision and disables controls once recorded. Fake-provider PostgreSQL tests cover an edited finding, API restart, duplicate decisions, worker termination after the resume checkpoint and replacement-worker recovery without GitHub writes. A fixture-backed Chromium flow covers the local decision interaction.
- [x] U07 Verify accessibility and failure states. Component, unit, and browser checks cover loading, partial, error, stale, no-findings, missing evidence, escaped source, edit conflicts, budget limits, and keyboard access. Browser tests pass under Node 22 with fixture-backed requests.

## Phase 6 — Approved GitHub publication

Dependency: U05–U06 and G08. Keep disabled until this entire path is verified.

- [x] H01 Implement exact final payload preview and explicit publish confirmation. The preview validates the saved selection, snapshot, and evidence and binds preview and payload hashes. The dashboard requires an exact-preview confirmation before queueing publication; live publication remains disabled by default.
- [x] H02 Implement frozen publish decision, idempotency keys, and resume job. The API freezes a hash-bound preview and atomically queues a replay-safe publish job with an idempotency key. Tests cover disabled/stale/mismatched/duplicate decisions; no live write is enabled by default.
- [x] H03 Implement publish guards and stale-snapshot detection. The registered worker path runs a fenced read-only preflight for enabled publication, token presence, cancellation, selection integrity, evidence, and a fresh PR snapshot comparison. Live writes remain opt-in.
- [x] H04 Implement COMMENT review submission and result storage. The production worker registers the bounded publish handler, performs one COMMENT POST after a preflight, and records accepted/rejected/unknown outcomes. The live write path stays disabled unless explicitly configured.
- [x] H05 Implement uncertain-write handling and marker reconciliation. Replay-safe intents, bounded reconciliation, unknown-state recovery, exact marker matching, and snapshot-bound operator attestation are implemented and tested with fake GitHub/database integrations.
- [x] H06 Build publication result/unknown/stale UI. The dashboard presents local versus GitHub state, verified links, unavailable/conflict states, and snapshot-bound operator attestation; it also requires exact preview confirmation before a guarded publish request.
- [ ] H07 Run opt-in publication check only after explicit authorization to use a designated test PR. BLOCKED: the publication path is implemented and fake/deterministic checks pass, but the user has not authorized a live GitHub write to a designated test PR. Actual approved output must be verified separately from mocked tests.

## Phase 7 — Integrated validation and release

Dependency: Phases 1–6, except the live test requires separate authorization.

- [x] V01 Add fixture-backed Playwright flow. The 9-test Chromium fixture suite passed under Node 22 and covers submission, history, progress, findings/evidence, edits, stale conflicts, cancel/retry/delete, preview/save, operator resolution, and keyboard/failure states. External writes remain blocked by fixtures and default configuration.
- [x] V02 Add PostgreSQL recovery integration suite. Isolated PostgreSQL tests cover pause/resume, queue redelivery after checkpoint interruption, worker process restart, lease expiry and fencing, stale decisions, SSE replay and retention-gap reset, and cancellation. The suite uses fake external integrations; browser and live-provider verification are separate.
- [x] V03 Add boundary/adversarial fixtures. Fake-integration and unit tests cover repository instruction injection and rejected write/network tool proposals, oversized files, symlinks and submodules, missing patches, rate limits, malformed model JSON and unsafe URLs. Source and patch limitations are exposed in snapshots and component-tested; broader browser verification remains. These tests verify enforced boundaries, not that an LLM will always disregard adversarial text.
- [x] V04 Curate at least 10 known-issue/clean PR fixtures and record baseline quality. The 12-case curated dataset and baseline limitations report are recorded; live model quality remains explicitly deferred to a stable live evaluation.
- [x] V05 Measure configured resource limits. Automated budget suites plus live Qwen/GPT-OSS observations and a compacted tool-schema measurement are recorded in `docs/RESOURCE_MEASUREMENTS.md`.
- [x] V06 Execute all required checks and update setup documentation to actual behavior. Backend and frontend verification, isolated PostgreSQL integration, and Playwright checks are recorded in `docs/VERIFICATION.md`; live-provider limitations remain explicit.
- [x] V07 Prepare a small reproducible demo. `npm --prefix frontend run demo:fixture` records a WebM of the fixture-backed submit, edit, dismiss, preview and save flow. Verified with model, GitHub and database environment variables unset; unexpected browser requests are blocked. The recording demonstrates simulated UI behavior rather than a live review.

## Phase 8 — Multi-agent review

Dependency: Phase 7. These tasks are not part of the 56 verified MVP tasks and must remain open until implementation and tests prove the acceptance criteria.

- [x] MA01 Implement the typed Orchestrator. Acceptance: it dispatches bounded specialist work items from a pinned snapshot, enforces shared budgets/cancellation, isolates retries, and exposes partial-coverage state. Verified by unit coverage for parallel dispatch and isolated specialist failure.
- [x] MA02 Preserve the existing General Code Review specialist. Acceptance: it retains correctness and business-logic responsibilities and has boundaries from Security, Code Quality, and Performance.
- [x] MA03 Implement the security specialist. Acceptance: it emits concrete, evidence-backed security candidates and is blocked from write/network tools and repository execution.
- [x] MA04 Implement the Code Quality specialist. Acceptance: it emits concrete maintainability/readability candidates and rejects cosmetic-only candidates.
- [x] MA05 Implement the Performance specialist. Acceptance: it emits evidence-backed algorithm, query, API, memory, or bottleneck candidates.
- [x] MA06 Implement parallel specialist dispatch. Acceptance: independent specialist calls execute within the existing budgets, preserve replay/lease fencing, and one specialist failure does not invalidate successful work without overstating coverage.
- [x] MA07 Implement the Aggregator. Acceptance: it merges and deduplicates normalized candidates, preserves stable evidence/source references, and exposes unresolved conflicts rather than silently combining them.
- [x] MA08 Implement the Critic. Acceptance: it rejects unsupported location/evidence/category/severity claims and cannot override deterministic grounding or add invented evidence.
- [ ] MA09 Add complete multi-agent graph, persistence, recovery, and end-to-end tests. Acceptance: fake-provider PostgreSQL/browser suites cover parallel completion, partial failure, invalid output, retry limits, pause/resume, duplicate decisions, and guarded publication. Unit execution and UI status tests are present; dedicated test-database suites remain environment-blocked.
- [x] MA10 Update architecture, PRD, and task status after verification. Acceptance: only verified specialist/orchestration/aggregation/critic behavior is marked implemented, and remaining limitations are explicit.

## Deferred extensions — not MVP commitments

- [ ] X01 Add user authentication, authorization, credential protection, and remote deployment controls before public hosting.
- [ ] X02 Replace the single-operator token flow with a GitHub App and add private-repository access deliberately.
- [ ] X03 Add webhooks with signature verification, event deduplication, and user-controlled review triggers.
- [ ] X04 Add more languages and their context/location fixtures.
- [ ] X05 Add MCP adapters behind the existing read-only tool interface while keeping publication approval outside the model tool loop.
- [ ] X06 Evaluate semantic code retrieval only when bounded lexical/path retrieval demonstrably misses needed context.
- [ ] X07 Design a separate sandboxed validation service before executing reviewed code.
- [ ] X08 Add an explicitly authorized fix-generation workflow after reliable review and validation exist.

## Definition of done for implementation tasks

The acceptance criterion is met; relevant checks pass; no secrets or unauthorized external writes are introduced; changed contracts/docs agree; task status is accurate; remaining limitations and checks not run are stated. Completing a task must not imply completion of downstream tasks.
