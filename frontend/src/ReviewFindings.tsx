import { useEffect, useRef, useState, type FormEvent } from "react";
import { getEvidence, getPublicationPreview, publishPreview, saveLocal, updateFinding, type EvidenceLine, type EvidenceRange,
  type Finding, type FindingDisposition, type FindingEditChanges, type FindingSeverity, type PublicationPreview, type ReviewSummary } from "./api/client";

function EvidenceView({ reviewId, range }: { reviewId: string; range: EvidenceRange }): React.JSX.Element {
  const [lines, setLines] = useState<EvidenceLine[] | null>(null);
  const [error, setError] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => {
    controller.current?.abort();
  }, []);
  async function load(): Promise<void> {
    controller.current?.abort();
    const active = new AbortController(); controller.current = active;
    try { const result = await getEvidence(reviewId, range.id, active.signal);
      if (!active.signal.aborted) { setLines(result); setError(""); }
    } catch { if (!active.signal.aborted) setError("Evidence is unavailable or no longer valid."); }
  }
  return <div className="mt-2">
    <button type="button" className="underline" onClick={() => { void load(); }}>
      View evidence: {range.path} lines {range.start_line}–{range.end_line}
    </button>
    {error && <p role="alert">{error}</p>}
    {lines && <pre className="overflow-x-auto whitespace-pre-wrap rounded bg-slate-100 p-3">{lines.map((line) =>
      <span key={line.number}>{line.number}: {line.text}{"\n"}</span>)}</pre>}
  </div>;
}

const dispositionLabels: Record<FindingDisposition, string> = {
  pending: "Pending",
  accepted: "Accepted",
  dismissed: "Dismissed",
  edited: "Edited · included",
};

const dispositionStyles: Record<FindingDisposition, string> = {
  pending: "border-amber-200 bg-amber-50 text-amber-800",
  accepted: "border-emerald-200 bg-emerald-50 text-emerald-800",
  dismissed: "border-rose-200 bg-rose-50 text-rose-800",
  edited: "border-indigo-200 bg-indigo-50 text-indigo-800",
};

const severityStyles: Record<FindingSeverity, string> = {
  high: "border-rose-200 bg-rose-50 text-rose-800",
  medium: "border-amber-200 bg-amber-50 text-amber-800",
  low: "border-sky-200 bg-sky-50 text-sky-800",
};

