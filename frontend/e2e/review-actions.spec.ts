import { expect, test } from "@playwright/test";

test("cancel and explicitly delete a local review", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  const review = { id, pr_url: "https://github.com/a/b/pull/1", status: "running", draft_revision: 0,
    decision_recorded: false, cancellation_requested: false, deletion_requested: false, error: null,
    coverage: null, snapshot: {}, findings: [], evidence_ranges: [], files: [], source_limitations: [],
    publication_status: "not_requested", publication_attempts: [] };
  const actions: string[] = [];
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, POST, DELETE, OPTIONS", "access-control-allow-headers": "content-type" };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (path.endsWith("/events")) return route.fulfill({ status: 200, headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path === `/api/reviews/${id}/cancel` && request.method() === "POST") {
      actions.push("cancel"); review.status = "cancelled"; review.cancellation_requested = true;
      return route.fulfill({ status: 202, json: { status: "accepted" }, headers });
    }
    if (path === `/api/reviews/${id}` && request.method() === "DELETE") {
      actions.push("delete"); return route.fulfill({ status: 204, headers });
    }
    if (path === `/api/reviews/${id}` && request.method() === "GET") return route.fulfill({ json: review, headers });
    throw new Error(`Unexpected request: ${request.method()} ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Review ID").fill(id);
  await page.getByRole("button", { name: "Load review" }).click();
  await page.getByRole("button", { name: "Cancel review" }).click();
  await expect(page.getByText("cancelled", { exact: true })).toBeVisible();
  const deletion = page.getByRole("button", { name: "Delete local review" });
  await expect(deletion).toBeDisabled();
  await page.getByRole("checkbox", { name: /Delete this local review/ }).check();
  await deletion.click();
  await expect(page.getByRole("region", { name: "Review status" })).toHaveCount(0);
  expect(actions).toEqual(["cancel", "delete"]);
});

test("retry a failed review opens a fresh queued review", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31", nextId = "82dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  const review = { id, pr_url: "https://github.com/a/b/pull/1", status: "failed", draft_revision: 0,
    decision_recorded: false, cancellation_requested: false, deletion_requested: false, error: "model_error",
    coverage: null, snapshot: {}, findings: [], evidence_ranges: [], files: [], source_limitations: [],
    publication_status: "not_requested", publication_attempts: [] };
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, POST, OPTIONS", "access-control-allow-headers": "content-type" };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (path.endsWith("/events")) return route.fulfill({ status: 200, headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path === `/api/reviews/${id}/retry` && request.method() === "POST") {
      expect(request.postDataJSON().idempotency_key).toBeTruthy();
      return route.fulfill({ status: 202, json: { review_id: nextId }, headers });
    }
    if (path === `/api/reviews/${id}`) return route.fulfill({ json: review, headers });
    if (path === `/api/reviews/${nextId}`) return route.fulfill({ json: { ...review, id: nextId, status: "queued", error: null }, headers });
    throw new Error(`Unexpected request: ${request.method()} ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Review ID").fill(id);
  await page.getByRole("button", { name: "Load review" }).click();
  await page.getByRole("button", { name: "Retry as new review" }).click();
  await expect(page.getByText("queued", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Review ID")).toHaveValue(nextId);
});
