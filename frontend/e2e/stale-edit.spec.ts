import { expect, test } from "@playwright/test";

test("a conflicting edit remains visible without replacing the saved draft", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31", revision = "a".repeat(40);
  const location = { repository_id: 1, revision, path: "main.py", side: "RIGHT", start_line: 1, end_line: 1 };
  const finding = { title: "Original finding", severity: "high", category: "correctness", explanation: "Details",
    failure_scenario: "Failure", suggested_fix: "Fix", confidence: "high", confidence_rationale: "Source",
    location, evidence: [{ source: location, content_sha256: "b".repeat(64) }] };
  const review = { id, pr_url: "https://github.com/a/b/pull/1", status: "awaiting_approval", draft_revision: 1,
    decision_recorded: false, cancellation_requested: false, deletion_requested: false, error: null, coverage: null,
    snapshot: {}, findings: [{ stable_id: "one", disposition: "pending", original: finding, current: finding }],
    evidence_ranges: [], files: [], source_limitations: [], publication_status: "not_requested", publication_attempts: [] };
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, PATCH, OPTIONS", "access-control-allow-headers": "content-type" };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (path.endsWith("/events")) return route.fulfill({ headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path.endsWith("/findings/one") && request.method() === "PATCH") return route.fulfill({ status: 409, json: { detail: "stale" }, headers });
    if (path === `/api/reviews/${id}`) return route.fulfill({ json: review, headers });
    throw new Error(`Unexpected fixture request ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Review ID").fill(id);
  await page.getByRole("button", { name: "Load review" }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Unsaved change");
  await page.getByRole("button", { name: "Save changes" }).click();
  await expect(page.getByRole("alert")).toContainText("The draft changed");
  await expect(page.getByText("Original finding").first()).toBeVisible();
});
