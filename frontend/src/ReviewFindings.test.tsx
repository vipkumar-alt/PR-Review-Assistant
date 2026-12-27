// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ReviewFindings } from "./ReviewFindings";
import { getEvidence, getPublicationPreview, publishPreview, saveLocal, updateFinding, type ReviewSummary } from "./api/client";

vi.mock("./api/client", () => ({
  getEvidence: vi.fn(),
  getPublicationPreview: vi.fn(),
  publishPreview: vi.fn(),
  saveLocal: vi.fn(),
  updateFinding: vi.fn(),
}));
const location = { repository_id: 1, revision: "a".repeat(40), path: "a.py", side: "RIGHT", start_line: 1, end_line: 1 };
const content = { title: "Bug", severity: "high" as const, category: "correctness", explanation: "Details",
  failure_scenario: "Failure", suggested_fix: "Fix", confidence: "medium", confidence_rationale: "Source",
  location, evidence: [{ source: location, content_sha256: "b".repeat(64) }] };
const review: ReviewSummary = { id: "review", status: "awaiting_approval", draft_revision: 1,
  pr_url: "https://github.com/a/b/pull/1", publication_status: "not_requested", publication_attempts: [],
  cancellation_requested: false, deletion_requested: false,
  decision_recorded: false, error: null, coverage: null, files: [], source_limitations: [],
  snapshot: { head_sha: "a".repeat(40), base_sha: "c".repeat(40), merge_base_sha: "d".repeat(40), repo_identity: "a/b" },
  findings: [{ stable_id: "one", disposition: "accepted", original: content, current: content }],
  evidence_ranges: [{ id: "ev", repository_id: "1", revision: location.revision, path: location.path,
    start_line: 1, end_line: 1, content_sha256: "b".repeat(64) }] };

afterEach(() => { cleanup(); vi.resetAllMocks(); });

