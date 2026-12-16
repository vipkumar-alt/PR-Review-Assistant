import { useEffect, useRef, useState, type FormEvent } from "react";
import { getEvidence, getPublicationPreview, publishPreview, saveLocal, updateFinding, type EvidenceLine, type EvidenceRange,
  type Finding, type PublicationPreview, type ReviewSummary } from "./api/client";

function EvidenceView({ reviewId, range }: { reviewId: string; range: EvidenceRange }): React.JSX.Element {
  const [lines, setLines] = useState<EvidenceLine[] | null>(null);
  const [error, setError] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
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

function FindingCard({ review, finding, refresh }: { review: ReviewSummary; finding: Finding; refresh: () => void }): React.JSX.Element {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(finding.current.title);
  const [explanation, setExplanation] = useState(finding.current.explanation);
  const [scenario, setScenario] = useState(finding.current.failure_scenario);
  const [fix, setFix] = useState(finding.current.suggested_fix);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const lock = useRef(false);
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const editable = review.status === "awaiting_approval" && !review.decision_recorded;
  async function change(disposition: string, changes: Record<string, string> = {}): Promise<void> {
    if (lock.current) return;
    lock.current = true; setBusy(true); setError("");
    const active = new AbortController(); controller.current = active;
    try { await updateFinding(review.id, finding.stable_id, review.draft_revision, disposition, changes, active.signal);
      if (!active.signal.aborted) { setEditing(false); refresh(); }
    } catch (reason: unknown) { if (!active.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not update finding.");
    } finally { lock.current = false; if (!active.signal.aborted) setBusy(false); }
  }
  function submit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    void change("edited", { title, explanation, failure_scenario: scenario, suggested_fix: fix });
  }
  const current = finding.current;
  return <article className="mt-4 rounded border border-slate-300 p-4">
    <h4 className="font-semibold">{current.title}</h4>
    <p>{current.severity} severity · {current.category} · {finding.disposition}</p>
    <p className="mt-2 break-all">{current.location.path} ({current.location.side}) lines {current.location.start_line}–{current.location.end_line}</p>
    <p className="mt-2 whitespace-pre-wrap">{current.explanation}</p>
    <p className="mt-2 whitespace-pre-wrap"><strong>Failure scenario:</strong> {current.failure_scenario}</p>
    <p className="mt-2 whitespace-pre-wrap"><strong>Suggested fix:</strong> {current.suggested_fix}</p>
    <p className="mt-2">Confidence: {current.confidence} — {current.confidence_rationale}</p>
    {current.evidence.map((item, index) => {
      const range = review.evidence_ranges.find((entry) => entry.repository_id === String(item.source.repository_id) &&
        entry.revision === item.source.revision && entry.path === item.source.path && entry.content_sha256 === item.content_sha256 &&
        entry.start_line <= item.source.start_line && entry.end_line >= item.source.end_line);
      return range ? <EvidenceView key={`${range.id}:${index}`} reviewId={review.id} range={range} /> :
        <p key={index}>Evidence unavailable: {item.source.path} lines {item.source.start_line}–{item.source.end_line}</p>;
    })}
    <details className="mt-3"><summary>Original finding</summary>
      <p className="whitespace-pre-wrap">{finding.original.title}: {finding.original.explanation}</p>
      <p>{finding.original.severity} severity · {finding.original.category} · {finding.original.location.path}:{finding.original.location.start_line}–{finding.original.location.end_line} ({finding.original.location.side})</p>
      <p className="whitespace-pre-wrap">Failure scenario: {finding.original.failure_scenario}</p>
      <p className="whitespace-pre-wrap">Suggested fix: {finding.original.suggested_fix}</p>
      <p>Confidence: {finding.original.confidence} — {finding.original.confidence_rationale}</p>
    </details>
    {editable && <div className="mt-3 flex flex-wrap gap-3">
      <button type="button" className="underline" disabled={busy} onClick={() => { void change("accepted"); }}>Accept</button>
      <button type="button" className="underline" disabled={busy} onClick={() => { void change("dismissed"); }}>Dismiss</button>
      <button type="button" className="underline" disabled={busy} onClick={() => setEditing(!editing)}>Edit</button>
    </div>}
    {editable && editing && <form onSubmit={submit} className="mt-3 flex flex-col gap-2">
      <label>Title<input required maxLength={300} className="block w-full border p-2" value={title} onChange={(e) => setTitle(e.target.value)} /></label>
      <label>Explanation<textarea required maxLength={4000} className="block w-full border p-2" value={explanation} onChange={(e) => setExplanation(e.target.value)} /></label>
      <label>Failure scenario<textarea required maxLength={4000} className="block w-full border p-2" value={scenario} onChange={(e) => setScenario(e.target.value)} /></label>
      <label>Suggested fix<textarea required maxLength={4000} className="block w-full border p-2" value={fix} onChange={(e) => setFix(e.target.value)} /></label>
      <button type="submit" disabled={busy} className="self-start underline">Save edit</button>
    </form>}
    {error && <p role="alert" className="mt-2 text-red-800">{error}</p>}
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
    {review.status === "awaiting_approval" && !review.decision_recorded && <div className="mt-6 rounded border border-slate-300 p-4">
      <h3 className="font-semibold">Save-local preview</h3>
      <p>Draft revision {review.draft_revision}; repository {review.snapshot.repo_identity ?? "unavailable"}; base {review.snapshot.base_sha ?? "unavailable"}; merge base {review.snapshot.merge_base_sha ?? "unavailable"}; reviewed head {review.snapshot.head_sha ?? "unavailable"}.</p>
      <p>Only accepted or edited findings are saved. Pending and dismissed findings are excluded.</p>
      {selected.length === 0 ? <p>No findings selected.</p> : <ul className="mt-2 list-disc pl-5">
        {selected.map((item) => <li key={item.stable_id} className="whitespace-pre-wrap">
          <strong>{item.current.title}</strong> ({item.current.severity}, {item.current.category}) — repository {item.current.location.repository_id}, revision {item.current.location.revision}, {item.current.location.path}:{item.current.location.start_line}–{item.current.location.end_line} ({item.current.location.side})
          <p>{item.current.explanation}</p><p>Failure scenario: {item.current.failure_scenario}</p>
          <p>Suggested fix: {item.current.suggested_fix}</p>
          <p>Confidence: {item.current.confidence} — {item.current.confidence_rationale}</p>
          {item.current.evidence.map((evidence, index) => <p key={index} className="break-all">
            Evidence: repository {evidence.source.repository_id}, {evidence.source.revision}, {evidence.source.path}:{evidence.source.start_line}–{evidence.source.end_line} ({evidence.source.side}), SHA-256 {evidence.content_sha256}
          </p>)}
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
