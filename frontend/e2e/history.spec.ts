import { expect, test } from "@playwright/test";

test("opens a review from history", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  const pr = "https://github.com/a/b/pull/1";
  const review = { id, pr_url: pr, status: "completed", draft_revision: 0, decision_recorded: true,
    cancellation_requested: false, deletion_requested: false, error: null, coverage: null, snapshot: {},
    findings: [], evidence_ranges: [], files: [], source_limitations: [], publication_status: "not_requested", publication_attempts: [] };
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    const headers = { "access-control-allow-origin": "*" };
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [{ id, pr_url: pr, status: "completed", created_at: "2026-01-01T00:00:00Z" }], next_offset: null }, headers });
    if (path.endsWith("/events")) return route.fulfill({ headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path === `/api/reviews/${id}`) return route.fulfill({ json: review, headers });
    throw new Error(`Unexpected fixture request ${path}`);
  });
  await page.goto("/");
  await page.getByRole("button", { name: pr }).click();
  await expect(page.getByRole("region", { name: "Review status" }).getByText("completed", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Review ID")).toHaveValue(id);
});
