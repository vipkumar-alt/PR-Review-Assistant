# Product Requirements Document

## 1. Product definition

PR Code Review Assistant helps a developer evaluate a GitHub pull request by inspecting its changes and relevant repository context, then drafting actionable findings for human review.

Initial release: a local, single-operator application for public Python PRs. Product name is descriptive and provisional.

## 2. Problem statement

Reviewers spend time understanding changes, locating related functions and tests, and deciding whether a suspected issue is real. A diff-only response can miss important behavior, while sending an entire repository to a model is expensive and often unnecessary. Automatically publishing weak findings creates noise and reduces trust.

The product should gather context selectively, connect each finding to concrete evidence, expose review limitations, and give the user control over publication.

## 3. Target users and goals

| User | Need |
| --- | --- |
| Python developer | Get an additional review before asking teammates to review |
| PR reviewer | Identify plausible regressions and inspect supporting evidence |
| Small-team maintainer | Draft useful comments while controlling what reaches GitHub |

The tool assists human review. A clean result means no supported findings were identified within the reviewed scope, not that the code is correct or secure.

## 4. MVP features

| ID | Requirement | Acceptance criterion |
| --- | --- | --- |
| F01 | PR submission | Accept only canonical https://github.com/{owner}/{repo}/pull/{number} URLs; normalize a trailing slash and reject other hosts, credentials, queries, or fragments |
| F02 | Snapshot capture | Record repository identity, PR number, base SHA, comparison merge-base SHA, and head SHA before analysis |
| F03 | Diff retrieval | Paginate changed files; handle additions, modifications, deletions, and renames; identify missing/truncated patches |
| F04 | Scope selection | Analyze changed Python text files; show unsupported, binary, generated, oversized, and unavailable files as skipped |
| F05 | Context retrieval | Fetch surrounding code, relevant helpers/callers, tests, and selected documentation at pinned revisions, within explicit budgets |
| F06 | Review generation | Produce structured findings for correctness, security, and concrete maintainability risks; avoid cosmetic style noise |
| F07 | Finding validation | Require a supported changed location, plausible failure scenario, and retrieved evidence; remove duplicates and unsupported claims |
| F08 | Progress | Show stages, tool activity summaries, limit warnings, and recoverable failures through persisted events and SSE |
| F09 | Human review | Allow accept, edit, and dismiss actions and display the exact proposed final review before confirmation |
| F10 | Optional publication | When enabled, publish approved findings only, using a COMMENT review; never use APPROVE or REQUEST_CHANGES in the MVP |
| F11 | History and resume | Reload completed and paused reviews; survive API/worker restarts without losing an approval decision |
| F12 | Coverage reporting | Show reviewed/skipped files, context limitations, pinned revision, model identifier, and token usage or an explicit estimate |

### 4.1 Multi-agent review requirements

The implemented multi-agent review pass preserves the existing General Code Review specialist and lets the Orchestrator select Security, Code Quality, and Performance specialists from the captured PR context. Cross-database recovery/e2e verification remains tracked as MA09.

| ID | Requirement | Expected behavior | Status |
| --- | --- | --- | --- |
| MA01 | Orchestrator | Divide a pinned snapshot into bounded specialist work items, track shared budgets and cancellation, and coordinate bounded retries. | Implemented |
| MA02 | General Code Review specialist | Preserve general correctness/business-logic review: conditions, calculations, return values, edge cases, and regressions. | Implemented |
| MA03 | Security specialist | Investigate concrete security risks in the captured scope and avoid generic or non-reproducible warnings. | Implemented |
| MA04 | Code Quality specialist | Identify duplication, complexity, naming, and bad practices with a concrete maintainability consequence. | Implemented |
| MA05 | Performance specialist | Identify inefficient algorithms, redundant queries/API calls, memory inefficiency, and bottlenecks. | Implemented |
| MA06 | Parallel execution | Run specialists concurrently where provider and resource budgets permit, isolating individual failures and retaining successful findings. | Implemented |
| MA07 | Aggregator | Normalize, merge, and deduplicate overlapping candidates while preserving stable source/evidence references. | Implemented |
| MA08 | Critic verification | Recheck category, severity, location, evidence, and failure logic; reject or mark uncertain unsupported candidates. | Implemented |
| MA09 | Shared state | Share snapshot identity, bounded context references, counters, and finding references; never place secrets or full source dumps in graph state. | Implemented |
| MA10 | Failure handling | Surface partial coverage, specialist/provider failure, exhausted budgets, cancellation, and replay/recovery consistently without fabricating findings. | Partial end-to-end verification |

