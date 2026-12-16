// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PublicationStatus } from "./PublicationStatus";
import { resolvePublication, type ReviewSummary } from "./api/client";

vi.mock("./api/client", () => ({ resolvePublication: vi.fn() }));
const attempt = { id: "attempt", status: "unknown", payload_sha256: "b".repeat(64), resolution: null,
  resolution_available: true, github_review_id: null, github_url: null };
const review: ReviewSummary = { id: "review", pr_url: "https://github.com/a/b/pull/1", status: "completed",
  publication_status: "unknown", publication_attempts: [attempt], draft_revision: 1, decision_recorded: true,
  error: null, coverage: null, snapshot: { head_sha: "a".repeat(40) }, findings: [], evidence_ranges: [],
  files: [], source_limitations: [], cancellation_requested: false, deletion_requested: false };
afterEach(() => { cleanup(); vi.resetAllMocks(); });

it("requires a deliberate attestation and records the pinned attempt", async () => {
  vi.mocked(resolvePublication).mockResolvedValue();
  const refresh = vi.fn();
  render(<PublicationStatus review={review} refresh={refresh} />);
  expect(screen.getByText(/Publication status unknown/)).toBeTruthy();
  const button = screen.getByRole("button", { name: "Record not published" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(button);
  await waitFor(() => expect(resolvePublication).toHaveBeenCalledOnce());
  expect(vi.mocked(resolvePublication).mock.calls[0].slice(0, 3)).toEqual(["review", attempt, "a".repeat(40)]);
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
});

it("prevents resolution while reconciliation is pending and identifies operator assertions", () => {
  const { rerender } = render(<PublicationStatus review={{ ...review, publication_attempts: [{ ...attempt, resolution_available: false }] }} refresh={() => {}} />);
  expect(screen.queryByRole("button", { name: "Record not published" })).toBeNull();
  expect(screen.getByText(/Resolution is unavailable/)).toBeTruthy();
  rerender(<PublicationStatus review={{ ...review, publication_status: "failed", publication_attempts: [{ ...attempt, status: "failed", resolution: "operator_attested_not_published" }] }} refresh={() => {}} />);
  expect(screen.getByText(/GitHub did not verify this assertion/)).toBeTruthy();
});

it("shows conflicts without claiming resolution", async () => {
  vi.mocked(resolvePublication).mockRejectedValue(new Error("The publication state changed. Reload the review."));
  render(<PublicationStatus review={review} refresh={() => {}} />);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Record not published" }));
  expect((await screen.findByRole("alert")).textContent).toContain("state changed");
  expect(screen.getByText(/Publication status unknown/)).toBeTruthy();
});

it("links a verified published review and rejects an external review URL", () => {
  const published = { ...attempt, status: "published", github_review_id: "12",
    github_url: "https://github.com/a/b/pull/1#pullrequestreview-12" };
  const { rerender } = render(<PublicationStatus review={{ ...review, publication_status: "published", publication_attempts: [published] }} refresh={() => {}} />);
  expect(screen.getByRole("link", { name: "View published review on GitHub" }).getAttribute("href")).toBe(published.github_url);
  rerender(<PublicationStatus review={{ ...review, publication_status: "published", publication_attempts: [{ ...published, github_url: "https://evil.example/a/b/pull/1#pullrequestreview-12" }] }} refresh={() => {}} />);
  expect(screen.queryByRole("link", { name: "View published review on GitHub" })).toBeNull();
});
