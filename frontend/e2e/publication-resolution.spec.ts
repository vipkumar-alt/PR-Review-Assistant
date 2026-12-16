import { expect, test } from "@playwright/test";

test("an operator explicitly attests to an unknown publication", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  const head = "a".repeat(40), hash = "b".repeat(64);
  const attempt = { id, status: "unknown", payload_sha256: hash, resolution: null as string | null,
    resolution_available: true, github_review_id: null, github_url: null };
  const review = { id, pr_url: "https://github.com/a/b/pull/1", status: "completed", draft_revision: 1,
    decision_recorded: true, error: null, coverage: null, snapshot: { head_sha: head }, findings: [],
    evidence_ranges: [], files: [], source_limitations: [], publication_status: "unknown", publication_attempts: [attempt], cancellation_requested: false, deletion_requested: false };
  let writes = 0;
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, POST, OPTIONS", "access-control-allow-headers": "content-type" };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (path.endsWith("/events")) return route.fulfill({ status: 200, headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path === `/api/reviews/${id}`) return route.fulfill({ json: review, headers });
    if (path === `/api/reviews/${id}/publication-attempts/${id}/resolve` && request.method() === "POST") {
      writes += 1;
      expect(request.postDataJSON()).toEqual({ payload_sha256: hash, head_sha: head, confirmed_verified_not_published: true });
      attempt.status = "failed"; attempt.resolution = "operator_attested_not_published";
      attempt.resolution_available = false; review.publication_status = "failed";
      return route.fulfill({ status: 204, headers });
    }
    throw new Error(`Unexpected request: ${request.method()} ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Review ID").fill(id);
  await page.getByRole("button", { name: "Load review" }).click();
  await expect(page.getByText(/Publication status unknown/)).toBeVisible();
  const resolve = page.getByRole("button", { name: "Record not published" });
  await expect(resolve).toBeDisabled();
  await page.getByRole("checkbox", { name: /I checked GitHub/ }).check();
  await resolve.click();
  await expect(page.getByText(/GitHub did not verify this assertion/)).toBeVisible();
  expect(writes).toBe(1);
});
