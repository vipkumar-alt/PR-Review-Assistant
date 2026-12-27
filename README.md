# PR Code Review Assistant

A LangGraph application that reviews GitHub pull requests, retrieves relevant repository context, and prepares findings for human approval.

**Project status: MVP implementation and automated verification are complete.** The worker executes the composed review graph, durable decisions, the dashboard, guarded publication foundations, and reconciliation are implemented. The complete backend suite and fixture-backed browser suite pass locally. Live GitHub publication remains opt-in and requires separate authorization for a designated test PR.

## What the application does

1. Accept a public GitHub PR URL.
2. Capture the PR's base, merge-base, and head revisions and retrieve its changed files.
3. Review Python changes, fetching surrounding code, callers, helpers, and tests when useful.
4. Produce evidence-backed findings with severity, file locations, and suggested fixes.
5. Let the user accept, edit, or dismiss findings.
6. Publish only explicitly approved findings as a GitHub review, when publishing is enabled.

The application reads repository content without executing it. It does not edit code, run repository tests, merge PRs, or guarantee that a PR is safe. It starts from the diff and expands its context selectively; the entire repository is not sent to the model.

## Initial scope

- Local, single-operator application, bound to loopback by default.
- Public repositories hosted on github.com; Python review only.
- React dashboard with review history, progress, findings, and approval controls.
- Persistent LangGraph execution and human approval using PostgreSQL.
- GitHub publication disabled by default; no automatic approval or change-request reviews.
- One active review per worker initially, with explicit limits on context and model calls.

Private repositories, multi-user authentication, webhooks, MCP, code execution, and automatic fixes are later extensions.

## Technology stack

| Area | Choice | Responsibility |
| --- | --- | --- |
| Frontend | React, TypeScript, Vite, Tailwind CSS | Review submission and results dashboard |
| Backend | Python 3.12, FastAPI, Pydantic | HTTP API, validation, SSE, approval endpoints |
| Workflow | LangGraph, langchain-core | State, tool loop, conditional routing, interrupts |
| Model | Configurable tool-calling chat model | Structured code review and context requests |
| Initial model adapter | langchain-openai | Groq's OpenAI-compatible API; model configured through environment |
| Persistence | PostgreSQL, SQLAlchemy, Alembic | Application records, jobs, events, and migrations |
| Graph persistence | langgraph-checkpoint-postgres | Graph checkpoints, separate from application tables |
| Integrations | HTTPX, GitHub REST API | Metadata, diffs, file contents, review publication |
| Background work | Dedicated Python worker, PostgreSQL jobs table | Execute and resume reviews outside HTTP requests |
| Verification | pytest, Ruff, mypy; Vitest, Testing Library, Playwright | Backend, frontend, and end-to-end checks |
| Local infrastructure | Native local PostgreSQL | Development and test databases only |

Choose and lock compatible package versions during scaffolding; these choices do not imply that the newest releases have been tested together. A vector database, Redis, and Celery are not required for the MVP. The review graph uses the existing General agent plus selected Security, Code Quality, and Performance specialists behind an Orchestrator, Aggregator, and Critic.

## Documentation

- [Product requirements](docs/PRD.md): scope, user flows, acceptance criteria.
- [Architecture](docs/ARCHITECTURE.md): components, data model, API, graph, and reliability.
- [Coding assistant instructions](AGENTS.md): conventions, constraints, and verification.
- [Implementation tasks](docs/TASKS.md): ordered work with completion status.

## Prerequisites

- Python 3.12, Node.js 22 LTS, npm, Git, and a local PostgreSQL 18 server.
- A model API key and a model supporting tool calls and structured output through the initial adapter.
- A server-side GitHub token for a practical authenticated API rate limit. Public reads may work without it at a much lower limit.
- For optional publication: a token whose account can review the target PR, with repository metadata/content read access and pull-request write access as required by GitHub. Permissions do not override GitHub rules, including restrictions on reviewing one's own PR.

