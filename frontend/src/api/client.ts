const configuredApiBaseUrl = import.meta.env.VITE_API_BASE_URL;

export const apiBaseUrl = configuredApiBaseUrl ?? "http://127.0.0.1:8000";

export interface ReviewSummary {
  id: string;
  pr_url: string;
  status: string;
  draft_revision: number;
  decision_recorded: boolean;
  error: string | null;
  error_detail?: string | null;
  coverage: Record<string, unknown> | null;
  snapshot: Record<string, string | null>;
  findings: Finding[];
  evidence_ranges: EvidenceRange[];
  files: FileCoverage[];
  source_limitations: SourceLimitation[];
  publication_status: string;
  publication_attempts: PublicationAttempt[];
  cancellation_requested: boolean;
  deletion_requested: boolean;
}

export interface PublicationAttempt { id: string; status: string; payload_sha256: string; resolution: string | null;
  resolution_available: boolean; github_review_id: string | null; github_url: string | null; error?: string | null;
  finding_ids?: string[] }

export interface FileCoverage { path: string; side: string; skip_reason: string | null; scope_status: string | null }
export interface SourceLimitation { path: string; side: string; status: string; repository_id: string; revision: string; failure_kind: string | null }
export interface HistoryItem { id: string; pr_url: string; status: string; created_at: string }
export interface ReviewHistory { items: HistoryItem[]; next_offset: number | null }
export const REVIEW_HISTORY_PAGE_SIZE = 5;
export interface Location { repository_id: number; revision: string; path: string; side: string; start_line: number; end_line: number }
export type FindingSeverity = "high" | "medium" | "low";
export type FindingDisposition = "pending" | "accepted" | "dismissed" | "edited";
export interface FindingContent { title: string; severity: FindingSeverity; category: string; explanation: string;
  failure_scenario: string; suggested_fix: string; confidence: string; confidence_rationale: string;
  location: Location; evidence: { source: Location; content_sha256: string }[] }
export interface FindingEditChanges {
  title?: string;
  explanation?: string;
  severity?: FindingSeverity;
  failure_scenario?: string;
  suggested_fix?: string;
}
export interface Finding { stable_id: string; disposition: FindingDisposition; original: FindingContent; current: FindingContent }
export interface EvidenceRange { id: string; repository_id: string; revision: string; path: string;
  start_line: number; end_line: number; content_sha256: string }
export interface EvidenceLine { number: number; text: string }
export interface PublicationPreview { payload: Record<string, unknown>; payload_sha256: string; confirmation_sha256: string; preview_id: string }

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function fileCoverage(value: unknown): value is FileCoverage {
  return object(value) && typeof value.path === "string" && typeof value.side === "string" &&
    (value.skip_reason === null || typeof value.skip_reason === "string") &&
    (value.scope_status === null || typeof value.scope_status === "string");
}

function sourceLimitation(value: unknown): value is SourceLimitation {
  return object(value) && typeof value.path === "string" && typeof value.side === "string" &&
    typeof value.status === "string" && typeof value.repository_id === "string" &&
    typeof value.revision === "string" && (value.failure_kind === null || typeof value.failure_kind === "string");
}

function location(value: unknown): value is Location {
  return object(value) && typeof value.repository_id === "number" && typeof value.revision === "string" &&
    typeof value.path === "string" && typeof value.side === "string" &&
    typeof value.start_line === "number" && typeof value.end_line === "number";
}

function findingSeverity(value: unknown): value is FindingSeverity {
  return value === "high" || value === "medium" || value === "low";
}

function findingDisposition(value: unknown): value is FindingDisposition {
  return value === "pending" || value === "accepted" || value === "dismissed" || value === "edited";
}

function findingContent(value: unknown): value is FindingContent {
  return object(value) && findingSeverity(value.severity) &&
    ["title", "category", "explanation", "failure_scenario", "suggested_fix", "confidence",
      "confidence_rationale"].every((key) => typeof value[key] === "string") &&
    location(value.location) && Array.isArray(value.evidence) && value.evidence.every((item: unknown) =>
      object(item) && location(item.source) && typeof item.content_sha256 === "string");
}

function finding(value: unknown): value is Finding {
  return object(value) && typeof value.stable_id === "string" && findingDisposition(value.disposition) &&
    findingContent(value.original) && findingContent(value.current);
}

function evidenceRange(value: unknown): value is EvidenceRange {
  return object(value) && typeof value.id === "string" && typeof value.repository_id === "string" &&
    typeof value.revision === "string" && typeof value.path === "string" &&
    typeof value.start_line === "number" && typeof value.end_line === "number" && typeof value.content_sha256 === "string";
}

function publicationAttempt(value: unknown): value is PublicationAttempt {
  return object(value) && typeof value.id === "string" && typeof value.status === "string" &&
    typeof value.payload_sha256 === "string" && typeof value.resolution_available === "boolean" &&
    (value.resolution === null || typeof value.resolution === "string") &&
    (value.github_review_id === null || typeof value.github_review_id === "string") &&
    (value.github_url === null || typeof value.github_url === "string") &&
    (value.error === undefined || value.error === null || typeof value.error === "string") &&
    (value.finding_ids === undefined || (
      Array.isArray(value.finding_ids) && value.finding_ids.every((item) => typeof item === "string")
    ));
}