Parallel specialists must not publish or change findings directly. The Orchestrator or Aggregator may aggregate only candidates that have passed the deterministic grounding checks; the Critic cannot upgrade a claim's evidence or fabricate source locations.

Finding aggregation and deduplication requirements:

- Duplicates are identified from a stable normalized location and finding fingerprint.
- Aggregation retains one finding with the strongest verified evidence and does not invent information missing from specialist output.
- Conflicting candidates are not silently merged; the Critic or deterministic validator records them as separate claims or rejects unsupported/conflicting details.
- Aggregated findings remain subject to the existing stable IDs, evidence retrieval, diff-location checks, human disposition, and edit revalidation.
- Partial specialist failure is visible in coverage and must not be presented as full coverage.

When a multi-agent review reaches publication:

- Human approval freezes the exact draft revision and snapshot before publication.
- The publication service rechecks the PR head/base/merge-base, selected findings, payload hash, cancellation state, and GitHub configuration.
- A COMMENT-only review is the only permitted publication; no specialist or agent may approve, request changes, or call a write endpoint.
- Accepted, rejected, stale, timed-out, unknown, reconciled, and operator-attested outcomes must remain distinguishable.
- Ambiguous delivery requires bounded reconciliation before any later write and must not be silently retried.

## 5. Finding contract

Every finding contains:

- Stable ID; category: correctness, security, maintainability, or performance.
- Severity: high, medium, or low; severity describes impact rather than model certainty.
- Short title, explanation, concrete failure scenario, and suggested remediation text.
- Repository path, line range, and diff side at the captured revision.
- At least one evidence reference to an actually retrieved code range and revision.
- Confidence label with a short evidence-based rationale; this is not a calibrated probability.
- User decision: pending, accepted, edited, or dismissed, with a separate retained original draft.

Initial inline publication supports changed, added lines on the RIGHT side. Findings about deleted lines can appear locally using LEFT locations but are summarized in the review body instead of posted inline. Never fabricate a valid inline location. Maintainability findings need a concrete consequence; stylistic preferences alone are omitted.

## 6. User flows

### A. Review and save locally

1. User submits a supported PR URL.
2. Application validates availability, scope, and configuration and creates a queued review.
3. Worker captures the snapshot, fetches changes, and identifies eligible Python files.
4. Agent investigates relevant code through bounded, read-only tools.
5. Application validates findings and produces a draft with coverage details.
6. Graph pauses for human input; user inspects evidence and edits or dismisses findings.
7. User confirms “Save locally”; approved selections and the final report persist without a GitHub write.

### B. Review and publish

1. User follows flow A through draft review.
2. With publishing enabled, the UI previews the exact GitHub review body and inline comments.
3. User selects “Publish approved findings” and explicitly confirms that preview.
4. Application freezes that selection and checks that the PR head and base comparison are unchanged.
5. If unchanged, worker submits a COMMENT review and records its GitHub ID/link.
6. If changed, publishing is blocked and the user can start a new review. A fresh draft requires fresh approval.
7. If delivery is uncertain, UI shows “Publication status unknown”; the system reconciles against GitHub before allowing another submission.

### C. No findings, unsupported content, or partial coverage

- No findings: display “No supported findings identified” with the reviewed scope; do not auto-publish an empty review.
- No eligible Python changes: finish as unsupported with a clear explanation and no LLM call.
- Some content unavailable: produce a visibly partial review if meaningful eligible context remains.
- PR exceeds changed-file/diff limits: stop with a limit error; do not silently review an arbitrary subset.
- Model or API failure: show the failed stage and retry options; never substitute fabricated findings.

### D. Pause, restart, or cancel

