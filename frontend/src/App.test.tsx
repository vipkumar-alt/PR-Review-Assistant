// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { getHistory, getReview, submitReview, subscribeReview, type ReviewSummary } from "./api/client";

vi.mock("./api/client", () => ({ getReview: vi.fn(), subscribeReview: vi.fn(() => () => {}),
  getWorkerAvailability: vi.fn(async () => "unavailable"),
  REVIEW_HISTORY_PAGE_SIZE: 5,
  getHistory: vi.fn(async () => ({ items: [], next_offset: null })), submitReview: vi.fn() }));
const mockedGetReview = vi.mocked(getReview);
const mockedSubscribe = vi.mocked(subscribeReview);
const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
const base: ReviewSummary = {
  id, status: "awaiting_approval", draft_revision: 1, decision_recorded: false, error: null,
  pr_url: "https://github.com/a/b/pull/1", publication_status: "not_requested", publication_attempts: [],
  cancellation_requested: false, deletion_requested: false,
  findings: [], evidence_ranges: [], files: [], source_limitations: [], snapshot: { head_sha: "abc123" },
  coverage: { initial_context: { partial: false, skipped_sides: 0 },
    validation_feedback: { partial: false, stop_reason: "complete" } },
};

function load(): void {
  fireEvent.change(screen.getByLabelText("Review ID"), { target: { value: id } });
  fireEvent.click(screen.getByRole("button", { name: "Load review" }));
}

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe("review lookup", () => {
  it("shows partial coverage and model limitations", async () => {
    mockedGetReview.mockResolvedValue({ ...base,
      files: [
        { path: "README.md", side: "RIGHT", skip_reason: "unsupported_language", scope_status: "skipped" },
        { path: "<script>.py", side: "RIGHT", skip_reason: null, scope_status: "available" },
        { path: "missing.py", side: "RIGHT", skip_reason: "patch_missing", scope_status: "skipped" },
      ],
      source_limitations: [
        { path: "large.py", side: "RIGHT", status: "oversized", repository_id: "1", revision: "abc", failure_kind: null },
        { path: "rate.py", side: "RIGHT", status: "provider_error", repository_id: "1", revision: "abc", failure_kind: "rate_limited" },
        { path: "link.py", side: "RIGHT", status: "unsafe", repository_id: "1", revision: "abc", failure_kind: null },
      ], coverage: {
      initial_context: { partial: true, skipped_sides: 2 },
      validation_feedback: { partial: true, stop_reason: "provider_error" },
    }});
    render(<App />);
    expect(await screen.findByText("No review worker available")).toBeTruthy();
    load();
    expect(await screen.findByText(/Partial coverage:/)).toBeTruthy();
    expect(screen.getByText("Skipped file sides: 2")).toBeTruthy();
    expect(screen.getByText("The model failed before the review finished.")).toBeTruthy();
    expect(screen.getByText("README.md (new): Unsupported language")).toBeTruthy();
    expect(screen.getByText("<script>.py (new): In review scope")).toBeTruthy();
    expect(screen.getByText("missing.py (new): Patch unavailable")).toBeTruthy();
    expect(document.querySelector("script")).toBeNull();
    expect(screen.getByText("large.py (new): Source exceeds the size limit")).toBeTruthy();
    expect(screen.getByText("rate.py (new): GitHub rate limit reached")).toBeTruthy();
    expect(screen.getByText("link.py (new): Source excluded by safety rules")).toBeTruthy();
    expect(screen.getByText("Supported findings: 0")).toBeTruthy();
  });

  it("shows multi-agent execution status and failures", async () => {
    mockedGetReview.mockResolvedValue({
      ...base,
      coverage: {
        initial_context: { partial: false, skipped_sides: 0 },
        validation_feedback: { partial: true, stop_reason: "complete" },
        multi_agent: {
          orchestrator: { selected: ["general", "security"], reasons: {} },
          agents: [
            { role: "general", status: "completed", duration_ms: 125, findings: 2, error_kind: null },
            { role: "security", status: "failed", duration_ms: 30, findings: 0, error_kind: "timeout" },
          ],
          critic: { status: "completed", findings: 1 },
        },
      },
    });
    render(<App />);
    load();
    expect(await screen.findByText("Agent execution")).toBeTruthy();
    expect(screen.getByText(/general: completed · 125 ms · 2 findings/)).toBeTruthy();
    expect(screen.getByText(/security: failed · 30 ms · 0 findings/)).toBeTruthy();
  });

  it("distinguishes a failed model from a clean result", async () => {
    mockedGetReview.mockResolvedValue({ ...base, status: "failed", draft_revision: 0,
      error: "model_error", coverage: null });
    render(<App />);
    load();
    expect(await screen.findByRole("alert")).toHaveProperty("textContent",
      "The model request failed before a supported finding was available.");
    expect(screen.getByText("Coverage is not available yet.")).toBeTruthy();
    expect(screen.queryByText(/Supported findings:/)).toBeNull();
  });

  it("shows which budget stopped a review", async () => {
    mockedGetReview.mockResolvedValue({ ...base, status: "failed", draft_revision: 0,
      error: "budget_exhausted", error_detail: "tool_calls", coverage: null });
    render(<App />); load();
    expect((await screen.findByRole("alert")).textContent).toContain("GitHub and tool request limit");
  });

  it("shows a sanitized model access failure", async () => {
    mockedGetReview.mockResolvedValue({ ...base, status: "failed", draft_revision: 0,
      error: "model_error", error_detail: "model_unavailable", coverage: null });
    render(<App />); load();
    expect((await screen.findByRole("alert")).textContent).toContain("model is unavailable");
  });

  it("reports lookup and validation errors", async () => {
    mockedGetReview.mockRejectedValue(new Error("Review not found."));
    render(<App />);
    fireEvent.change(screen.getByLabelText("Review ID"), { target: { value: "bad" } });
    fireEvent.click(screen.getByRole("button", { name: "Load review" }));
    expect(screen.getByRole("alert").textContent).toBe("Enter a valid review ID.");
    load();
    expect((await screen.findByRole("alert")).textContent).toBe("Review not found.");
  });

  it("shows loading while the review snapshot is pending", () => {
    mockedGetReview.mockImplementation(() => new Promise(() => {}));
    render(<App />);
    load();
    expect(screen.getByText("Loading review…")).toBeTruthy();
  });

  it("refreshes the snapshot after stream events and reports reconnection", async () => {
    mockedGetReview.mockResolvedValueOnce(base).mockResolvedValue({ ...base, status: "completed" });
    render(<App />);
    load();
    expect(await screen.findByText("awaiting approval")).toBeTruthy();
    const handlers = mockedSubscribe.mock.calls[0][1];
    act(() => { handlers.progress?.("1", "snapshot_captured"); handlers.progress?.("1", "snapshot_captured"); });
    expect(screen.getAllByText("Pull request snapshot captured")).toHaveLength(1);
    act(() => handlers.reset?.());
    expect(screen.queryByText("Pull request snapshot captured")).toBeNull();
    act(() => handlers.disconnected());
    expect(screen.getByText(/reconnecting/)).toBeTruthy();
    act(() => { handlers.connected(); handlers.refresh(); });
    expect(await screen.findByText("completed")).toBeTruthy();
    await waitFor(() => expect(mockedGetReview).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Live updates connected")).toBeTruthy();
  });

  it("submits a pull request and opens its review", async () => {
    vi.mocked(submitReview).mockResolvedValue(id);
    mockedGetReview.mockResolvedValue(base);
    render(<App />);
    fireEvent.change(screen.getByLabelText("Public GitHub pull request URL"), {
      target: { value: "https://github.com/a/b/pull/1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Submit review" }));
    expect(await screen.findByText("awaiting approval")).toBeTruthy();
    expect(vi.mocked(submitReview)).toHaveBeenCalledTimes(1);
    expect((screen.getByLabelText("Review ID") as HTMLInputElement).value).toBe(id);
  });

  it("opens a history entry", async () => {
    vi.mocked(getHistory).mockResolvedValue({ items: [{ id, pr_url: "https://github.com/a/b/pull/1",
      status: "queued", created_at: "2026-01-01T00:00:00Z" }], next_offset: null });
    mockedGetReview.mockResolvedValue(base);
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "https://github.com/a/b/pull/1" }));
    expect(await screen.findByText("awaiting approval")).toBeTruthy();
  });

  it("shows five review records per page and navigates between pages", async () => {
    const firstPage = Array.from({ length: 5 }, (_, index) => ({
      id: `${index}-${id}`,
      pr_url: `https://github.com/a/b/pull/${index + 1}`,
      status: "queued",
      created_at: "2026-01-01T00:00:00Z",
    }));
    const getHistoryMock = vi.mocked(getHistory);
    getHistoryMock.mockResolvedValueOnce({ items: firstPage, next_offset: 5 })
      .mockResolvedValueOnce({ items: [firstPage[0]], next_offset: null })
      .mockResolvedValueOnce({ items: firstPage, next_offset: 5 });
    render(<App />);

    expect(await screen.findAllByRole("button", { name: /^https:\/\/github\.com\/a\/b\/pull\// })).toHaveLength(5);
    expect(screen.getByText("Showing 5 reviews on this page · Page 1")).toBeTruthy();
    expect(getHistoryMock).toHaveBeenCalledWith(0, expect.any(AbortSignal));

    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(await screen.findByText("Showing 1 review on this page · Page 2")).toBeTruthy();
    expect(getHistoryMock).toHaveBeenNthCalledWith(2, 5, expect.any(AbortSignal));

    fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
    expect(await screen.findByText("Showing 5 reviews on this page · Page 1")).toBeTruthy();
    expect(getHistoryMock).toHaveBeenNthCalledWith(3, 0, expect.any(AbortSignal));
  });
});
