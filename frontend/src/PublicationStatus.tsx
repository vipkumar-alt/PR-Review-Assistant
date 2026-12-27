import { useEffect, useRef, useState } from "react";
import { resolvePublication, type PublicationAttempt, type ReviewSummary } from "./api/client";

function githubUrl(value: string): string | null {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === "github.com" && !url.port &&
      !url.username && !url.password && /^\/[^/]+\/[^/]+\/pull\/\d+\/?$/.test(url.pathname)
      ? value : null;
  } catch { return null; }
}

export function PublicationStatus({ review, refresh }: { review: ReviewSummary; refresh: () => void }): React.JSX.Element {
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const controller = useRef<AbortController | null>(null);
  const busy = useRef(false);
  useEffect(() => () => controller.current?.abort(), []);
  const attempt = review.publication_attempts.find((item) => item.status === "unknown");
  const publishedAttempt = review.publication_attempts.find((item) => item.status === "published");
  const attested = review.publication_attempts.some((item) => item.resolution === "operator_attested_not_published");
  const pr = githubUrl(review.pr_url);
  const head = review.snapshot.head_sha;
  let reviewLink: string | null = null;
  if (pr && publishedAttempt?.github_url && publishedAttempt.github_review_id && /^\d+$/.test(publishedAttempt.github_review_id)) {
    try {
      const url = new URL(publishedAttempt.github_url);
      const base = new URL(pr);
      if (url.origin === base.origin && url.pathname.replace(/\/$/, "") === base.pathname.replace(/\/$/, "") &&
          !url.username && !url.password && !url.search && url.hash === `#pullrequestreview-${publishedAttempt.github_review_id}`) reviewLink = url.href;
    } catch { reviewLink = null; }
  }
  async function resolve(item: PublicationAttempt): Promise<void> {
    if (!confirmed || !head || busy.current) return;
    busy.current = true;
    const request = new AbortController();
    controller.current = request;
    setPending(true); setError("");
    try {
      await resolvePublication(review.id, item, head, request.signal);
      if (!request.signal.aborted) { setConfirmed(false); refresh(); }
    } catch (reason: unknown) {
      if (!request.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not record the resolution.");
    } finally {
      busy.current = false;
      if (!request.signal.aborted) setPending(false);
    }
  }
  const messages: Record<string, string> = {
    not_requested: "Not requested. The local review has not been published to GitHub.",
    pending: "Publication is pending.", publishing: "Publication is in progress.",
    published: "Published to GitHub.", failed: "Publication failed or was closed by the operator.",
    unknown: "Publication status unknown. A review may have been posted to GitHub.",
  };
  return <section className="mt-5 rounded border border-slate-300 p-4" aria-label="GitHub publication">
    <h3 className="font-semibold">GitHub publication</h3>
    <p>{messages[review.publication_status] ?? "Publication status unavailable. Reload the review."}</p>
    {review.publication_status === "failed" && <p className="mt-2 text-sm text-rose-800">
      {review.publication_attempts.find((item) => item.status === "failed")?.error
        ? `GitHub rejected the review: ${({
            github_rejected_permission: "the token lacks Pull Requests write permission or GitHub denied the account",
            github_rejected_authentication: "authentication failed",
            github_rejected_not_found: "the pull request or repository was not found",
            github_rejected_validation: "the COMMENT payload was rejected",
            github_rejected_rate_limited: "GitHub rate limits were exceeded",
            github_rejected_bad_request: "GitHub rejected the request format",
            github_rejected: "GitHub returned a rejection",
          } as Record<string, string>)[review.publication_attempts.find((item) => item.status === "failed")?.error ?? ""] ?? "see the persisted publication error"}`
        : "GitHub rejected or failed the publication request."}
    </p>}
    {review.publication_status === "published" && reviewLink && <a className="underline" href={reviewLink} target="_blank" rel="noreferrer">View published review on GitHub</a>}
    {attested && <p className="mt-2">The operator attested that this review was not published; GitHub did not verify this assertion.</p>}
    {review.publication_status === "unknown" && <>
      <p className="mt-2">Do not assume a missing result means the review was not posted. Check the pull request on GitHub before resolving this status.</p>
      {pr && <a className="underline" href={pr} target="_blank" rel="noreferrer">Open pull request on GitHub</a>}
      {attempt && <p className="mt-2 break-all text-sm">Reviewed head: {head ?? "unavailable"}<br />Payload SHA-256: {attempt.payload_sha256}</p>}
      {attempt?.resolution_available && head && pr ? <div className="mt-3">
        <label className="flex items-start gap-2"><input type="checkbox" checked={confirmed} disabled={pending}
          onChange={(event) => setConfirmed(event.target.checked)} />
          <span>I checked GitHub and verified this exact review was not published. This is my assertion, not a result verified by the assistant.</span></label>
        <button type="button" disabled={!confirmed || pending} onClick={() => { void resolve(attempt); }}
          className="mt-3 rounded bg-slate-800 px-4 py-2 text-white disabled:opacity-50">{pending ? "Recording…" : "Record not published"}</button>
      </div> : <p className="mt-2">Resolution is unavailable while reconciliation is running or the review details are incomplete.</p>}
      {error && <p role="alert" className="mt-2 text-red-800">{error}</p>}
    </>}
  </section>;
}
