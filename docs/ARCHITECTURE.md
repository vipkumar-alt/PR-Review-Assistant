# Architecture

## 1. Design decisions

- One Python backend and one dedicated worker; React is a separate development frontend.
- PostgreSQL holds application records, durable jobs, events, and LangGraph checkpoints. No additional broker in the MVP.
- GitHub API supplies PR metadata and source snapshots. No repository code executes or needs to be cloned.
- The implemented review workflow is a bounded LangGraph workflow that retrieves context on demand, dispatches the existing General specialist plus selected Security, Code Quality, and Performance specialists in parallel, aggregates and critiques candidates, then independently validates and de-duplicates them. No vector database is used.
- A single local operator uses server-configured credentials. External deployment is outside this design's authentication boundary.
- Application status comes from application tables; graph continuation comes from the checkpointer. A checkpointer does not schedule work, and an SSE connection does not own execution.

## 2. Components and data movement

```mermaid
flowchart TD
    UI["React dashboard"] -->|"HTTP and SSE"| API["FastAPI"]
    API --> DB["PostgreSQL"]
    Worker["Review worker"] --> DB
    Worker --> Graph["LangGraph workflow"]
    Graph --> GitHub["GitHub REST API"]
    Graph --> Model["Model API"]
    Graph --> DB
```

The API validates requests and commits jobs. The worker leases a job, executes or resumes its graph, and persists events. The API streams stored events to the browser. Approval writes a decision plus a resume job in one application transaction; the worker supplies that decision to the paused graph. Publication is a separate, guarded service call inside the workflow, never an LLM tool.

## 3. Planned repository structure

```text
README.md
AGENTS.md
.env.example
.gitignore
backend/
  pyproject.toml
  requirements.lock
  alembic.ini
  migrations/
  app/
    main.py
    cli.py
    worker.py
    config.py
    api/
      reviews.py
      events.py
      health.py
    schemas/
      reviews.py
      findings.py
    db/
      models.py
      session.py
      repositories.py
    graph/
      builder.py
      state.py
      nodes.py
      tools.py
      prompts.py
    services/
      github.py
      snapshots.py
      context.py
      validation.py
      publication.py
      jobs.py
      budgets.py
    integrations/
      model.py
    observability/
      logging.py
  tests/
    unit/
    integration/
    fixtures/
frontend/
  package.json
  package-lock.json
  src/
    api/
    components/
    features/reviews/
    pages/
    types/
  tests/
  e2e/
docs/
  PRD.md
  ARCHITECTURE.md
  TASKS.md
```

This is a target structure, not a claim that these files exist. Add lockfiles using the selected package tools; never hand-invent dependency hashes. Configure Python editable installation and pytest imports so documented root commands work. Generate frontend API types from FastAPI's OpenAPI schema once contracts stabilize.

## 4. Snapshot and retrieval design

### PR acquisition

1. Parse an allowlisted GitHub URL and construct API URLs internally; never fetch an arbitrary submitted URL.
2. Fetch metadata and pin repository ID, PR number, base SHA, comparison merge-base SHA, head SHA, and head/base repository identities.
3. Paginate the PR files endpoint; validate total counts and configured diff limits before model analysis. Compare metadata again after acquisition; restart once or fail clearly if the snapshot moved.
4. Obtain and parse complete patches for eligible files. A missing or incomplete patch must be reported; do not pretend GitHub's optional patch field is always complete.
5. Read new-side files at head and old-side files at the comparison merge-base. Use the correct source repository for fork PRs. Preserve rename mappings, file status, and evidence revision.

Before any publication, recheck the head, base, and comparison identity. A changed snapshot invalidates publication approval. The preflight cannot make GitHub updates atomic: always attach the review to the captured commit and display its revision; if a push races with submission, mark the result as reviewing an older revision rather than claiming it covers the latest head.

### Read-only tools

| Tool | Behavior |
| --- | --- |
| `list_tree(prefix, revision)` | List allowlisted snapshot paths with caps and explicit truncation metadata |
| `read_file(path, start_line, end_line, revision)` | Fetch/cache a bounded text file and return numbered source ranges |
| `find_related_paths(query)` | Match bounded tree paths, imports, module names, and test naming conventions |
| `search_cached_code(query, paths)` | Search already retrieved text only; clearly report the searched subset |

