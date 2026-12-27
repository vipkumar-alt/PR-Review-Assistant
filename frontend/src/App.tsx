import { useEffect, useRef, useState, type FormEvent } from "react";
import { getHistory, getReview, getWorkerAvailability, submitReview, subscribeReview,
  REVIEW_HISTORY_PAGE_SIZE, type ReviewHistory, type ReviewSummary } from "./api/client";
import { ReviewFindings } from "./ReviewFindings";
import { PublicationStatus } from "./PublicationStatus";
import { ReviewActions } from "./ReviewActions";

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
}

function coverageMessage(review: ReviewSummary): string {
  const feedback = record(review.coverage?.validation_feedback);
  const context = record(review.coverage?.initial_context);
  if (feedback?.partial === true || context?.partial === true) {
    return "Partial coverage: some content or findings could not be reviewed. Inspect the limitations before relying on this result.";
  }
  if (feedback?.partial === false && context?.partial === false) {
    return "Review completed within the captured scope. A clean result does not guarantee correctness or security.";
  }
  return "Coverage is not available yet.";
}

function agentStatusItems(review: ReviewSummary): Record<string, unknown>[] {
  const multiAgent = record(review.coverage?.multi_agent);
  return Array.isArray(multiAgent?.agents)
    ? multiAgent.agents.filter((item): item is Record<string, unknown> => record(item) !== null)
    : [];
}

function reviewStageIndex(review: ReviewSummary): number {
  if (review.status === "awaiting_approval") return 5;
  if (review.status === "completed") return 6;
  if (review.status === "failed" || review.status === "cancelled" || review.status === "stale") return 5;
  if (record(review.coverage?.multi_agent)?.agents) return 4;
  if (record(review.coverage?.validation_feedback)) return 3;
  if (record(review.coverage?.initial_context)) return 2;
  if (review.status === "running") return 1;
  return 0;
}

const failureMessages: Record<string, string> = {
  model_error: "The model request failed before a supported finding was available.",
  budget_exhausted: "The review stopped because a configured budget was exhausted.",
  unsupported_scope: "The changed files are outside the supported review scope.",
  no_context: "No reviewable source context was available.",
  github_error: "GitHub could not provide the requested review data.",
  github_rate_limited: "GitHub rate limits stopped the review. Try again after the limit resets.",
  github_permission: "GitHub denied access to the requested review data.",
  github_not_found: "GitHub could not find the requested pull request or source.",
  github_transient: "GitHub was temporarily unavailable.",
  invalid_snapshot: "The pull request snapshot could not be validated.",
  invalid_files: "The changed files could not be reviewed within the configured limits.",
  review_error: "The review context could not be processed.",
  timeout: "The review timed out.",
  unexpected_error: "The review stopped because of an unexpected error.",
};

const budgetMessages: Record<string, string> = {
  tool_calls: "GitHub and tool request limit", model_calls: "Model call limit",
  context_rounds: "Context retrieval round limit", file_bytes: "File size limit",
  context_bytes: "Total context size limit", context_files: "Context file limit",
  input_tokens: "Model input allowance", total_tokens: "Total token allowance",
  model_capacity: "Model context capacity", time: "Review time limit",
};

const progressLabels: Record<string, string> = {
  queued: "Review queued", snapshot_captured: "Pull request snapshot captured",
  scope_selected: "Changed files assessed", context_prepared: "Review context prepared",
  tool_read_file: "Read source context", tool_list_tree: "Listed snapshot paths",
  tool_find_related_paths: "Looked for related files", tool_search_cached_code: "Searched retrieved context",
  agent_completed: "Review agent completed", agent_failed: "Review agent failed",
  agent_aggregated: "Findings aggregated", agent_critic: "Critic verification completed",
  draft_prepared: "Review draft prepared", cancellation_requested: "Cancellation requested",
  publication_started: "Publication started", publication_unknown: "Publication status unknown",
  publication_published: "Publication confirmed", publication_failed: "Publication failed",
};

