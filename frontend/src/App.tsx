import { useEffect, useRef, useState, type FormEvent } from "react";
import { getHistory, getReview, getWorkerAvailability, submitReview, subscribeReview,
  type ReviewHistory, type ReviewSummary } from "./api/client";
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
    <main className="mx-auto max-w-2xl p-8">
      <h1 className="text-2xl font-semibold">PR Code Review Assistant</h1>
      <p className="mt-2 text-sm" role="status">{worker === "available" ? "Review worker available" :
        worker === "unavailable" ? "No review worker available" : "Review worker availability unknown"}</p>
      <form onSubmit={(event) => { void submitPullRequest(event); }} className="mt-6 flex flex-col items-start gap-2">
        <label htmlFor="pr-url" className="font-medium">Public GitHub pull request URL</label>
        <input id="pr-url" type="url" required value={prUrl} onChange={(event) => setPrUrl(event.target.value)}
          className="w-full rounded border border-slate-400 bg-white px-3 py-2" placeholder="https://github.com/owner/repo/pull/123" />
        <p className="text-sm text-slate-700">Public repository content is sent to the configured model provider for review.</p>
        <button disabled={submitting} className="rounded bg-slate-800 px-4 py-2 text-white disabled:opacity-50">
          {submitting ? "Submitting…" : "Submit review"}</button>
        {submissionError && <p role="alert" className="text-red-800">{submissionError}</p>}
      </form>
      <section className="mt-8" aria-label="Review history">
        <div className="flex items-center justify-between"><h2 className="text-xl font-semibold">Review history</h2>
          <button type="button" className="underline" onClick={() => setHistoryVersion((value) => value + 1)}>Refresh history</button></div>
        {historyLoading && <p role="status">Loading history…</p>}
        {historyError && <p role="alert" className="text-red-800">{historyError}</p>}
        {history && !historyLoading && history.items.length === 0 && <p>No reviews on this page.</p>}
        {history && history.items.length > 0 && <ul className="mt-2 space-y-2">
          {history.items.map((item) => <li key={item.id} className="rounded border border-slate-300 bg-white p-3">
            <button type="button" className="break-all text-left underline" onClick={() => {
              setInput(item.id); setReviewId(item.id); setRequest((value) => value + 1);
            }}>{item.pr_url}</button>
            <span className="ml-2">{item.status.replaceAll("_", " ")}</span>
          </li>)}
        </ul>}
        <div className="mt-3 flex gap-4">
          <button type="button" disabled={offset === 0 || historyLoading} className="underline disabled:opacity-40"
            onClick={() => setOffset(Math.max(0, offset - 20))}>Previous</button>
          <button type="button" disabled={historyLoading || history?.next_offset == null} className="underline disabled:opacity-40"
            onClick={() => { if (history?.next_offset != null) setOffset(history.next_offset); }}>Next</button>
        </div>
      </section>
      <p className="mt-8 text-slate-700">Or look up an existing review by its ID.</p>
      <form onSubmit={submit} className="mt-6 flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 font-medium" htmlFor="review-id">
          Review ID
          <input id="review-id" value={input} onChange={(event) => setInput(event.target.value)}
            className="w-80 max-w-full rounded border border-slate-400 bg-white px-3 py-2 font-normal" />
        </label>
        <button type="submit" className="rounded bg-slate-800 px-4 py-2 text-white">Load review</button>
      </form>
      {loading && <p role="status" className="mt-5">Loading review…</p>}
      {error && <p role="alert" className="mt-5 text-red-800">{error}</p>}
      {review && <section className="mt-6 rounded border border-slate-300 bg-white p-5" aria-label="Review status">
        <h2 className="text-xl font-semibold">Review status</h2>
        <p className="mt-2 text-sm" role="status">{connection === "connected" ? "Live updates connected" :
          connection === "disconnected" ? "Live updates disconnected; reconnecting. Displayed information may be out of date." :
          "Connecting live updates…"}</p>
        <p className="mt-2">Status: <strong>{review.status.replaceAll("_", " ")}</strong></p>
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
    </main>
  );
}