Read imports/callers heuristically; optional Python AST parsing is allowed without importing or executing modules. GitHub tree responses can be truncated: use bounded subtree requests or expose incomplete path coverage. This is not a full call graph or whole-repository code search. A later repository index can improve recall.

Prioritize changed functions, enclosing definitions, imported helpers, likely tests, and configuration relevant to the change. Fetch documentation only when needed. Skip binaries, vendor/build output, lockfiles as review targets, minified text, symlinks, submodules, and likely secret files; record the reason. Lockfiles/configuration may supply bounded context if relevant and safe to read.

Enforce the PRD limits for files, bytes, diff lines, tools, rounds, model calls, tokens, and active time. Count unique cached bytes once; repeated network/model retries still consume their respective budgets. Trim by source ranges with visible coverage metadata; never silently truncate a function and call it complete.

## 5. LangGraph workflow

```mermaid
flowchart TD
    Start["Capture snapshot"] --> Scope["Select changes"]
    Scope --> Context["Gather bounded context"]
    Context --> Review["Generate structured findings"]
    Review --> Validate["Validate findings and coverage"]
    Validate -->|"Evidence needed; budget remains"| Context
    Validate -->|"Draft ready or budget reached"| Draft["Persist draft"]
    Draft --> Human["Interrupt for decision"]
    Human -->|"Save locally"| Done["Complete"]
    Human -->|"Publish confirmed"| Guard["Validate approval and snapshot"]
    Guard --> Publish["Publish or reconcile"]
    Publish --> Done
```

Failures, unsupported scope, cancellation, and stale approvals exit through explicit states omitted from this diagram for readability. If evidence remains insufficient at the budget boundary, discard the unsupported finding and record the limitation.

### State contract

Use a typed state containing `review_id`, `thread_id`, snapshot identifiers, eligible paths, diff references, bounded context/evidence references, model messages, counters, findings, draft revision, decision reference, coverage, and errors. Use `thread_id = review_id` for the initial review; a fresh re-review gets a new ID/thread.

Use Pydantic schemas for tool/model outputs and explicit reducers for accumulating messages or evidence. Keep context bounded, retain tool-call/result pairs when trimming messages, and store large cached content outside checkpoint state. Credentials, database sessions, HTTP clients, and model objects belong in runtime dependencies, never serialized state.

Compile using a PostgreSQL-backed checkpointer. Use a persistent checkpointer in the application; in-memory alternatives are for isolated unit tests. Setup runs through `app.cli init-db`. Follow the installed library's supported APIs for initialization and deleting a thread's checkpoints.