const modelFailureMessages: Record<string, string> = {
  authentication: "Groq rejected the API key. Check GROQ_API_KEY in your server configuration.",
  permission: "Groq denied access. Check your account and model permissions.",
  model_unavailable: "The configured Groq model is unavailable to this account. Check LLM_MODEL.",
  rate_limited: "Groq rate limits stopped the review. Try again after the limit resets.",
  request_rejected: "Groq rejected the model request. Check the model and its supported features.",
  provider_unavailable: "Groq was unavailable. Retry the review later.",
  timeout: "The model request timed out. Retry the review later.",
  invalid_response: "The model returned output the assistant could not validate.",
};

function reasonLabel(reason: string): string {
  const labels: Record<string, string> = {
    unsupported_language: "Unsupported language", generated_or_vendor: "Generated or vendor file",
    oversized: "Source exceeds the size limit", budget_exhausted: "Context budget exhausted",
    unavailable: "Source unavailable", provider_error: "Source provider error",
    binary: "Binary content", unsafe: "Source excluded by safety rules",
    patch_missing: "Patch unavailable", patch_incomplete: "Patch incomplete",
    rate_limited: "GitHub rate limit reached", permission: "GitHub denied access",
    not_found: "Source not found", transient: "GitHub temporarily unavailable",
    invalid_response: "Invalid response from GitHub",
  };
  return labels[reason] ?? reason.replaceAll("_", " ");
}

function historyStatusClass(status: string): string {
  const styles: Record<string, string> = {
    completed: "border-emerald-200 bg-emerald-50 text-emerald-800",
    failed: "border-rose-200 bg-rose-50 text-rose-800",
    running: "border-blue-200 bg-blue-50 text-blue-800",
    queued: "border-slate-200 bg-slate-100 text-slate-700",
    awaiting_approval: "border-amber-200 bg-amber-50 text-amber-800",
    cancelled: "border-slate-200 bg-slate-100 text-slate-600",
    stale: "border-orange-200 bg-orange-50 text-orange-800",
    unsupported: "border-violet-200 bg-violet-50 text-violet-800",
  };
  return styles[status] ?? "border-slate-200 bg-slate-100 text-slate-700";
}