Never put model or GitHub credentials in frontend environment variables.

## Intended local setup

Run these commands from the repository root **after scaffolding is implemented**:

```bash
cp .env.example .env
# Start PostgreSQL, then create these databases with your PostgreSQL administrator account.
createdb pr_reviewer
createdb pr_reviewer_test
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r backend/requirements.lock
python -m pip install --no-deps -e './backend[dev]'
npm --prefix frontend ci
```

Edit `.env` to use an existing PostgreSQL 18 role and password with access to `pr_reviewer`; the example `reviewer` role is not created by `createdb`. Configure the server to listen only on loopback. Never use the development database for integration tests. Connectivity was verified against an isolated PostgreSQL 18 instance; your configured credentials still need verification.

After editing `.env` with the database credentials, initialize the application and LangGraph tables once (and again after future migrations):

```bash
python -m app.cli init-db
```

This command applies Alembic migrations and initializes LangGraph checkpoint tables. Both database URLs must identify the same PostgreSQL database, using their respective driver prefixes: checkpoint fencing verifies the application job lease in the checkpoint transaction. Initialization is explicit; API and worker startup do not migrate tables. The editable backend package makes `app` importable from the root.

Proposed `.env.example` contract:

```dotenv
DATABASE_URL=postgresql+psycopg://reviewer:reviewer@localhost:5432/pr_reviewer
CHECKPOINT_DATABASE_URL=postgresql://reviewer:reviewer@localhost:5432/pr_reviewer
GROQ_API_KEY=replace-me
LLM_MODEL=replace-with-supported-model-id
# MODEL_CONTEXT_TOKENS=128000
GITHUB_TOKEN=
ENABLE_GITHUB_PUBLISH=false
FRONTEND_ORIGIN=http://127.0.0.1:5173
VITE_API_BASE_URL=http://localhost:8000
MAX_CHANGED_FILES=30
MAX_DIFF_LINES=3000
MAX_CONTEXT_FILES=20
MAX_FILE_BYTES=100000
MAX_CONTEXT_BYTES=500000
MAX_CONTEXT_ROUNDS=3
MAX_TOOL_CALLS=100
MAX_MODEL_CALLS=8
MAX_INPUT_TOKENS_PER_CALL=24000
MAX_TOTAL_TOKENS_PER_REVIEW=80000
REVIEW_TIMEOUT_SECONDS=300
```

These are starting product limits, not provider limits or measured capacity. Set `MODEL_CONTEXT_TOKENS` to the documented context capacity of the selected model before starting the worker; startup fails if it is absent. The example is a placeholder, not a detected model limit. Input allowances include prompts, messages, schemas, and code, with a conservative margin for provider overhead. The provider's reported usage can differ, so the workflow must stop if it exceeds the reservation. Database credentials above are local development values only.

The default of 100 tool attempts reflects an observed three-file Python review that needed 41 read/tool attempts before its first model call; the previous limit of 15 stopped during retrieval. This is a bounded starting limit, not a guarantee that every review fits. GitHub may impose a lower separate API rate limit, especially without `GITHUB_TOKEN`.