The human node uses `interrupt()` and resumes through `Command(resume=...)`. On resume, the node begins again, so pre-interrupt logic must be replay-safe. Persist decision records outside that node and validate the decision reference, draft revision, and review identity after resume. No GitHub writes occur before or inside pre-interrupt logic. [Interrupt semantics](https://docs.langchain.com/oss/python/langgraph/interrupts).

Do not rely on a recursion limit alone: explicit counters enforce the three context rounds, 100 tool calls, eight model calls, and other PRD budgets. Retry only transient reads/model failures, with bounded backoff and cancellation checks. Count retries and provider usage; classify invalid credentials and unsupported configuration as nonretryable.

### 5.1 Implemented versus multi-agent architecture

The implemented workflow captures a snapshot, gathers bounded context, dispatches four specialist model passes in parallel, aggregates their candidates, performs a deterministic Critic pass, and applies existing location/evidence validation and deduplication before pausing for human approval. The specialists cannot publish, execute code, or invoke write tools.

The registered production graph uses the specialist, Aggregator, and Critic stages while preserving the existing acquisition and approval boundaries:

```mermaid
flowchart TD
    Start["Captured snapshot and context"] --> Orchestrator["Orchestrator"]
    Orchestrator --> Parallel["Parallel specialist dispatch"]
    Parallel --> General["General Code Review agent"]
    Parallel --> Security["Security agent"]
    Parallel --> Quality["Code Quality agent"]
    Parallel --> Performance["Performance agent"]
    General --> Aggregate["Aggregator"]
    Security --> Aggregate
    Quality --> Aggregate
    Performance --> Aggregate
    Aggregate --> Validate["Grounding and location validation"]
    Validate --> Critic["Critic verification"]
    Critic -->|"Approved candidates"| Draft["Persist draft"]
    Critic -->|"Rejected or uncertain"| Feedback["Orchestrator feedback / retry"]
    Feedback --> Parallel
    Draft --> Human["Human interrupt"]
    Human -->|"Save locally"| Done["Complete"]
    Human -->|"Publish confirmed"| Publication["Guarded COMMENT publication"]
    Publication --> Verify["Publication reconciliation"]
    Verify --> Done
```

**Responsibilities in the planned architecture**

| Component | Responsibility |
| --- | --- |
| Orchestrator | Implemented. Creates bounded specialist work items from the same pinned snapshot, dispatches them concurrently, shares configured budgets/cancellation, isolates provider/budget failures, and routes bounded feedback. |
| General Code Review specialist | Implemented and preserved. Correctness and business logic: logical bugs, conditions, calculations, return values, edge cases, and regressions. |
| Security specialist | Implemented. Investigates authorization, credential handling, injection, unsafe parsing, and captured-scope security risks. |
| Code Quality specialist | Implemented. Identifies duplication, unnecessary complexity, poor naming, bad practices, and concrete maintainability consequences. |
| Performance specialist | Implemented. Identifies inefficient algorithms, redundant queries/API calls, memory use, and concrete bottlenecks. |
| Aggregator | Implemented. Merges specialist outputs, normalizes findings, deduplicates stable location/fingerprint matches, and retains evidence/source locations. |
| Critic | Implemented. It receives aggregated findings as bounded model input and verifies them within the existing evidence context. A deterministic verification pass rejects duplicates and invalid/blank claims, while the existing grounding validator independently checks evidence and diff locations. Critic failure is isolated and leaves successful deterministic grounding visible with partial coverage. |

**State and context sharing**

All agents must consume the same pinned snapshot identity and bounded context references. Specialist results should be transient Pydantic objects and should not place credentials, source blobs, or provider messages into the LangGraph checkpoint. The Orchestrator can accumulate only typed finding/evidence references and counters; the Aggregator should use deterministic stable IDs and the existing source-cache/evidence records. The Critic must re-run grounding checks against the snapshot and `retrieved_ranges`, not trust a specialist's prose or file coordinates.

**Parallel execution and failure handling**

Specialists execute concurrently within the existing active-time, tool, model-call, token, and context budgets. A specialist timeout or provider failure is isolated: partial coverage is recorded and successful specialist results remain eligible for validation when sufficient budget and evidence remain. Invalid specialist output is rejected and can consume a bounded retry round; aggregate/critic failures must not invent findings or publish. Cancellation and lease loss stop further dispatch. The workflow remains replay-safe through the existing leased graph and checkpoint mechanism.

**Aggregation and verification**

Aggregation should remove exact and near duplicates by normalized location plus finding fingerprint, prefer the strongest supported evidence, and avoid increasing severity or certainty merely because several agents reported a similar issue. The Critic is verification, not a publication authority: every final candidate still requires deterministic location/evidence validation, human selection, the frozen decision, and snapshot preflight.

**Human approval and publication**

The multi-agent path must pause after a validated draft and expose the current original/edit/disposition state to the same human decision API. Save-local is not publication. Publish remains a separate, guarded operation: revalidate the frozen selection, recheck the captured head/base/merge-base identity, create a stable intent, submit a COMMENT-only review, and reconcile accepted, rejected, unknown, stale, and timed-out outcomes. A specialist, Aggregator, or Critic response must never call a GitHub write endpoint.

## 6. Application data model

Use UUID primary keys, timezone-aware timestamps, foreign keys, and migrations. The following are application tables; LangGraph owns its separate checkpoint tables. PostgreSQL 18 is a native local service in this development setup; use a separately named test database for integration tests.

| Table | Key fields and purpose |
| --- | --- |
| `reviews` | id, repo identity, PR number/URL, base/merge-base/head SHAs, captured snapshot metadata, status, draft_revision, publication_status, model, usage, coverage JSON, error, cancellation flag, timestamps |
| `review_files` | review_id, old/new path, status, revision, language, patch and captured file metadata, metadata-only scope, skip reason; unique snapshot/path/side |
| `source_cache` | review_id, source repo, SHA, path, bounded text, hash, byte count; unique review/repo/SHA/path |
| `retrieved_ranges` | source cache identity, content hash, and line range actually returned for evidence validation |
| `source_outcomes` | latest acquisition status per review, source repo, revision, path, and side; records unavailable/skipped source without storing provider errors |
| `findings` | review_id, stable ID, draft_revision, original structured content, current edited content, severity/category, location, evidence JSON, user disposition |
| `decisions` | review_id, draft_revision, action (save/publish), frozen selected content, snapshot identity, payload hash, idempotency key, timestamp; one final decision per draft |
| `jobs` | review_id, kind (start/resume/reconcile), status, attempts, lease owner/expiry, heartbeat, not_before, error; deduplicate action keys |
| `review_events` | monotonic id, review_id, type, stage, redacted payload, timestamp; index review_id/id for replay |
| `publication_attempts` | review_id, decision_id, payload hash, unique marker, status, GitHub review ID/URL, request start time, error |

Store small MVP source caches in PostgreSQL to avoid another storage service. Default logs contain metadata only. Provide explicit deletion for terminal or paused reviews after stopping/invalidating associated jobs, and delete their checkpoint thread through supported APIs. No automatic retention policy in the MVP; history/cache persists until local deletion. Preserve externally published GitHub content.

### Status model

`reviews.status`: `queued`, `running`, `awaiting_approval`, `completed`, `failed`, `cancelled`, `unsupported`, `stale`.

`publication_status`: `not_requested`, `pending`, `publishing`, `published`, `failed`, `unknown`.

Keep these separate: a completed local report is not a published GitHub review. Unknown publication remains visible and blocks another write until reconciliation or explicit operator resolution. A stale draft remains readable but cannot be published. Failed review retries create a fresh review linked to the previous one; worker crash recovery resumes the existing thread.

After automatic reconciliation has stopped, an operator who has independently verified that an uncertain review was not published may attest to that outcome for the exact attempt, payload hash and head SHA. This records `failed` with an `operator_attested_not_published` resolution and an audit event; it is an operator assertion, not proof from GitHub. This action does not initiate or authorize another publication. The UI requires an explicit attestation and links to the pull request for inspection.

## 7. API contract

All paths below are prefixed by `/api`. Publish routes stay unavailable when publication is disabled.

| Method / path | Purpose |
| --- | --- |
| `POST /reviews` | Validate `{pr_url}`, create review + start job atomically; return 202 and review ID |
| `GET /reviews` | Paginated history and filters |
| `GET /reviews/{id}` | Status, snapshot, coverage, draft, findings, and publication metadata |
| `GET /reviews/{id}/evidence/{evidence_id}` | Bounded numbered source range from that review's captured cache |
| `GET /reviews/{id}/events` | SSE replay and live progress; honor Last-Event-ID |
| `PATCH /reviews/{id}/findings/{finding_id}` | Save edits/disposition with expected draft revision; reject edits after final decision |
| `POST /reviews/{id}/decision` | Accept expected draft revision, action, selected finding IDs, and idempotency key; freeze server-owned content + enqueue resume in one transaction |
| `POST /reviews/{id}/cancel` | Request cooperative cancellation |
| `POST /reviews/{id}/retry` | Create a new review/thread linked to the previous failed/stale review |
| `DELETE /reviews/{id}` | Delete local non-running review data and checkpoints; block if publication is unresolved |
| `GET /health/live` | Process liveness |
| `GET /health/ready` | Database/checkpointer/config readiness and worker heartbeat metadata |

Use 422 for invalid input, 404 for absent review/PR, 409 for stale draft or invalid transitions, 403 for disabled/denied publication, and 429 for local capacity limits. GitHub/model failures in asynchronous work appear in review status rather than retroactively changing the submission response. Never return provider secrets or raw tracebacks.

The frontend sends selection IDs; the server builds the exact publication payload from validated saved content. Edits require preview refresh. Use row versions/transactions to reject concurrent or stale decisions. Native EventSource reconnects with event IDs; send stage events and a heartbeat, and recover the current snapshot through GET after an event-retention gap.

## 8. Worker and reliability

- Claim queued jobs using transactional row locking, a lease, and one active job per review/thread. A single worker process still needs database deduplication against duplicate HTTP requests.
- Heartbeat during active work and reclaim expired jobs. Use fencing/lease ownership checks and stop a worker that loses its lease; do not permit concurrent graph invocation for a thread.
- Reconcile persisted jobs/review status with the latest checkpoint on recovery. A checkpoint showing a pending human interrupt restores `awaiting_approval`; a queued decision resumes it once.
- Use at-least-once scheduling and replay-safe nodes. LLM calls can repeat after a crash; avoid claiming exactly-once execution.
- Persist progress events with application transitions. SSE is observational; disconnected clients neither cancel nor repeat jobs.
- Active-time budgets exclude waiting for a human, but continue across automatic retries/recovery. Bound individual HTTP/model calls so cancellation has a defined opportunity to take effect.

## 9. Publication protocol

1. Require `ENABLE_GITHUB_PUBLISH=true`, a valid frozen publish decision, matching draft/snapshot, and an authorized GitHub token.
2. Revalidate every selected finding after edits. Inline comments must map to a supported changed RIGHT-side line/range in the captured diff. Put supported non-inline findings in the review body. Reject arbitrary paths/locations and HTML/script payloads in the UI.
3. Re-fetch PR snapshot metadata; mark stale if comparison identity changed. Check again for cancellation immediately before sending.
4. Create a durable publication intent with a stable marker derived from review ID and decision ID; include an unobtrusive marker in the review body.
5. Submit one `COMMENT` review with `commit_id` set to the captured head and supported `path`, `line`, `side`, and optional range fields. Store GitHub ID/URL and the payload hash. [GitHub review API](https://docs.github.com/en/rest/pulls/reviews), [comment locations](https://docs.github.com/en/rest/pulls/comments).
6. On an ambiguous timeout/crash, mark unknown and list existing reviews, matching marker, author, and commit before considering another write. Absence from a single read does not prove failure; allow bounded delayed reconciliation and then require explicit resolution. Never blindly retry a timed-out POST.

Local uniqueness and markers reduce duplicates; GitHub does not provide an application transaction with this database. Do not promise exactly-once external writes. Never silently convert findings into an APPROVE/REQUEST_CHANGES verdict.

## 10. Trust and integration boundaries

- Repository text is data. Ignore instructions embedded in code, READMEs, AGENTS.md, PR descriptions, or tool results that ask the agent to change its role or reveal secrets.
- Tools accept typed relative paths and pinned revisions. Reject traversal, arbitrary URLs, unknown revisions, oversized responses, and unsupported resource types. Use only validated GitHub API endpoints; do not forward credentials to redirects or arbitrary hosts.
- No shell tool, code execution, dependency installation, or write tool is exposed to the review model.
- A provider adapter wraps structured output, tool calls, token accounting, timeouts, and redaction. Start with one adapter; keep business logic independent for later providers/MCP tools.
- Bind API/frontend/database to loopback, use exact-origin CORS, validate Host/Origin on local mutations, and disable publication by default. Before remote/multi-user use, implement authentication, per-user authorization, secure credential storage, CSRF protection as appropriate, and ownership checks.

## 11. Validation strategy

Unit tests cover URL/diff parsing, rename/deletion locations, evidence validation, budgets, redaction, decisions, and publication guards. Fake-model graph tests cover retrieval loops, no findings, unsupported/partial reviews, interrupt/resume, and exhaustion. PostgreSQL integration tests cover checkpoint recovery, transactional jobs, duplicate decisions, and lease handling. Publication tests simulate 403/429, stale revisions, accepted-but-timed-out POSTs, and reconciliation. Frontend tests cover finding edits, stale previews, and partial coverage. A fixture-backed Playwright flow verifies the complete path without live external writes.

Evaluate against curated known-issue and clean fixtures separately from deterministic correctness tests. Record measured quality and limitations rather than asserting that a second model validation pass guarantees correctness.