function historyDate(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export function App(): React.JSX.Element {
  const [input, setInput] = useState("");
  const [reviewId, setReviewId] = useState("");
  const [review, setReview] = useState<ReviewSummary | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [connection, setConnection] = useState<"connecting" | "connected" | "disconnected">("connecting");
  const [request, setRequest] = useState(0);
  const [worker, setWorker] = useState<"available" | "unavailable" | "unknown">("unknown");
  const [prUrl, setPrUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const submissionController = useRef<AbortController | null>(null);
  const [submissionError, setSubmissionError] = useState("");
  const [history, setHistory] = useState<ReviewHistory | null>(null);
  const [historyError, setHistoryError] = useState("");
  const [historyLoading, setHistoryLoading] = useState(true);
  const [offset, setOffset] = useState(0);
  const [historyVersion, setHistoryVersion] = useState(0);
  const [progress, setProgress] = useState<{ id: string; label: string }[]>([]);
  const workerLabel = worker === "available" ? "Review worker available" :
    worker === "unavailable" ? "No review worker available" : "Review worker availability unknown";
  const workerDot = worker === "available" ? "bg-emerald-400" :
    worker === "unavailable" ? "bg-rose-400" : "bg-amber-400";

  useEffect(() => () => submissionController.current?.abort(), []);

  useEffect(() => {
    const controller = new AbortController();
    setHistoryLoading(true);
    setHistoryError("");
    getHistory(offset, controller.signal).then((value) => {
      if (!controller.signal.aborted) setHistory(value);
    }).catch(() => {
      if (!controller.signal.aborted) { setHistory(null); setHistoryError("Could not load review history."); }
    }).finally(() => { if (!controller.signal.aborted) setHistoryLoading(false); });
    return () => controller.abort();
  }, [offset, historyVersion]);

  async function submitPullRequest(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    if (submittingRef.current) return;
    const controller = new AbortController();
    submissionController.current = controller;
    submittingRef.current = true;
    setSubmitting(true);
    setSubmissionError("");
    try {
      const id = await submitReview(prUrl.trim(), controller.signal);
      if (controller.signal.aborted) return;
      setInput(id); setReviewId(id); setRequest((value) => value + 1);
      setOffset(0); setHistoryVersion((value) => value + 1);
    } catch (reason: unknown) {
      if (!controller.signal.aborted) setSubmissionError(reason instanceof Error ?
        `${reason.message} Check history before trying again.` : "Submission failed. Check history before trying again.");
    } finally {
      submittingRef.current = false;
      if (!controller.signal.aborted) setSubmitting(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    async function updateWorker(): Promise<void> {
      try {
        const status = await getWorkerAvailability(controller.signal);
        if (!controller.signal.aborted) setWorker(status);
      } catch {
        if (!controller.signal.aborted) setWorker("unknown");
      }
    }
    void updateWorker();
    const timer = window.setInterval(() => { void updateWorker(); }, 15000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, []);

  useEffect(() => {
    if (!reviewId) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setReview(null);
    setConnection("connecting");
    setProgress([]);
    let inFlight = false;
    let pending = false;
    let first = true;
    async function refresh(): Promise<void> {
      pending = true;
      if (inFlight) return;
      inFlight = true;
      while (pending && !controller.signal.aborted) {
        pending = false;
        try {
          const value = await getReview(reviewId, controller.signal);
          if (!controller.signal.aborted) { setReview(value); setError(""); }
        } catch (reason: unknown) {
          if (!controller.signal.aborted) {
            setError(reason instanceof Error ? reason.message : "Could not load review.");
          }
        } finally {
          if (first && !controller.signal.aborted) { first = false; setLoading(false); }
        }
      }
      inFlight = false;
    }
    const close = subscribeReview(reviewId, {
      refresh: () => { void refresh(); },
      connected: () => setConnection("connected"),
      disconnected: () => setConnection("disconnected"),
      progress: (id, type) => {
        const label = progressLabels[type];
        if (label) setProgress((items) => items.some((item) => item.id === id) ? items : [...items, { id, label }].slice(-20));
      },
      reset: () => setProgress([]),
    });
    void refresh();
    return () => { controller.abort(); close(); };
  }, [reviewId, request]);

  function submit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const id = input.trim();
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)) {
      setReviewId("");
      setLoading(false);
      setError("Enter a valid review ID.");
      setReview(null);
      return;
    }
    setReviewId(id);
    setRequest((current) => current + 1);
  }

  return (
    <main className="min-h-screen bg-[radial-gradient(circle_at_top_left,_#eef2ff_0,_#f8fafc_38%,_#f1f5f9_100%)] px-4 py-6 text-slate-900 sm:px-6 sm:py-8">
      <div className="mx-auto max-w-7xl">
        <header className="flex flex-col justify-between gap-5 overflow-hidden rounded-3xl border border-slate-800/20 bg-gradient-to-br from-slate-950 via-slate-900 to-indigo-950 p-6 text-white shadow-[0_20px_50px_-30px_rgba(15,23,42,0.8)] sm:flex-row sm:items-end sm:p-8">
          <div>
            <p className="text-xs font-semibold uppercase tracking-[0.2em] text-indigo-200">Local review workspace</p>
            <h1 className="mt-3 text-3xl font-semibold tracking-tight sm:text-4xl">PR Code Review Assistant</h1>
            <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-300">
              Review public Python pull requests with bounded context and evidence-backed findings.
            </p>
          </div>
          <p className="inline-flex w-fit items-center gap-2 rounded-full border border-white/15 bg-white/10 px-3 py-2 text-sm text-slate-100"
            role="status">
            <span aria-hidden="true" className={`h-2 w-2 rounded-full ${workerDot}`} />
            {workerLabel}
          </p>
        </header>

        <div className="mt-6 grid items-start gap-6 lg:grid-cols-[minmax(0,1.25fr)_minmax(320px,0.75fr)]">
          <section className="rounded-2xl border border-slate-200/90 bg-white/95 p-5 shadow-[0_12px_35px_-24px_rgba(15,23,42,0.45)] backdrop-blur sm:p-6" aria-label="Submit a review">
            <p className="text-xs font-semibold uppercase tracking-wider text-indigo-700">New review</p>
            <h2 className="mt-1 text-xl font-semibold tracking-tight">Start with a pull request</h2>
            <p className="mt-2 text-sm leading-6 text-slate-600">
              Enter a public GitHub PR URL. Repository content is sent to the configured model provider for review.
            </p>
            <form onSubmit={(event) => { void submitPullRequest(event); }} className="mt-5 flex flex-col items-start gap-3">
              <label htmlFor="pr-url" className="w-full text-sm font-medium text-slate-800">Public GitHub pull request URL</label>
              <input id="pr-url" type="url" required value={prUrl} onChange={(event) => setPrUrl(event.target.value)}
                className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2.5 text-sm shadow-sm outline-none transition placeholder:text-slate-400 focus:border-indigo-500 focus:ring-4 focus:ring-indigo-100"
                placeholder="https://github.com/owner/repo/pull/123" />
              <button disabled={submitting}
                className="rounded-xl bg-indigo-700 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-indigo-800 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-700 disabled:cursor-not-allowed disabled:opacity-50">
                {submitting ? "Submitting…" : "Submit review"}
              </button>
              {submissionError && <p role="alert" className="text-sm text-rose-700">{submissionError}</p>}
            </form>
          </section>

          <section className="rounded-2xl border border-slate-200/90 bg-white/95 p-4 shadow-[0_12px_35px_-24px_rgba(15,23,42,0.45)] backdrop-blur sm:p-5" aria-label="Review history">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <p className="text-xs font-semibold uppercase tracking-wider text-indigo-700">Your workspace</p>
                <h2 className="mt-1 text-xl font-semibold tracking-tight">Review history</h2>
                <p className="mt-1 text-sm text-slate-600">Showing up to {REVIEW_HISTORY_PAGE_SIZE} reviews per page.</p>
              </div>
              <button type="button" className="rounded-lg px-3 py-2 text-sm font-medium text-indigo-700 transition hover:bg-indigo-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-700"
                onClick={() => setHistoryVersion((value) => value + 1)}>Refresh</button>
            </div>
            {historyLoading && <p role="status" className="mt-5 text-sm text-slate-600">Loading history…</p>}
            {historyError && <p role="alert" className="mt-5 rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{historyError}</p>}
            {history && !historyLoading && history.items.length === 0 && <p className="mt-5 rounded-xl border border-dashed border-slate-300 bg-slate-50 p-5 text-sm text-slate-600">No reviews on this page.</p>}
            {history && history.items.length > 0 &&
              <ul className="mt-5 space-y-2">
                {history.items.map((item) => <li key={item.id} className="flex flex-col justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50/70 p-3 transition hover:border-indigo-200 hover:bg-indigo-50/40 sm:flex-row sm:items-center">
                  <button type="button" className="min-w-0 break-all text-left text-sm font-medium text-slate-800 hover:text-indigo-700 focus-visible:rounded focus-visible:outline-2 focus-visible:outline-indigo-700"
                    onClick={() => {
                      setInput(item.id); setReviewId(item.id); setRequest((value) => value + 1);
                    }}>{item.pr_url}</button>
                  <div className="flex shrink-0 items-center justify-between gap-3 sm:flex-col sm:items-end sm:gap-1">
                    <span className={`rounded-full border px-2.5 py-1 text-xs font-semibold capitalize ${historyStatusClass(item.status)}`}>
                      {item.status.replaceAll("_", " ")}
                    </span>
                    <time className="text-xs text-slate-500" dateTime={item.created_at}>{historyDate(item.created_at)}</time>
                  </div>
                </li>)}
              </ul>}
            {history && <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 pt-4">
                <p className="text-sm text-slate-600">
                  {history.items.length > 0
                    ? <>Showing {history.items.length} {history.items.length === 1 ? "review" : "reviews"} on this page · </> : null}
                  Page {Math.floor(offset / REVIEW_HISTORY_PAGE_SIZE) + 1}
                </p>
                <nav className="flex gap-2" aria-label="Review history pagination">
                  <button type="button" disabled={offset === 0 || historyLoading}
                    className="rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
                    onClick={() => setOffset(Math.max(0, offset - REVIEW_HISTORY_PAGE_SIZE))}>Previous page</button>
                  <button type="button" disabled={historyLoading || history.next_offset == null}
                    className="rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
                    onClick={() => { if (history.next_offset != null) setOffset(history.next_offset); }}>Next page</button>
                </nav>
              </div>}
          </section>
        </div>

        <section className="mt-6 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:p-6" aria-label="Load an existing review">
          <div className="flex flex-col gap-1 sm:flex-row sm:items-end sm:justify-between">
            <div>
              <h2 className="text-lg font-semibold">Open a saved review</h2>
              <p className="text-sm text-slate-600">Paste a review ID if you want to open one directly.</p>
            </div>
            <form onSubmit={submit} className="mt-3 flex flex-wrap items-end gap-3 sm:mt-0">
              <label className="flex flex-col gap-1 text-sm font-medium text-slate-800" htmlFor="review-id">
                Review ID
                <input id="review-id" value={input} onChange={(event) => setInput(event.target.value)}
                  className="w-80 max-w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm font-normal shadow-sm outline-none transition focus:border-indigo-500 focus:ring-4 focus:ring-indigo-100" />
              </label>
              <button type="submit" className="rounded-xl bg-slate-800 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-slate-900 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-800">Load review</button>
            </form>
          </div>
        </section>

        {loading && <p role="status" className="mt-5 text-sm text-slate-600">Loading review…</p>}
        {error && <p role="alert" className="mt-5 rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
        {review && <section className="mt-6 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:p-6" aria-label="Review status">
        <h2 className="text-xl font-semibold tracking-tight">Review status</h2>
        <p className="mt-2 text-sm" role="status">{connection === "connected" ? "Live updates connected" :
          connection === "disconnected" ? "Live updates disconnected; reconnecting. Displayed information may be out of date." :
          "Connecting live updates…"}</p>
        <p className="mt-2">Status: <strong>{review.status.replaceAll("_", " ")}</strong></p>
        {["queued", "running", "awaiting_approval"].includes(review.status) && <div className="mt-4 rounded-2xl border border-indigo-100 bg-gradient-to-r from-indigo-50 via-white to-slate-50 p-4" aria-live="polite">
          <div className="flex items-center justify-between gap-3">
            <div>
              <p className="text-xs font-semibold uppercase tracking-[0.16em] text-indigo-700">Review progress</p>
              <p className="mt-1 text-sm font-semibold text-slate-900">
                {review.status === "awaiting_approval" ? "Findings ready for human review" :
                  review.status === "queued" ? "Preparing review worker" : "Analyzing repository context"}
              </p>
            </div>
            {review.status !== "awaiting_approval" && <span className="h-5 w-5 shrink-0 animate-spin rounded-full border-2 border-indigo-200 border-t-indigo-700" aria-label="Review in progress" />}
          </div>
          <ol className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" aria-label="Review stages">
            {["Snapshot", "Scope", "Context", "Agents", "Critic", "Approval"].map((stage, index) => {
              const stageIndex = reviewStageIndex(review);
              const state = index < stageIndex ? "complete" : index === stageIndex ? "current" : "pending";
              return <li key={stage} className={`rounded-xl border px-2 py-2 text-center text-xs font-semibold ${
                state === "complete" ? "border-emerald-200 bg-emerald-50 text-emerald-800" :
                state === "current" ? "border-indigo-300 bg-indigo-100 text-indigo-900" :
                "border-slate-200 bg-white text-slate-400"
              }`}>
                <span className="mr-1" aria-hidden="true">{state === "complete" ? "✓" : state === "current" ? "●" : "○"}</span>{stage}
              </li>;
            })}
          </ol>
        </div>}
        {progress.length > 0 && <div className="mt-3"><h3 className="font-semibold">Recent progress</h3>
          <ol className="list-disc pl-5">{progress.map((event) => <li key={event.id}>{event.label}</li>)}</ol></div>}
        <PublicationStatus key={`${review.id}:${review.snapshot.head_sha}:${review.publication_status}:${JSON.stringify(review.publication_attempts)}`}
          review={review} refresh={() => setRequest((value) => value + 1)} />
        <ReviewActions key={review.id} review={review} refresh={() => setRequest((value) => value + 1)} deleted={() => {
          setReviewId(""); setReview(null); setInput(""); setHistoryVersion((value) => value + 1);
        }} retried={(id) => { setInput(id); setReviewId(id); setRequest((value) => value + 1); setHistoryVersion((value) => value + 1); }} />
        {review.error && <p role="alert" className="mt-3 text-red-800">
          {review.error === "model_error" && review.error_detail && modelFailureMessages[review.error_detail]
            ? modelFailureMessages[review.error_detail]
            : review.error === "budget_exhausted" && review.error_detail && budgetMessages[review.error_detail]
            ? `The review stopped because it reached the ${budgetMessages[review.error_detail]}.`
            : failureMessages[review.error] ?? "The review could not be completed."}
        </p>}
        <h3 className="mt-4 font-semibold">Coverage</h3>
        <p className="mt-1">{coverageMessage(review)}</p>
        {typeof record(review.coverage?.initial_context)?.skipped_sides === "number" &&
          <p className="mt-2">Skipped file sides: {String(record(review.coverage?.initial_context)?.skipped_sides)}</p>}
        {record(review.coverage?.validation_feedback)?.stop_reason === "provider_error" &&
          <p className="mt-2">The model failed before the review finished.</p>}
        {record(review.coverage?.validation_feedback)?.stop_reason === "budget_exhausted" &&
          <p className="mt-2">{typeof record(review.coverage?.validation_feedback)?.budget_kind === "string" &&
            budgetMessages[String(record(review.coverage?.validation_feedback)?.budget_kind)]
            ? `The review reached the ${budgetMessages[String(record(review.coverage?.validation_feedback)?.budget_kind)]}.`
            : "A review budget was exhausted."}</p>}
        {record(review.coverage?.validation_feedback)?.stop_reason === "feedback_limit" &&
          <p className="mt-2">Some proposed findings could not be verified within the review limits.</p>}
        {record(review.coverage?.generation_recovery)?.restarted === true &&
          <p className="mt-2">The review was restarted during generation.</p>}
        {agentStatusItems(review).length > 0 && <div className="mt-4">
          <h4 className="font-semibold">Agent execution</h4>
          <ul className="mt-1 list-disc pl-5">
            {agentStatusItems(review).map((agent) => {
              const role = typeof agent.role === "string" ? agent.role.replaceAll("_", " ") : "Agent";
              const status = typeof agent.status === "string" ? agent.status : "unknown";
              const duration = typeof agent.duration_ms === "number" ? ` · ${agent.duration_ms} ms` : "";
              const findings = typeof agent.findings === "number" ? ` · ${agent.findings} findings` : "";
              return <li key={role}>{role}: {status}{duration}{findings}</li>;
            })}
          </ul>
        </div>}
        {review.files.length > 0 && <div className="mt-4">
          <h4 className="font-semibold">Captured file sides</h4>
          <ul className="mt-1 list-disc pl-5">
            {review.files.map((file) => <li key={`${file.side}:${file.path}`} className="break-all">
              {file.path} ({file.side === "LEFT" ? "old" : file.side === "RIGHT" ? "new" : file.side}): {file.skip_reason
                ? reasonLabel(file.skip_reason) : file.scope_status === "available" ? "In review scope" : "Scope pending"}
            </li>)}
          </ul>
        </div>}
        {review.source_limitations.length > 0 && <div className="mt-4">
          <h4 className="font-semibold">Source limitations</h4>
          <ul className="mt-1 list-disc pl-5">
            {review.source_limitations.map((item) => <li key={`${item.repository_id}:${item.revision}:${item.side}:${item.path}`} className="break-all">
              {item.path} ({item.side === "LEFT" ? "old" : item.side === "RIGHT" ? "new" : item.side}): {reasonLabel(item.failure_kind ?? item.status)}
            </li>)}
          </ul>
        </div>}
        {review.snapshot.head_sha && <p className="mt-3 break-all text-sm">Reviewed head: {review.snapshot.head_sha}</p>}
        {review.draft_revision > 0
          ? <p className="mt-3">Supported findings: {review.findings.length}</p> : null}
        {review.draft_revision > 0 &&
          <ReviewFindings key={`${review.id}:${review.draft_revision}:${review.decision_recorded}`} review={review} refresh={() => setRequest((value) => value + 1)} />}
      </section>}
      </div>
    </main>
  );
}
