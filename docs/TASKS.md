# Implementation Tasks

Status: Phase 2 persistence has started; the Phase 1 browser check is deferred.

Use `[ ]` for open and `[x]` for done. For active/blocked work, retain the open checkbox and append `IN PROGRESS` or `BLOCKED: reason`. Complete phases in order unless an explicit dependency permits independent work. The acceptance statement after each task defines done.

## Phase 0 — Blueprint

- [x] D01 Draft README: overview, stack, planned setup/run/check commands, and current project status.
- [x] D02 Draft PRD: users, features, scope, flows, limits, and release criteria.
- [x] D03 Draft architecture: components, graph, persistence, APIs, retrieval, and publication handling.
- [x] D04 Draft AGENTS: conventions, constraints, commands, and verification expectations.
- [x] D05 Draft this backlog with implementation work left open.

These checkmarks mean the draft documents exist, not that implementation or product validation has happened.

## Phase 1 — Project foundation

Dependency: Phase 0.

- [x] S01 Create the backend package and editable installation. Acceptance: `app` imports from the repository root in the documented environment; Python 3.12 is declared.
- [x] S02 Scaffold React/TypeScript/Vite/Tailwind. Acceptance: development server, lint, typecheck, unit-test, build, and e2e script names match README.
- [x] S03 Select compatible dependencies and generate Python/npm lockfiles. Clean Python 3.12 and npm installs were verified.
- [x] S04 Add `.env.example`, typed settings, and `.gitignore`. Acceptance: secrets are ignored; required configuration and numeric/model capacity limits validate at startup; publishing defaults to false.
- [x] S05 Add native local PostgreSQL configuration and backend database sessions. Readiness was verified on an isolated PostgreSQL 18 instance; the operator must configure credentials for the existing server.
- [x] S06 Add structured logging, redaction, liveness/readiness, and local origin/host controls. Acceptance: credentials stay out of errors/logs and disallowed browser mutation origins are rejected.
- [ ] S07 Configure backend/frontend checks and CI. IN PROGRESS: native PostgreSQL integration service remains unverified; browser smoke test deferred at user request.

## Phase 2 — Persistence and durable execution

Dependency: Phase 1.

- [x] P01 Implement application models and first migration from ARCHITECTURE. Verified initial upgrade, repeat upgrade, schema comparison, and a constraint test on isolated PostgreSQL 18.
- [x] P02 Integrate PostgreSQL checkpointer and `python -m app.cli init-db`. Verified twice on a fresh isolated PostgreSQL 18 database and exercised checkpoint write/read/delete.
- [x] P03 Implement review/job repositories and transactional submission. Verified commit and rollback after both inserts against isolated PostgreSQL 18. URL validation and the HTTP endpoint remain in G01 and U01.
- [ ] P04 Implement job claiming, leases, heartbeat, and per-thread serialization. IN PROGRESS: a reusable graph-job handler uses same-database fenced checkpoints, lease renewal and per-thread locks; its test graph recovers from crashes. Production graph registration depends on L04–L08; external writes require H03–H05 and cannot be made atomic with a preflight check.
- [x] P05 Implement durable events and SSE replay. PostgreSQL tests verify reconnect cursor replay, retention-gap reset and no repeat scheduling; a read-only snapshot endpoint supports reset recovery. Production workflow events and dashboard reset handling remain in L04–L08 and U03; browser verification is deferred at user request.
- [ ] P06 Implement status/checkpoint reconciliation. IN PROGRESS: save-local decisions are frozen and queued transactionally through an idempotent API; the reusable handler restores an interrupted test graph and recovers a completed resume after a simulated crash without reinvocation, rejecting changed snapshots. Production graph registration and editable finding/decision UI depend on L08 and U05–U06; no production integration is claimed.
- [ ] P07 Implement cooperative cancellation and local deletion. IN PROGRESS: cancel/delete APIs, fenced cooperative cancellation, and retryable deletion intent with checkpoint cleanup are tested; publication preflight and uncertain in-flight writes depend on H03–H05. Browser checks remain deferred.

## Phase 3 — GitHub snapshots and context

Dependency: P01–P04. Use recorded HTTP fixtures initially.

