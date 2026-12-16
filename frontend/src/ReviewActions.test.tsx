// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ReviewActions } from "./ReviewActions";
import { cancelReview, deleteReview, retryReview, type ReviewSummary } from "./api/client";

vi.mock("./api/client", () => ({ cancelReview: vi.fn(), deleteReview: vi.fn(), retryReview: vi.fn() }));
const review: ReviewSummary = { id: "one", pr_url: "https://github.com/a/b/pull/1", status: "running",
  publication_status: "not_requested", publication_attempts: [], draft_revision: 0, decision_recorded: false,
  error: null, coverage: null, snapshot: {}, findings: [], evidence_ranges: [], files: [], source_limitations: [],
  cancellation_requested: false, deletion_requested: false };
afterEach(() => { cleanup(); vi.resetAllMocks(); });

it("requests cancellation and refreshes status", async () => {
  vi.mocked(cancelReview).mockResolvedValue();
  const refresh = vi.fn();
  render(<ReviewActions review={review} refresh={refresh} deleted={() => {}} retried={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Cancel review" }));
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(cancelReview).toHaveBeenCalledOnce();
  expect(screen.queryByRole("button", { name: "Delete local review" })).toBeNull();
});

it("requires explicit local deletion confirmation and reports conflicts", async () => {
  vi.mocked(deleteReview).mockRejectedValue(new Error("The review is active or publication is unresolved."));
  const deleted = vi.fn();
  render(<ReviewActions review={{ ...review, status: "completed" }} refresh={() => {}} deleted={deleted} retried={() => {}} />);
  expect((screen.getByRole("button", { name: "Delete local review" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Delete local review" }));
  expect((await screen.findByRole("alert")).textContent).toContain("publication is unresolved");
  expect(deleted).not.toHaveBeenCalled();
});

it("does not offer deletion for unknown publication", () => {
  render(<ReviewActions review={{ ...review, status: "cancelled", publication_status: "unknown" }} refresh={() => {}} deleted={() => {}} retried={() => {}} />);
  expect(screen.queryByRole("button", { name: "Delete local review" })).toBeNull();
  expect(screen.getByText(/unavailable while publication is unresolved/)).toBeTruthy();
});

it("retries a failed review with the same key after an uncertain error", async () => {
  vi.mocked(retryReview).mockRejectedValueOnce(new Error("Check history")).mockResolvedValueOnce("new-id");
  const retried = vi.fn();
  render(<ReviewActions review={{ ...review, status: "failed" }} refresh={() => {}} deleted={() => {}} retried={retried} />);
  fireEvent.click(screen.getByRole("button", { name: "Retry as new review" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Check history");
  fireEvent.click(screen.getByRole("button", { name: "Retry as new review" }));
  await waitFor(() => expect(retried).toHaveBeenCalledWith("new-id"));
  expect(vi.mocked(retryReview).mock.calls[0][1]).toBe(vi.mocked(retryReview).mock.calls[1][1]);
});