export async function submitReview(prUrl: string, signal: AbortSignal): Promise<string> {
  const response = await fetch(`${apiBaseUrl}/api/reviews`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pr_url: prUrl }), signal,
  });
  if (!response.ok) throw new Error(response.status === 422 ? "Enter a canonical public GitHub pull request URL." : "Could not submit review.");
  const value: unknown = await response.json();
  if (!object(value) || typeof value.review_id !== "string") throw new Error("The server returned an invalid review ID.");
  return value.review_id;
}

export async function getHistory(offset: number, signal: AbortSignal): Promise<ReviewHistory> {
  const response = await fetch(`${apiBaseUrl}/api/reviews?limit=${REVIEW_HISTORY_PAGE_SIZE}&offset=${offset}`, { signal });
  if (!response.ok) throw new Error("Could not load review history.");
  const value: unknown = await response.json();
  if (!object(value) || !Array.isArray(value.items) || !(value.next_offset === null ||
      (typeof value.next_offset === "number" && Number.isInteger(value.next_offset) && value.next_offset >= 0)) ||
      !value.items.every((item: unknown) => object(item) && typeof item.id === "string" &&
        typeof item.pr_url === "string" && typeof item.status === "string" && typeof item.created_at === "string")) {
    throw new Error("The server returned invalid review history.");
  }
  return { items: value.items as HistoryItem[], next_offset: value.next_offset };
}

export async function getWorkerAvailability(signal: AbortSignal): Promise<"available" | "unavailable" | "unknown"> {
  const response = await fetch(`${apiBaseUrl}/api/health/ready`, { signal });
  if (!response.ok) return "unknown";
  const value: unknown = await response.json();
  if (!object(value) || !["available", "unavailable", "unknown"].includes(String(value.worker))) {
    return "unknown";
  }
  return value.worker as "available" | "unavailable" | "unknown";
}

export async function getReview(id: string, signal: AbortSignal): Promise<ReviewSummary> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(id)}`, { signal });
  if (!response.ok) {
    throw new Error(response.status === 404 ? "Review not found." : "Could not load review.");
  }
  const value: unknown = await response.json();
  if (!object(value) || typeof value.id !== "string" || typeof value.pr_url !== "string" || typeof value.status !== "string" ||
      typeof value.publication_status !== "string" || !Array.isArray(value.publication_attempts) ||
      !value.publication_attempts.every(publicationAttempt) ||
      typeof value.cancellation_requested !== "boolean" || typeof value.deletion_requested !== "boolean" ||
      typeof value.draft_revision !== "number" || typeof value.decision_recorded !== "boolean" ||
      !(value.error === null || typeof value.error === "string") ||
      !(value.error_detail === undefined || value.error_detail === null || typeof value.error_detail === "string") ||
      !(value.coverage === null || object(value.coverage)) || !object(value.snapshot) ||
      !Object.values(value.snapshot).every((item) => item === null || typeof item === "string") ||
      !Array.isArray(value.findings) || !value.findings.every(finding) ||
      !Array.isArray(value.evidence_ranges) || !value.evidence_ranges.every(evidenceRange) || !Array.isArray(value.files) ||
      !value.files.every(fileCoverage) || !Array.isArray(value.source_limitations) ||
      !value.source_limitations.every(sourceLimitation)) {
    throw new Error("The server returned an invalid review.");
  }
  return {
    id: value.id, pr_url: value.pr_url, status: value.status, draft_revision: value.draft_revision,
    decision_recorded: value.decision_recorded, error: value.error, error_detail: value.error_detail ?? null, coverage: value.coverage,
    snapshot: value.snapshot as Record<string, string | null>, findings: value.findings,
    files: value.files, source_limitations: value.source_limitations, evidence_ranges: value.evidence_ranges,
    publication_status: value.publication_status, publication_attempts: value.publication_attempts,
    cancellation_requested: value.cancellation_requested, deletion_requested: value.deletion_requested,
  };
}

export async function cancelReview(reviewId: string, signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/cancel`, { method: "POST", signal });
  if (!response.ok) throw new Error(response.status === 404 ? "Review not found." : "Could not request cancellation. Reload the review.");
}

export async function retryReview(reviewId: string, key: string, signal: AbortSignal): Promise<string> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/retry`, {
    method: "POST", headers: { "Content-Type": "application/json" }, signal, body: JSON.stringify({ idempotency_key: key }),
  });
  if (!response.ok) throw new Error(response.status === 409 ? "The review is no longer eligible for retry. Reload the review." : "Could not retry the review. Check history before trying again.");
  const value: unknown = await response.json();
  if (!object(value) || typeof value.review_id !== "string") throw new Error("The server returned an invalid review ID.");
  return value.review_id;
}

export async function deleteReview(reviewId: string, signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}`, { method: "DELETE", signal });
  if (!response.ok) throw new Error(response.status === 409 ? "The review is active or publication is unresolved. Reload and try again later." :
    "Could not finish local deletion. Reload the review and try again.");
}

