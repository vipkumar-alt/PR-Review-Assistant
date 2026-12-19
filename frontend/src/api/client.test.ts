// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { getHistory, subscribeReview } from "./client";

afterEach(() => vi.unstubAllGlobals());

it("requests ten reviews for each history page", async () => {
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ items: [], next_offset: null }),
  });
  vi.stubGlobal("fetch", fetchMock);
  const signal = new AbortController().signal;

  await getHistory(10, signal);

  expect(fetchMock).toHaveBeenCalledWith(
    expect.stringContaining("/api/reviews?limit=10&offset=10"),
    { signal },
  );
});

it("refreshes on progress, retention reset and reconnect, then closes the stream", () => {
  class FakeSource extends EventTarget {
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;
    close = vi.fn();
  }
  const source = new FakeSource();
  const create = vi.fn((url: string) => { expect(url).toContain("/api/reviews/review-id/events"); return source; });
  vi.stubGlobal("EventSource", create);
  const handlers = { refresh: vi.fn(), connected: vi.fn(), disconnected: vi.fn(), progress: vi.fn(), reset: vi.fn() };
  const close = subscribeReview("review-id", handlers);
  source.onopen?.();
  source.dispatchEvent(new Event("progress"));
  source.dispatchEvent(new MessageEvent("progress", { data: JSON.stringify({ type: "scope_selected" }), lastEventId: "12" }));
  source.dispatchEvent(new Event("reset"));
  source.onerror?.();
  source.onopen?.();
  expect(handlers.refresh).toHaveBeenCalledTimes(5);
  expect(handlers.progress).toHaveBeenCalledWith("12", "scope_selected");
  expect(handlers.reset).toHaveBeenCalledOnce();
  expect(handlers.connected).toHaveBeenCalledTimes(2);
  expect(handlers.disconnected).toHaveBeenCalledOnce();
  expect(create.mock.calls[0][0]).toContain("/api/reviews/review-id/events");
  close();
  expect(source.close).toHaveBeenCalledOnce();
});