function FindingCard({ review, finding, refresh }: { review: ReviewSummary; finding: Finding; refresh: () => void }): React.JSX.Element {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(finding.current.title);
  const [explanation, setExplanation] = useState(finding.current.explanation);
  const [severity, setSeverity] = useState<FindingSeverity>(finding.current.severity);
  const [scenario, setScenario] = useState(finding.current.failure_scenario);
  const [fix, setFix] = useState(finding.current.suggested_fix);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [publicationPreview, setPublicationPreview] = useState<PublicationPreview | null>(null);
  const [publicationPreviewError, setPublicationPreviewError] = useState("");
  const [publicationConfirmed, setPublicationConfirmed] = useState(false);
  const [publicationBusy, setPublicationBusy] = useState(false);
  const [publicationQueued, setPublicationQueued] = useState(false);
  const [retryingPreview, setRetryingPreview] = useState(false);
  const lock = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const publicationController = useRef<AbortController | null>(null);
  useEffect(() => () => {
    controller.current?.abort();
    publicationController.current?.abort();
  }, []);
  const editable = review.status === "awaiting_approval" && !review.decision_recorded;
  const current = finding.current;
  const original = finding.original;
  const originalDiffers = original.title !== current.title || original.explanation !== current.explanation ||
    original.severity !== current.severity || original.failure_scenario !== current.failure_scenario ||
    original.suggested_fix !== current.suggested_fix;
  const findingAttempts = review.publication_attempts
    .filter((attempt) => (attempt.finding_ids ?? []).includes(finding.stable_id))
    .slice()
    .sort((left, right) => left.id.localeCompare(right.id));
  const latestAttempt = findingAttempts.at(-1) ?? null;
  const publicationStatus = retryingPreview
    ? null
    : publicationQueued
      ? "publishing"
      : latestAttempt?.status === "published"
        ? "published"
        : latestAttempt?.status === "failed"
          ? "failed"
          : latestAttempt && ["prepared", "pending", "sending", "publishing", "unknown"].includes(latestAttempt.status)
            ? "publishing"
            : null;
  const publicationError = latestAttempt?.error
    ? latestAttempt.error === "github_rejected_permission"
      ? "GitHub denied the review. Check the token's Pull Requests write permission."
      : latestAttempt.error
    : "";

  async function change(disposition: FindingDisposition, changes: FindingEditChanges = {}): Promise<void> {
    if (lock.current) return;
    lock.current = true; setBusy(true); setError("");
    const active = new AbortController(); controller.current = active;
    try { await updateFinding(review.id, finding.stable_id, review.draft_revision, disposition, changes, active.signal);
      if (!active.signal.aborted) { setEditing(false); refresh(); }
    } catch (reason: unknown) { if (!active.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not update finding.");
    } finally { lock.current = false; if (!active.signal.aborted) setBusy(false); }
  }
  function openEditor(): void {
    setTitle(current.title);
    setExplanation(current.explanation);
    setSeverity(current.severity);
    setScenario(current.failure_scenario);
    setFix(current.suggested_fix);
    setError("");
    setEditing(true);
  }
  function cancelEditor(): void {
    setEditing(false);
    setError("");
  }
  function submit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const changes: FindingEditChanges = {
      title: title.trim(),
      explanation: explanation.trim(),
      severity,
      failure_scenario: scenario.trim(),
      suggested_fix: fix.trim(),
    };
    if (!changes.title || !changes.explanation || !changes.failure_scenario || !changes.suggested_fix) {
      setError("Complete all required fields before saving.");
      return;
    }
    void change("edited", changes);
  }
  async function prepareFindingPublication(): Promise<void> {
    if (publicationBusy) return;
    const active = new AbortController();
    publicationController.current = active;
    setPublicationBusy(true);
    setPublicationPreviewError("");
    setPublicationPreview(null);
    setPublicationConfirmed(false);
    try {
      const value = await getPublicationPreview(
        review.id,
        review.draft_revision,
        [finding.stable_id],
        crypto.randomUUID(),
        active.signal,
      );
      if (!active.signal.aborted) setPublicationPreview(value);
    } catch (reason: unknown) {
      if (!active.signal.aborted) {
        setPublicationPreviewError(reason instanceof Error ? reason.message : "Could not prepare publication.");
      }
    } finally {
      if (!active.signal.aborted) setPublicationBusy(false);
    }
  }
  async function publishFinding(): Promise<void> {
    if (!publicationPreview || !publicationConfirmed || publicationBusy) return;
    const active = new AbortController();
    publicationController.current = active;
    setPublicationBusy(true);
    setPublicationPreviewError("");
    setRetryingPreview(false);
    try {
      await publishPreview(
        review.id,
        review.draft_revision,
        [finding.stable_id],
        publicationPreview,
        crypto.randomUUID(),
        active.signal,
      );
      if (!active.signal.aborted) {
        setPublicationQueued(true);
        setPublicationConfirmed(false);
        refresh();
      }
    } catch (reason: unknown) {
      if (!active.signal.aborted) {
        setPublicationPreviewError(reason instanceof Error ? reason.message : "Could not queue publication.");
      }
    } finally {
      if (!active.signal.aborted) setPublicationBusy(false);
    }
  }

  return <article className="mt-4 rounded-xl border border-slate-200 bg-white p-4 shadow-sm sm:p-5">
    <div className="min-w-0">
      <h4 className="text-lg font-semibold leading-6 text-slate-900">{current.title}</h4>
      <div className="mt-2 flex flex-wrap gap-2" aria-label="Finding classification">
        <span className={`rounded-full border px-2.5 py-1 text-xs font-semibold capitalize ${severityStyles[current.severity]}`}>
          {current.severity} severity
        </span>
        <span className="rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs font-medium capitalize text-slate-700">
          {current.category}
        </span>
        <span className={`rounded-full border px-2.5 py-1 text-xs font-semibold ${dispositionStyles[finding.disposition]}`}>
          {dispositionLabels[finding.disposition]}
        </span>
      </div>
    </div>
    <p className="mt-3 break-all rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
      <span className="font-medium">Location:</span> {current.location.path} · {current.location.side} lines {current.location.start_line}–{current.location.end_line}
    </p>
    <p className="mt-3 whitespace-pre-wrap text-sm leading-6 text-slate-700">{current.explanation}</p>
    <div className="mt-3 grid gap-3 sm:grid-cols-2">
      <div>
        <h5 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Failure scenario</h5>
        <p className="mt-1 whitespace-pre-wrap text-sm leading-5 text-slate-700">{current.failure_scenario}</p>
      </div>
      <div>
        <h5 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Suggested fix</h5>
        <p className="mt-1 whitespace-pre-wrap text-sm leading-5 text-slate-700">{current.suggested_fix}</p>
      </div>
    </div>
    <p className="mt-3 text-xs text-slate-500">Confidence: {current.confidence} — {current.confidence_rationale}</p>
    {current.evidence.map((item, index) => {
      const range = review.evidence_ranges.find((entry) => entry.repository_id === String(item.source.repository_id) &&
        entry.revision === item.source.revision && entry.path === item.source.path && entry.content_sha256 === item.content_sha256 &&
        entry.start_line <= item.source.start_line && entry.end_line >= item.source.end_line);
      return range ? <EvidenceView key={`${range.id}:${index}`} reviewId={review.id} range={range} /> :
        <p key={index}>Evidence unavailable: {item.source.path} lines {item.source.start_line}–{item.source.end_line}</p>;
    })}
    {originalDiffers && <details className="mt-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2">
      <summary className="cursor-pointer text-sm font-medium text-slate-700">Original AI draft</summary>
      <dl className="mt-3 space-y-2 text-sm">
        <div><dt className="font-medium text-slate-600">Title</dt><dd className="whitespace-pre-wrap">{original.title}</dd></div>
        <div><dt className="font-medium text-slate-600">Explanation</dt><dd className="whitespace-pre-wrap">{original.explanation}</dd></div>
        <div><dt className="font-medium text-slate-600">Severity</dt><dd className="capitalize">{original.severity}</dd></div>
        <div><dt className="font-medium text-slate-600">Failure scenario</dt><dd className="whitespace-pre-wrap">{original.failure_scenario}</dd></div>
        <div><dt className="font-medium text-slate-600">Suggested fix</dt><dd className="whitespace-pre-wrap">{original.suggested_fix}</dd></div>
      </dl>
    </details>}
    {editable && !editing && <div className="mt-4 flex flex-wrap gap-2">
      <button type="button" className="rounded-lg bg-emerald-700 px-3 py-2 text-sm font-semibold text-white transition hover:bg-emerald-800 disabled:cursor-not-allowed disabled:opacity-50"
        disabled={busy || finding.disposition === "accepted"} onClick={() => { void change("accepted"); }}>Accept</button>
      <button type="button" className="rounded-lg border border-rose-300 bg-white px-3 py-2 text-sm font-semibold text-rose-700 transition hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-50"
        disabled={busy || finding.disposition === "dismissed"} onClick={() => { void change("dismissed"); }}>Dismiss</button>
      <button type="button" className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-semibold text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
        disabled={busy} onClick={openEditor}>Edit</button>
    </div>}
    {editable && editing && <form onSubmit={submit} className="mt-4 rounded-xl border border-indigo-100 bg-indigo-50/50 p-4">
      <h5 className="font-semibold text-slate-900">Edit finding</h5>
      <div className="mt-3 grid gap-3">
        <label className="text-sm font-medium text-slate-700">Title<input required maxLength={300} className="mt-1 block w-full rounded-lg border border-slate-300 bg-white p-2 text-sm" value={title} onChange={(e) => setTitle(e.target.value)} /></label>
        <label className="text-sm font-medium text-slate-700">Explanation<textarea required maxLength={4000} className="mt-1 block w-full rounded-lg border border-slate-300 bg-white p-2 text-sm" value={explanation} onChange={(e) => setExplanation(e.target.value)} /></label>
        <label className="text-sm font-medium text-slate-700">Severity<select className="mt-1 block w-full rounded-lg border border-slate-300 bg-white p-2 text-sm" value={severity}
          onChange={(e) => {
            const value = e.target.value;
            if (value === "high" || value === "medium" || value === "low") setSeverity(value);
          }}>
          <option value="high">High</option><option value="medium">Medium</option><option value="low">Low</option>
        </select></label>
        <label className="text-sm font-medium text-slate-700">Failure scenario<textarea required maxLength={4000} className="mt-1 block w-full rounded-lg border border-slate-300 bg-white p-2 text-sm" value={scenario} onChange={(e) => setScenario(e.target.value)} /></label>
        <label className="text-sm font-medium text-slate-700">Suggested fix<textarea required maxLength={4000} className="mt-1 block w-full rounded-lg border border-slate-300 bg-white p-2 text-sm" value={fix} onChange={(e) => setFix(e.target.value)} /></label>
      </div>
      <div className="mt-4 flex gap-2">
        <button type="submit" disabled={busy} className="rounded-lg bg-indigo-700 px-3 py-2 text-sm font-semibold text-white transition hover:bg-indigo-800 disabled:cursor-not-allowed disabled:opacity-50">Save changes</button>
        <button type="button" disabled={busy} onClick={cancelEditor} className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-semibold text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50">Cancel</button>
      </div>
    </form>}
    {editable && (finding.disposition === "accepted" || finding.disposition === "edited") &&
      publicationStatus && <div className="mt-4" aria-live="polite">
        {publicationStatus === "publishing" && <div className="flex items-center gap-3 rounded-lg border border-sky-200 bg-sky-50 px-3 py-3 text-sm text-sky-900">
          <span className="h-4 w-4 animate-spin rounded-full border-2 border-sky-300 border-t-sky-700" aria-hidden="true" />
          <div><p className="font-semibold">Publishing to GitHub</p><p className="mt-0.5 text-xs text-sky-700">The review worker is processing this finding.</p></div>
        </div>}
        {publicationStatus === "published" && <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-3 text-sm text-emerald-900">
          <p className="font-semibold">Published to GitHub</p>
          {latestAttempt?.github_url && <a className="mt-1 inline-block font-medium underline" href={latestAttempt.github_url} target="_blank" rel="noreferrer">View published review</a>}
        </div>}
        {publicationStatus === "failed" && <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-3 text-sm text-rose-900">
          <p className="font-semibold">Publication failed</p>
          <p className="mt-1 text-xs">{publicationError || "GitHub rejected or could not complete the review."}</p>
          <button type="button" disabled={publicationBusy}
            className="mt-3 rounded-lg border border-rose-300 bg-white px-3 py-2 text-xs font-semibold text-rose-800 hover:bg-rose-100 disabled:opacity-50"
            onClick={() => { setRetryingPreview(true); void prepareFindingPublication(); }}>Retry publication</button>
        </div>}
      </div>}
    {editable && (finding.disposition === "accepted" || finding.disposition === "edited") &&
      !publicationStatus &&
      <div className="mt-4 rounded-lg border border-sky-200 bg-sky-50 p-3" aria-label="Publish this finding">
        <button type="button" disabled={publicationBusy || publicationQueued}
          className="rounded-lg border border-sky-700 bg-white px-3 py-2 text-sm font-semibold text-sky-800 transition hover:bg-sky-100 disabled:cursor-not-allowed disabled:opacity-50"
          onClick={() => { void prepareFindingPublication(); }}>
          {publicationQueued ? "Publication queued" : "Publish this finding as a GitHub comment"}
        </button>
        {publicationPreviewError && <p role="alert" className="mt-2 text-sm text-rose-700">{publicationPreviewError}</p>}
        {publicationPreview && <div className="mt-3">
          <p className="text-sm font-medium">Exact payload SHA-256: {publicationPreview.payload_sha256}</p>
          <pre className="mt-2 overflow-x-auto whitespace-pre-wrap rounded bg-white p-3 text-xs">
            {JSON.stringify(publicationPreview.payload, null, 2)}
          </pre>
          <label className="mt-3 flex items-start gap-2 text-sm">
            <input type="checkbox" checked={publicationConfirmed}
              onChange={(event) => setPublicationConfirmed(event.target.checked)} />
            <span>I confirm this exact COMMENT preview and captured snapshot for this finding.</span>
          </label>
          <button type="button" disabled={!publicationConfirmed || publicationBusy || publicationQueued}
            className="mt-3 rounded-lg bg-sky-800 px-3 py-2 text-sm font-semibold text-white transition hover:bg-sky-900 disabled:cursor-not-allowed disabled:opacity-50"
            onClick={() => { void publishFinding(); }}>
            Confirm and publish this finding
          </button>
        </div>}
      </div>}
    {error && <p role="alert" className="mt-3 text-sm text-rose-700">{error}</p>}
  </article>;
}