it("renders escaped evidence, edits all supported fields, and keeps the original draft", async () => {
  vi.mocked(getEvidence).mockResolvedValue([{ number: 1, text: "<script>alert(1)</script>" }]);
  vi.mocked(updateFinding).mockResolvedValue();
  vi.mocked(saveLocal).mockResolvedValue();
  const refresh = vi.fn();
  render(<ReviewFindings review={review} refresh={refresh} />);
  expect(screen.queryByText("Original AI draft")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /View evidence/ }));
  expect(await screen.findByText(/<script>alert/)).toBeTruthy();
  expect(document.querySelector("script")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Revised" } });
  fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "low" } });
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Bug");
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Revised" } });
  fireEvent.change(screen.getByLabelText("Explanation"), { target: { value: "Revised details" } });
  fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "low" } });
  fireEvent.change(screen.getByLabelText("Failure scenario"), { target: { value: "Revised failure" } });
  fireEvent.change(screen.getByLabelText("Suggested fix"), { target: { value: "Revised fix" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateFinding).toHaveBeenCalledOnce());
  expect(vi.mocked(updateFinding).mock.calls[0][3]).toBe("edited");
  expect(vi.mocked(updateFinding).mock.calls[0][4]).toEqual({
    title: "Revised",
    explanation: "Revised details",
    severity: "low",
    failure_scenario: "Revised failure",
    suggested_fix: "Revised fix",
  });
  expect(review.findings[0].original).toEqual(content);
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(screen.getByText(/Draft revision 1/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Save local review" }));
  await waitFor(() => expect(saveLocal).toHaveBeenCalledOnce());
  expect(vi.mocked(saveLocal).mock.calls[0][2]).toEqual(["one"]);
  expect(await screen.findByText("Decision saved")).toBeTruthy();
});

it("rejects blank edit fields before sending an update", async () => {
  render(<ReviewFindings review={review} refresh={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "   " } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Complete all required fields");
  expect(updateFinding).not.toHaveBeenCalled();
});

it("keeps the original AI draft collapsed and available after an edit", () => {
  const edited = {
    ...content,
    title: "Revised",
    explanation: "Revised details",
    severity: "low" as const,
    failure_scenario: "Revised failure",
    suggested_fix: "Revised fix",
  };
  const editedReview = {
    ...review,
    draft_revision: 2,
    findings: [{ ...review.findings[0], disposition: "edited" as const, current: edited }],
  };
  const { rerender } = render(<ReviewFindings review={review} refresh={() => {}} />);
  expect(screen.queryByText("Original AI draft")).toBeNull();

  rerender(<ReviewFindings review={editedReview} refresh={() => {}} />);
  const summary = screen.getByText("Original AI draft");
  const details = summary.closest("details");
  expect(details?.open).toBe(false);
  fireEvent.click(summary);
  expect(screen.getByText("Bug")).toBeTruthy();
  expect(screen.getByText("Details")).toBeTruthy();
  expect(screen.getByText("high", { selector: "dd" })).toBeTruthy();
  expect(screen.getByText("Failure")).toBeTruthy();
  expect(screen.getByText("Fix")).toBeTruthy();
});

it("accepts a finding without publishing and exposes its accepted status", async () => {
  vi.mocked(updateFinding).mockResolvedValue();
  const refresh = vi.fn();
  const pending = {
    ...review,
    findings: [{ ...review.findings[0], disposition: "pending" as const }],
  };
  const { rerender } = render(<ReviewFindings review={pending} refresh={refresh} />);
  expect(screen.getByText("Pending")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Accept" }));
  await waitFor(() => expect(updateFinding).toHaveBeenCalledOnce());
  expect(vi.mocked(updateFinding).mock.calls[0][3]).toBe("accepted");
  expect(refresh).toHaveBeenCalledOnce();
  expect(publishPreview).not.toHaveBeenCalled();

  rerender(<ReviewFindings review={{
    ...pending,
    draft_revision: 2,
    findings: [{ ...pending.findings[0], disposition: "accepted" }],
  }} refresh={refresh} />);
  expect(screen.getByText("Accepted")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Preview GitHub COMMENT payload" }) as HTMLButtonElement).disabled).toBe(false);
});

it("dismisses a finding and excludes it from the review preview", async () => {
  vi.mocked(updateFinding).mockResolvedValue();
  const refresh = vi.fn();
  const pending = {
    ...review,
    findings: [{ ...review.findings[0], disposition: "pending" as const }],
  };
  const { rerender } = render(<ReviewFindings review={pending} refresh={refresh} />);
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  await waitFor(() => expect(updateFinding).toHaveBeenCalledOnce());
  expect(vi.mocked(updateFinding).mock.calls[0][3]).toBe("dismissed");
  expect(publishPreview).not.toHaveBeenCalled();

  rerender(<ReviewFindings review={{
    ...pending,
    draft_revision: 2,
    findings: [{ ...pending.findings[0], disposition: "dismissed" }],
  }} refresh={refresh} />);
  expect(screen.getByText("Dismissed")).toBeTruthy();
  expect(screen.getByText("No findings selected.")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Preview GitHub COMMENT payload" }) as HTMLButtonElement).disabled).toBe(true);
});

it("sends only accepted or edited findings into the publication preview", async () => {
  vi.mocked(getPublicationPreview).mockResolvedValue({
    preview_id: "preview",
    payload_sha256: "digest",
    confirmation_sha256: "confirmation",
    payload: { event: "COMMENT", commit_id: "abc", body: "Review text", comments: [] },
  });
  const dismissed = { ...review.findings[0], stable_id: "two", disposition: "dismissed" as const };
  render(<ReviewFindings review={{ ...review, findings: [review.findings[0], dismissed] }} refresh={() => {}} />);

  fireEvent.click(screen.getByRole("button", { name: "Preview GitHub COMMENT payload" }));
  await waitFor(() => expect(getPublicationPreview).toHaveBeenCalledOnce());
  expect(vi.mocked(getPublicationPreview).mock.calls[0][2]).toEqual(["one"]);
  expect(publishPreview).not.toHaveBeenCalled();
});

it("displays stale-edit conflicts and disables controls after a decision", async () => {
  vi.mocked(updateFinding).mockRejectedValue(new Error("The draft changed. Reload it before editing."));
  const { rerender } = render(<ReviewFindings review={review} refresh={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  expect((await screen.findByRole("alert")).textContent).toContain("draft changed");
  rerender(<ReviewFindings review={{ ...review, decision_recorded: true }} refresh={() => {}} />);
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
  expect(screen.getByText("Decision saved; waiting for the worker to finish.")).toBeTruthy();
});

it("keeps a stale draft readable without editing controls", () => {
  render(<ReviewFindings review={{ ...review, status: "stale" }} refresh={() => {}} />);
  expect(screen.getByText("Bug")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Save local review" })).toBeNull();
});

it("offers a local save when there are no findings", () => {
  render(<ReviewFindings review={{ ...review, findings: [] }} refresh={() => {}} />);
  expect(screen.getByText("No supported findings in this draft.")).toBeTruthy();
  expect(screen.getByText("No findings selected.")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Save local review" })).toBeTruthy();
});

it("makes missing evidence explicit", () => {
  render(<ReviewFindings review={{ ...review, evidence_ranges: [] }} refresh={() => {}} />);
  expect(screen.getByText(/Evidence unavailable: a.py/)).toBeTruthy();
});

it("previews and explicitly confirms the generated COMMENT payload", async () => {
  vi.mocked(getPublicationPreview).mockResolvedValue({ preview_id: "preview", payload_sha256: "digest", confirmation_sha256: "confirmation",
    payload: { event: "COMMENT", commit_id: "abc", body: "Review text", comments: [] } });
  vi.mocked(publishPreview).mockResolvedValue();
  render(<ReviewFindings review={review} refresh={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Preview GitHub COMMENT payload" }));
  expect(await screen.findByText(/Payload SHA-256: digest/)).toBeTruthy();
  expect(screen.getByText(/"event": "COMMENT"/)).toBeTruthy();
  expect(screen.getByText(/Publication is disabled unless ENABLE_GITHUB_PUBLISH=true/)).toBeTruthy();
  const publishButton = screen.getByRole("button", { name: "Publish approved findings" }) as HTMLButtonElement;
  expect(publishButton.disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox", { name: /I confirm this exact COMMENT preview/ }));
  expect(publishButton.disabled).toBe(false);
  fireEvent.click(publishButton);
  await waitFor(() => expect(publishPreview).toHaveBeenCalledOnce());
});

it("offers per-finding publication only after acceptance", async () => {
  vi.mocked(getPublicationPreview).mockResolvedValue({
    preview_id: "finding-preview",
    payload_sha256: "finding-digest",
    confirmation_sha256: "finding-confirmation",
    payload: { event: "COMMENT", commit_id: "a".repeat(40), body: "One finding", comments: [] },
  });
  vi.mocked(publishPreview).mockResolvedValue();
  const pending = {
    ...review,
    findings: [{ ...review.findings[0], disposition: "pending" as const }],
  };
  const { rerender } = render(<ReviewFindings review={pending} refresh={() => {}} />);
  expect(screen.queryByRole("button", { name: "Publish this finding as a GitHub comment" })).toBeNull();

  rerender(<ReviewFindings review={review} refresh={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Publish this finding as a GitHub comment" }));
  expect(await screen.findByText(/Exact payload SHA-256: finding-digest/)).toBeTruthy();
  const confirmPublish = screen.getByRole("button", { name: "Confirm and publish this finding" }) as HTMLButtonElement;
  expect(confirmPublish.disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox", { name: /I confirm this exact COMMENT preview/ }));
  expect(confirmPublish.disabled).toBe(false);
  fireEvent.click(confirmPublish);
  await waitFor(() => expect(publishPreview).toHaveBeenCalledOnce());
  expect(vi.mocked(publishPreview).mock.calls[0][2]).toEqual(["one"]);
});

it("replaces the per-finding publish button with live publication status", () => {
  const failedReview = {
    ...review,
    publication_attempts: [{
      id: "attempt",
      status: "failed",
      payload_sha256: "d".repeat(64),
      resolution: null,
      resolution_available: false,
      github_review_id: null,
      github_url: null,
      error: "github_rejected_permission",
      finding_ids: ["one"],
    }],
  };
  render(<ReviewFindings review={failedReview} refresh={() => {}} />);
  expect(screen.getByText("Publication failed")).toBeTruthy();
  expect(screen.getByText(/GitHub denied the review/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry publication" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Publish this finding as a GitHub comment" })).toBeNull();

  const publishedReview = {
    ...failedReview,
    publication_attempts: [{
      ...failedReview.publication_attempts[0],
      status: "published",
      github_review_id: "123",
      github_url: "https://github.com/a/b/pull/1#pullrequestreview-123",
    }],
  };
  render(<ReviewFindings review={publishedReview} refresh={() => {}} />);
  expect(screen.getAllByText("Published to GitHub").length).toBeGreaterThan(0);
});