Create a Groq API key in the [Groq console](https://console.groq.com/keys) and set `GROQ_API_KEY` in `.env`. Set `LLM_MODEL` to a Groq model available to your account that supports tool calling, and set `MODEL_CONTEXT_TOKENS` to that model's documented context window. The backend sends review context to Groq through its [OpenAI-compatible API](https://console.groq.com/docs/openai); the OpenAI key is not used. Check the [Groq model list](https://console.groq.com/docs/models) for access and current limits. No live Groq request is made by the normal test suite.

LangSmith tracing is optional and disabled by default. To enable it locally, set `LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`, `LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com`, `LANGSMITH_AGENT_ID=pr-code-reviewer`, and `LANGSMITH_AGENT_ENVIRONMENT=local` in `.env`. The API and worker configure LangChain tracing from these server-side settings. Agent addressing removes legacy project routing variables. Inputs and outputs are hidden by default so repository source and model output are not uploaded; set `LANGSMITH_HIDE_INPUTS=false` or `LANGSMITH_HIDE_OUTPUTS=false` only when those values are intentionally permitted. LangSmith credentials must remain in `.env`, never in frontend variables or committed files.

## Intended run commands

Use separate terminals with the Python environment activated and the repository root as the working directory:

```bash
# API
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# Durable review worker
python -m app.worker

# Frontend
npm --prefix frontend run dev -- --host 127.0.0.1
```

Open http://127.0.0.1:5173. The frontend URL must exactly match `FRONTEND_ORIGIN` in `.env`; `localhost` and `127.0.0.1` count as different origins. Backend API documentation is at http://127.0.0.1:8000/docs. Review execution requires the worker. The dashboard polls worker availability every 15 seconds; its database heartbeat expires 30 seconds after the last update.

The dashboard can submit a public GitHub PR, browse review history ten records per page, inspect findings and evidence, accept, dismiss, or edit findings, save a local decision, retry failed or stale reviews as new linked reviews, request cancellation, and explicitly delete eligible local reviews. Original AI drafts remain available when edits are made. It can also generate a read-only candidate GitHub COMMENT payload; the preview is not bound to a publication decision and cannot be posted. Component tests and fixture-backed browser flows exercise local review interactions without external writes.

Bind the local PostgreSQL server to loopback. Use exact-origin CORS and reject unexpected browser origins/hosts on mutation endpoints. This local MVP must not be exposed publicly; remote deployment requires the authentication work listed in the backlog.

## Intended verification commands

```bash
python -m ruff check backend
python -m ruff format --check backend
python -m mypy backend/app
python -m pytest backend/tests
npm --prefix frontend run lint
npm --prefix frontend run typecheck
npm --prefix frontend run test -- --run
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

Normal tests use fake LLM/GitHub adapters. Database integration tests use the separate `pr_reviewer_test` database configured through explicit test settings. Use Node 22 for frontend commands: the locked Playwright version hangs during test discovery on the locally tested Node 24. Install Playwright's managed browser once with `npx --prefix frontend playwright install chromium` before running the e2e command. Live integration checks are separate, opt-in, and must not publish comments by default.

PostgreSQL integration tests require an initialized **dedicated test database**, never the development database. Set `TEST_DATABASE_URL` to a `postgresql://` URL whose database name ends in `_test`; initialize that database using `app.cli init-db` with both database URLs explicitly set to that test database. Without `TEST_DATABASE_URL`, the PostgreSQL integration tests are skipped. The Phase 2 graph recovery fixture is a minimal test graph, not the production review workflow.

The event stream emits a `reset` event when a reconnect cursor predates retained history. The dashboard reloads the review snapshot from `GET /api/reviews/{id}` on resets, progress, and reconnection. No automatic event pruning is enabled.

## Demo flow

For a reproducible, recorded browser demo with no API keys or database, install the frontend dependencies and Playwright Chromium, then run:

```bash
npm --prefix frontend run demo:fixture
```

The command uses intercepted fixture responses, blocks other browser requests, and records a WebM video under `frontend/test-results/fixture-demo/`. It demonstrates the interface with simulated data; it does not run a live review or publish to GitHub.

Submit a small public Python PR, watch the review stages, inspect the retrieved evidence and coverage limits, edit or dismiss a finding, and approve a final set. Finish by saving the local review. GitHub submission is not implemented or enabled; a future live publication check will require separate authorization for a designated test PR and explicit confirmation of the exact preview.

## Official references

- [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence)
- [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)
- [GitHub pull request reviews API](https://docs.github.com/en/rest/pulls/reviews)
- [GitHub review comments API](https://docs.github.com/en/rest/pulls/comments)