export function ReviewFindings({ review, refresh }: { review: ReviewSummary; refresh: () => void }): React.JSX.Element {
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<PublicationPreview | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [previewBusy, setPreviewBusy] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [published, setPublished] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const previewController = useRef<AbortController | null>(null);
  const lock = useRef(false);
  const decision = useRef<{ signature: string; key: string } | null>(null);
  useEffect(() => () => { controller.current?.abort(); previewController.current?.abort(); }, []);
  const selected = review.findings.filter((item) => item.disposition === "accepted" || item.disposition === "edited");
  async function preparePreview(): Promise<void> {
    if (previewBusy) return;
    const active = new AbortController(); previewController.current = active;
    setPreviewBusy(true); setPreviewError(""); setPreview(null);
    try {
      const value = await getPublicationPreview(review.id, review.draft_revision,
        selected.map((item) => item.stable_id), crypto.randomUUID(), active.signal);
      if (!active.signal.aborted) setPreview(value);
    } catch (reason: unknown) { if (!active.signal.aborted) setPreviewError(reason instanceof Error ? reason.message : "Could not prepare preview."); }
    finally { if (!active.signal.aborted) setPreviewBusy(false); }
  }
  async function save(): Promise<void> {
    if (lock.current) return;
    const ids = selected.map((item) => item.stable_id).sort();
    const signature = JSON.stringify([review.id, review.draft_revision, ids]);
    if (decision.current?.signature !== signature) decision.current = { signature, key: crypto.randomUUID() };
    const active = new AbortController(); controller.current = active;
    lock.current = true; setBusy(true); setError("");
    try { await saveLocal(review.id, review.draft_revision, ids, decision.current.key, active.signal);
      if (!active.signal.aborted) { setSaved(true); refresh(); }
    } catch (reason: unknown) { if (!active.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not save review.");
    } finally { lock.current = false; if (!active.signal.aborted) setBusy(false); }
  }
  async function publish(): Promise<void> {
    if (!preview || !confirmed || lock.current) return;
    const active = new AbortController(); controller.current = active;
    lock.current = true; setBusy(true); setError("");
    try {
      await publishPreview(review.id, review.draft_revision,
        selected.map((item) => item.stable_id).sort(), preview, crypto.randomUUID(), active.signal);
      if (!active.signal.aborted) { setPublished(true); refresh(); }
    } catch (reason: unknown) {
      if (!active.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not publish the review.");
    } finally { lock.current = false; if (!active.signal.aborted) setBusy(false); }
  }
  return <section className="mt-6" aria-label="Findings">
    <h3 className="text-lg font-semibold">Findings</h3>
    {review.findings.length === 0 && <p>No supported findings in this draft.</p>}
    {review.findings.map((item) => <FindingCard key={`${item.stable_id}:${review.draft_revision}`} review={review} finding={item} refresh={refresh} />)}
    {review.status === "awaiting_approval" && !review.decision_recorded && <div className="mt-6 rounded-xl border border-slate-200 bg-slate-50 p-4">
      <h3 className="font-semibold">Save-local preview</h3>
      <p>Draft revision {review.draft_revision}; repository {review.snapshot.repo_identity ?? "unavailable"}; base {review.snapshot.base_sha ?? "unavailable"}; merge base {review.snapshot.merge_base_sha ?? "unavailable"}; reviewed head {review.snapshot.head_sha ?? "unavailable"}.</p>
      <p>Only accepted or edited findings are saved. Pending and dismissed findings are excluded.</p>
      {selected.length === 0 ? <p>No findings selected.</p> : <ul className="mt-2 list-disc pl-5">
        {selected.map((item) => <li key={item.stable_id} className="whitespace-pre-wrap">
          <strong>{item.current.title}</strong> ({item.current.severity}, {item.current.category}) — {item.current.location.path}:{item.current.location.start_line}–{item.current.location.end_line} ({item.current.location.side})
        </li>)}
      </ul>}
      <div className="mt-4">
        <button type="button" disabled={previewBusy || selected.length === 0} className="underline disabled:opacity-50"
          onClick={() => { void preparePreview(); }}>Preview GitHub COMMENT payload</button>
        <p className="text-sm">Preview only. Publication is disabled unless ENABLE_GITHUB_PUBLISH=true and a server-side GitHub token is configured.</p>
        {previewError && <p role="alert" className="text-red-800">{previewError}</p>}
        {preview && <div>
          <p>Payload SHA-256: {preview.payload_sha256}</p>
          <pre className="overflow-x-auto whitespace-pre-wrap rounded bg-slate-100 p-3">{JSON.stringify(preview.payload, null, 2)}</pre>
          <label className="mt-3 block">
            <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />{" "}
            I confirm this exact COMMENT preview and captured snapshot.
          </label>
          <button type="button" disabled={!confirmed || busy || published} onClick={() => { void publish(); }}
            className="mt-3 rounded bg-slate-800 px-4 py-2 text-white disabled:opacity-50">
            {published ? "Publication queued" : "Publish approved findings"}
          </button>
        </div>}
      </div>
      <button type="button" disabled={busy || saved} onClick={() => { void save(); }}
        className="mt-3 rounded bg-slate-800 px-4 py-2 text-white disabled:opacity-50">{saved ? "Decision saved" : "Save local review"}</button>
      {error && <p role="alert" className="mt-2 text-red-800">{error}</p>}
    </div>}
    {review.status === "awaiting_approval" && review.decision_recorded && <p className="mt-4">Decision saved; waiting for the worker to finish.</p>}
  </section>;
}