- Closing the browser does not cancel background work or a pending approval.
- Reopening a review restores persisted status, events, draft, and decisions.
- Cancellation is cooperative between bounded calls. It stops further analysis and prevents publication that has not started.
- If a GitHub write is already in flight, cancellation cannot retract it; reconcile and display the actual result.

## 7. Initial budgets and quality targets

Limits are configurable starting values, shared with README and architecture:

| Budget | Initial value |
| --- | --- |
| Changed files per PR, all languages | 30 |
| Added + deleted diff lines, all files | 3,000 |
| Unique context files | 20 |
| Single fetched file | 100,000 bytes |
| Total fetched context | 500,000 bytes |
| Context acquisition rounds | 3 |
| Tool calls / model calls | 100 / 8 |
| Input per model call | 24,000 tokens, subject to model capacity |
| Total input + output per review | 80,000 tokens |
| Active review time | 300 seconds; excludes human pause |

Count retries against resource budgets. Enforce limits before dispatch whenever possible, cap output tokens, and stop gracefully when the remaining budget is insufficient. Larger model windows do not increase product budgets automatically.

The tool-call starting limit was raised from 15 after a three-file Python review exhausted it during source retrieval and needed 41 read/tool attempts before reaching the model. This single observation is not a comprehensive capacity benchmark; GitHub's separate rate limits still apply.

Initial quality goals, to measure rather than claim:

- Every displayed finding resolves to captured source and a valid diff location.
- Every publication has a recorded explicit decision for the exact draft revision and snapshot.
- Duplicate clicks, queue redelivery, and worker restart do not knowingly duplicate a GitHub review.
- Evaluate on at least 10 small curated PR fixtures with known seeded issues and clean changes; report precision, known-issue recall, dismissed findings, latency, and token usage separately. Choose release quality thresholds after this baseline.

## 8. Nonfunctional requirements

- Graph checkpoints and application records are durable in PostgreSQL.
- Browser refresh and SSE reconnection must not restart review execution.
- Repository content is untrusted data, including comments, strings, and repository guidance files; it cannot authorize tools or publication.
- No repository code, package installation, hooks, or tests execute during review.
- Only trusted backend code can call GitHub write operations; review tools are read-only.
- Secrets remain server-side and are excluded from logs, checkpoints, SSE payloads, and model messages.
- Public repository content is sent to the selected model provider; disclose that in setup/submission guidance.
- LangSmith tracing is optional and disabled by default. When explicitly enabled, it must remain server-side, address the `pr-code-reviewer` agent in the `local` environment on the AWS regional endpoint, and hide model inputs/outputs by default. Tracing opt-in does not change the read-only review or guarded publication workflow.
- Log job IDs, stage durations, tool names, retry counts, and usage without raw source or credentials by default.
- Local operator can delete a non-running review and its associated cache, events, decisions, and checkpoints. Publication records already on GitHub are unaffected.

## 9. Outside MVP scope

- Issue diagnosis followed by automatic code changes or draft PR generation.
- Running reviewed code, installing repository dependencies, or executing tests/static analyzers from the repository.
- Private repositories, GitHub Enterprise hosts, organizations, user accounts, billing, or public hosting.
- Automatic merging, approving PRs, requesting changes, or posting without explicit confirmation.
- Full security audits, whole-repository analysis, comprehensive call graphs, or guaranteed bug detection.
- Vector databases, semantic code indexing, MCP servers/clients, and long-term personalization.
- Review support for languages other than Python; related text/configuration may be read as context.

## 10. Extensions

After the local MVP works: authenticated GitHub App integration and private repositories; deployment hardening; webhook runs with approval controls; additional language support; read-only MCP adapters; semantic retrieval for larger codebases; optional sandboxed validation; finally, a separately authorized automatic-fix workflow.

## 11. MVP release gate

Release only after a fixture-backed end-to-end flow demonstrates submission, bounded context retrieval, grounded draft findings, restart recovery, human edits, local completion, approved publication to a designated test PR, and stale/uncertain-publication handling. Required automated checks must pass. Keep live tests opt-in and preserve evidence of which checks were actually run.