export async function resolvePublication(reviewId: string, attempt: PublicationAttempt, head: string,
  signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/publication-attempts/${encodeURIComponent(attempt.id)}/resolve`, {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ payload_sha256: attempt.payload_sha256, head_sha: head, confirmed_verified_not_published: true }),
  });
  if (!response.ok) throw new Error(response.status === 409 ? "The publication state changed. Reload the review and check GitHub again." : "Could not record the resolution. Reload the review before retrying.");
}

export async function getEvidence(reviewId: string, id: string, signal: AbortSignal): Promise<EvidenceLine[]> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/evidence/${encodeURIComponent(id)}`, { signal });
  if (!response.ok) throw new Error("Evidence is unavailable or no longer valid.");
  const value: unknown = await response.json();
  if (!object(value) || !Array.isArray(value.lines) || !value.lines.every((line: unknown) =>
    object(line) && typeof line.number === "number" && typeof line.text === "string")) {
    throw new Error("The server returned invalid evidence.");
  }
  return value.lines as EvidenceLine[];
}

export async function updateFinding(reviewId: string, findingId: string, revision: number,
  disposition: FindingDisposition, changes: FindingEditChanges, signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/findings/${encodeURIComponent(findingId)}`,
    { method: "PATCH", headers: { "Content-Type": "application/json" }, signal,
      body: JSON.stringify({ draft_revision: revision, disposition, changes }) });
  if (!response.ok) throw new Error(response.status === 409 ? "The draft changed, the finding duplicates another, or its evidence could not be verified. Reload the review." : "Could not update finding.");
}

export async function saveLocal(reviewId: string, revision: number, findingIds: string[], key: string,
  signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/decision`,
    { method: "POST", headers: { "Content-Type": "application/json" }, signal,
      body: JSON.stringify({ action: "save", draft_revision: revision, finding_ids: findingIds, idempotency_key: key }) });
  if (!response.ok) throw new Error(response.status === 409 ? "The draft changed or a decision was already saved. Reload the review." : "Could not save the review. Retry with the same selection.");
}

export async function getPublicationPreview(reviewId: string, revision: number, findingIds: string[],
  previewId: string, signal: AbortSignal): Promise<PublicationPreview> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/publication-preview`, {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ draft_revision: revision, finding_ids: findingIds, preview_id: previewId }),
  });
  if (!response.ok) throw new Error(response.status === 409 ? "The draft or evidence changed. Reload the review." : "Could not prepare a publication preview.");
  const value: unknown = await response.json();
  if (!object(value) || !object(value.payload) || typeof value.payload_sha256 !== "string" || typeof value.confirmation_sha256 !== "string" ||
      typeof value.preview_id !== "string") throw new Error("The server returned an invalid preview.");
  return { payload: value.payload, payload_sha256: value.payload_sha256, confirmation_sha256: value.confirmation_sha256, preview_id: value.preview_id };
}

export async function publishPreview(reviewId: string, revision: number, findingIds: string[],
  preview: PublicationPreview, key: string, signal: AbortSignal): Promise<void> {
  const response = await fetch(`${apiBaseUrl}/api/reviews/${encodeURIComponent(reviewId)}/decision/publish`, {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({
      action: "publish",
      draft_revision: revision,
      finding_ids: findingIds,
      idempotency_key: key,
      preview_id: preview.preview_id,
      confirmation_sha256: preview.confirmation_sha256,
      confirmed: true,
    }),
  });
  if (!response.ok) throw new Error(response.status === 403
    ? "GitHub publication is disabled. The preview was not submitted."
    : response.status === 409
      ? "The preview or snapshot changed. Reload and create a new preview."
      : "Could not queue GitHub publication.");
}

export function subscribeReview(
  id: string,
  handlers: { refresh: () => void; connected: () => void; disconnected: () => void;
    progress?: (eventId: string, type: string) => void; reset?: () => void },
): () => void {
  const source = new EventSource(`${apiBaseUrl}/api/reviews/${encodeURIComponent(id)}/events`);
  source.addEventListener("progress", (event) => {
    if (event instanceof MessageEvent) {
      try {
        const value: unknown = JSON.parse(event.data);
        if (object(value) && typeof value.type === "string" && /^\d+$/.test(event.lastEventId)) {
          handlers.progress?.(event.lastEventId, value.type);
        }
      } catch { /* Invalid stream data still triggers a snapshot refresh. */ }
    }
    handlers.refresh();
  });
  source.addEventListener("reset", () => { handlers.reset?.(); handlers.refresh(); });
  source.onopen = () => { handlers.connected(); handlers.refresh(); };
  source.onerror = handlers.disconnected;
  return () => source.close();
}