- [x] G01 Implement canonical PR URL parsing and allowlisted GitHub client. URL normalization, unsafe inputs, redirects, bounded responses, and credential containment are tested with fake HTTP. This read-only foundation is independent of the remaining P04 graph wiring; public-repository verification and snapshot capture remain in G02.
- [x] G02 Fetch PR metadata, capture base/merge-base/head and fork identities. Fake HTTP fixtures verify fork/same-repository comparisons, public-only validation, pinned revisions, and movement detection. A lease-fenced acquisition graph foundation now persists snapshot metadata; production graph wiring remains in L04.
- [x] G03 Fetch paginated changed files and enforce PR-wide file/diff limits. Fake HTTP tests cover pagination, missing/duplicate/extra pages, file and diff limits, unsafe paths, missing patches, and snapshot movement. Patch completeness and actual changed-line mapping remain in G04.
- [x] G04 Parse patches and location maps. Fixture tests cover additions, deletions, renames and forks, hunk boundaries, missing patches, and incomplete or inconsistent diffs. Patch completeness is a metadata consistency check, not independent verification against source blobs; blob retrieval remains G05.
- [x] G05 Retrieve bounded source blobs with cache and numbered ranges. Fake-GitHub and isolated PostgreSQL tests cover pinned changed-file evidence, durable binary/oversized/unavailable outcomes, retry, budgets, cancellation and lease fencing. Related-file retrieval and production graph integration remain in G06/G07 and L04; Playwright remains deferred.
- [x] G06 Implement bounded tree/path discovery and cached-text search. Fake-GitHub and isolated PostgreSQL tests verify pinned directory listings, truncation, excluded links, cached-only search scope, budgets, fork/revision isolation and cancellation. Production graph tool integration remains L04; this does not provide whole-repository search.
- [x] G07 Implement Python scope selection and related-file heuristics. Fixture tests cover changed functions, local helpers, discovered import/test candidates, renamed old-side files, skipped content, and patch/source mismatches without executing repository code. These are bounded heuristics, not a complete call graph; fetching related candidates and production graph integration remain L04.
- [ ] G08 Verify snapshot consistency and GitHub error handling. IN PROGRESS: fake GitHub tests cover movement detection, sanitized rate-limit/permission/transient classification, and bounded opt-in transient retries with a per-attempt guard. Production budget/cancellation guard wiring and visible failure reporting remain dependent on L03/L04; cached-source failure outcomes currently expose a generic provider error.

## Phase 4 — Model adapter and review graph

Dependency: Phase 2 and G02–G07.

- [ ] L01 Define typed graph state, finding/evidence schemas, and provider interface. IN PROGRESS: strict contracts reject invalid model output and non-state client/secret objects; a minimal graph verifies reference reducers. Production graph state admission and checkpoint integration remain L04/L08, and referenced model messages need durable storage and paired trimming before they can be used.
- [x] L02 Implement initial configurable model adapter and deterministic fake. A hash-locked LangChain OpenAI adapter and scripted fake expose tool proposals, structured output, timeouts and usage; fake-client tests cover pairing and malformed results. The production graph and centralized budgets remain L03/L04; no live model test has run.
- [ ] L03 Implement centralized budgets. IN PROGRESS: deterministic admission rules, lease-fenced reservations, guarded dispatch, explicit model capacity, byte-based OpenAI input estimates and recoverable active-time accounting are implemented. A crash can conservatively charge time until lease expiry. Production graph must start/stop the clock around active execution and wire all dispatch paths; provider-side framing is estimated rather than guaranteed, and actual usage exceeding a reservation must stop the workflow.
- [ ] L04 Implement snapshot/scope/context nodes and read-only tools. IN PROGRESS: a reusable acquisition/scope/context subgraph stores bounded changed-line references and a replay-safe context-round reservation; read-only dispatch uses captured revisions and re-discovers related files. Fake-GitHub tests cover injected instructions, unsupported tool names/URLs, cache tampering and checkpoint replay. Production graph registration and integrated review-loop verification depend on L05–L08; the retrieval subgraph is not a complete production review graph.
- [ ] L05 Implement structured review node and evidence requests. IN PROGRESS: a transient service rehydrates pinned context, sends untrusted-content instructions, uses budgeted fake/model providers and read-only tool rounds, and returns typed candidate findings or no-findings. Unit and fake-provider/PostgreSQL fixtures cover candidates, context mismatch, exhausted rounds, provider failure and tool pairing. Production graph node, safe durable continuation and independently validated draft persistence remain L06–L08.
- [ ] L06 Implement deterministic finding/evidence/location validation and deduplication. IN PROGRESS: lease-fenced validation checks captured diffs, source integrity and recorded returned ranges, and initial draft storage validates atomically. Fake-GitHub/PostgreSQL tests cover related-file evidence, invented hashes/ranges, duplicates, fork renames, deletions, review isolation and cancellation. Edited-finding validation remains; semantic correctness still requires human review.
- [ ] L07 Implement bounded context feedback loop and coverage report. Acceptance: unresolved findings are discarded at the limit, while available supported findings remain with visible limitations.
- [ ] L08 Persist draft and pause with `interrupt()`. IN PROGRESS: a fenced transaction validates and stores the initial draft, preserves edits on identical replay, and rejects conflicting replays; no-findings is supported. Production graph interruption, worker registration and restart recovery remain.
- [ ] L09 Add graph scenario tests. Acceptance: normal, clean, unsupported, partial, invalid-output, exhausted-budget, cancellation, and provider-failure scenarios pass using fakes.

