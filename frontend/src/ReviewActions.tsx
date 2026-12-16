import { useEffect, useRef, useState } from "react";
import { cancelReview, deleteReview, retryReview, type ReviewSummary } from "./api/client";

export function ReviewActions({ review, refresh, deleted, retried }: {
  review: ReviewSummary; refresh: () => void; deleted: () => void; retried: (id: string) => void;
}): React.JSX.Element {
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const lock = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const retryKey = useRef<string | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const canCancel = ["queued", "running", "awaiting_approval"].includes(review.status) &&
    !review.cancellation_requested && !review.deletion_requested;
  const canDelete = ["awaiting_approval", "completed", "failed", "cancelled", "unsupported", "stale"].includes(review.status) &&
    !["pending", "publishing", "unknown"].includes(review.publication_status);
  const canRetry = ["failed", "stale"].includes(review.status) && !review.deletion_requested &&
    !["pending", "publishing", "unknown"].includes(review.publication_status);
  async function act(action: "cancel" | "delete" | "retry"): Promise<void> {
    if (lock.current || (action === "delete" && !confirmDelete)) return;
    const active = new AbortController(); controller.current = active;
    lock.current = true; setBusy(true); setError(""); setMessage("");
    try {
      if (action === "cancel") {
        await cancelReview(review.id, active.signal);
        if (!active.signal.aborted) { setMessage("Cancellation requested."); refresh(); }
      } else if (action === "retry") {
        retryKey.current ??= crypto.randomUUID();
        const id = await retryReview(review.id, retryKey.current, active.signal);
        if (!active.signal.aborted) retried(id);
      } else {
        await deleteReview(review.id, active.signal);
        if (!active.signal.aborted) deleted();
      }
    } catch (reason: unknown) {
      if (!active.signal.aborted) setError(reason instanceof Error ? reason.message : "The action failed.");
    } finally {
      lock.current = false;
      if (!active.signal.aborted) setBusy(false);
    }
  }
  return <section className="mt-5 rounded border border-slate-300 p-4" aria-label="Review actions">
    <h3 className="font-semibold">Review actions</h3>
    {review.cancellation_requested && <p>Cancellation requested; active work will stop between operations.</p>}
    {review.deletion_requested && <p>Local deletion is incomplete. Retry deletion to finish cleanup.</p>}
    {canCancel && <button type="button" disabled={busy} onClick={() => { void act("cancel"); }} className="mt-2 underline disabled:opacity-50">Cancel review</button>}
    {canRetry && <button type="button" disabled={busy} onClick={() => { void act("retry"); }} className="mt-2 underline disabled:opacity-50">Retry as new review</button>}
    {canDelete && <div className="mt-3"><label className="flex items-start gap-2">
      <input type="checkbox" checked={confirmDelete} disabled={busy} onChange={(event) => setConfirmDelete(event.target.checked)} />
      <span>Delete this local review, findings, cached evidence and checkpoints. GitHub content is unaffected.</span>
    </label><button type="button" disabled={busy || !confirmDelete} onClick={() => { void act("delete"); }} className="mt-2 underline disabled:opacity-50">Delete local review</button></div>}
    {!canDelete && ["pending", "publishing", "unknown"].includes(review.publication_status) && <p>Local deletion is unavailable while publication is unresolved.</p>}
    {busy && <p role="status">Working…</p>}
    {message && <p role="status">{message}</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
