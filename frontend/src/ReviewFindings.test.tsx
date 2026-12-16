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
const content = { title: "Bug", severity: "high", category: "correctness", explanation: "Details",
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

it("renders escaped evidence, editing controls and the exact local preview", async () => {
  vi.mocked(getEvidence).mockResolvedValue([{ number: 1, text: "<script>alert(1)</script>" }]);
  vi.mocked(updateFinding).mockResolvedValue();
  vi.mocked(saveLocal).mockResolvedValue();
  const refresh = vi.fn();
  render(<ReviewFindings review={review} refresh={refresh} />);
  fireEvent.click(screen.getByRole("button", { name: /View evidence/ }));
  expect(await screen.findByText(/<script>alert/)).toBeTruthy();
  expect(document.querySelector("script")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Revised" } });
  fireEvent.click(screen.getByRole("button", { name: "Save edit" }));
  await waitFor(() => expect(updateFinding).toHaveBeenCalledOnce());
  expect(vi.mocked(updateFinding).mock.calls[0][3]).toBe("edited");
  expect(screen.getByText(/Draft revision 1/)).toBeTruthy();
  expect(screen.getByText(/Evidence: repository/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Save local review" }));
  await waitFor(() => expect(saveLocal).toHaveBeenCalledOnce());
  expect(vi.mocked(saveLocal).mock.calls[0][2]).toEqual(["one"]);
  expect(await screen.findByText("Decision saved")).toBeTruthy();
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