## Phase 5 — Review API and dashboard

Dependency: P03–P07 and L08. UI shells may begin against typed fixtures earlier.

- [ ] U01 Implement submit/list/detail/evidence endpoints. Acceptance: contracts match ARCHITECTURE, history is paginated, and all evidence is limited to the requested review.
- [ ] U02 Build submission and history screens. Acceptance: user can submit a supported URL and distinguish queued/running/failed/unsupported/completed reviews.
- [ ] U03 Build progress and coverage views. Acceptance: SSE reconnect works; skipped files, limits, revision, and worker availability are visible.
- [ ] U04 Build findings and source evidence views. Acceptance: category/severity, failure scenario, suggested fix, paths/lines, and original draft are accessible and safely rendered.
- [ ] U05 Implement editing/disposition with optimistic concurrency. Acceptance: accepted/edited/dismissed findings persist and stale draft writes return a conflict.
- [ ] U06 Implement save-local decision and graph resume. Acceptance: one frozen decision completes the review with zero GitHub writes, including after API/worker restart.
- [ ] U07 Verify accessibility and failure states. Acceptance: core forms work by keyboard; loading, empty, partial, stale, no findings, and error states are covered.

## Phase 6 — Approved GitHub publication

Dependency: U05–U06 and G08. Keep disabled until this entire path is verified.

- [ ] H01 Implement exact final payload preview and explicit publish confirmation. Acceptance: frontend confirmation identifies selected saved content, draft revision, and snapshot; no empty review is posted automatically.
- [ ] H02 Implement frozen publish decision, idempotency keys, and resume job. Acceptance: duplicate clicks/concurrent decisions cannot create conflicting publication intents.
- [ ] H03 Implement publish guards and stale-snapshot detection. Acceptance: disabled publishing, invalid permissions, stale revisions, invalid evidence/edited locations, or cancellation block a new write.
- [ ] H04 Implement COMMENT review submission and result storage. Acceptance: approved RIGHT-side inline findings use supported GitHub fields; supported non-inline findings use the body; reviewed commit and GitHub URL are retained.
- [ ] H05 Implement uncertain-write handling and marker reconciliation. Acceptance: accepted-but-timed-out and crash-after-send fixtures never trigger a blind duplicate POST; unresolved state remains visible and blocked.
- [ ] H06 Build publication result/unknown/stale UI. Acceptance: user can distinguish local completion, successful publication, failure, and uncertain status; a changed PR requires a fresh review/approval.
- [ ] H07 Run opt-in publication check only after explicit authorization to use a designated test PR. Acceptance: actual approved output is verified and the check is recorded separately from mocked tests. Until authorized, mark this task blocked rather than using an arbitrary PR.

## Phase 7 — Integrated validation and release

Dependency: Phases 1–6, except the live test requires separate authorization.

- [ ] V01 Add fixture-backed Playwright flow. Acceptance: submit → progress → findings → edit/dismiss → preview → save/publish-fake passes with no external writes.
- [ ] V02 Add PostgreSQL recovery integration suite. Acceptance: pause/resume, queue redelivery, worker restart, lease expiry, stale decisions, SSE recovery, and cancellation are verified.
- [ ] V03 Add boundary/adversarial fixtures. Acceptance: prompt injection, huge files, symlinks/submodules, unavailable patches, rate limiting, invalid model JSON, and unsafe URLs fail safely with visible limits.
- [ ] V04 Curate at least 10 known-issue/clean PR fixtures and record baseline quality. Acceptance: precision, recall of known issues, human dismissals, token use, and latency are reported with dataset limitations.
- [ ] V05 Measure configured resource limits. Acceptance: representative jobs stay bounded and timeout/partial behavior matches the PRD; tune defaults with recorded reasons if needed.
- [ ] V06 Execute all required checks and update setup documentation to actual behavior. Acceptance: README commands work on a clean environment; command output/check results are recorded honestly.
- [ ] V07 Prepare a small reproducible demo. Acceptance: recorded fixture demo works without credentials; optional live demo uses only authorized public test content.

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
