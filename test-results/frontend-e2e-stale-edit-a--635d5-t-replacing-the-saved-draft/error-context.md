# Test info

- Name: a conflicting edit remains visible without replacing the saved draft
- Location: /Users/vipkumar/Downloads/pr-review-assistant/frontend/e2e/stale-edit.spec.ts:3:1

# Error details

```
Error: page.goto: Protocol error (Page.navigate): Cannot navigate to invalid URL
Call log:
  - navigating to "/", waiting until "load"

    at /Users/vipkumar/Downloads/pr-review-assistant/frontend/e2e/stale-edit.spec.ts:24:14
```

# Test source

```ts
   1 | import { expect, test } from "@playwright/test";
   2 |
   3 | test("a conflicting edit remains visible without replacing the saved draft", async ({ page }) => {
   4 |   const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31", revision = "a".repeat(40);
   5 |   const location = { repository_id: 1, revision, path: "main.py", side: "RIGHT", start_line: 1, end_line: 1 };
   6 |   const finding = { title: "Original finding", severity: "high", category: "correctness", explanation: "Details",
   7 |     failure_scenario: "Failure", suggested_fix: "Fix", confidence: "high", confidence_rationale: "Source",
   8 |     location, evidence: [{ source: location, content_sha256: "b".repeat(64) }] };
   9 |   const review = { id, pr_url: "https://github.com/a/b/pull/1", status: "awaiting_approval", draft_revision: 1,
  10 |     decision_recorded: false, cancellation_requested: false, deletion_requested: false, error: null, coverage: null,
  11 |     snapshot: {}, findings: [{ stable_id: "one", disposition: "pending", original: finding, current: finding }],
  12 |     evidence_ranges: [], files: [], source_limitations: [], publication_status: "not_requested", publication_attempts: [] };
  13 |   await page.route("http://127.0.0.1:8000/**", async (route) => {
  14 |     const request = route.request(), path = new URL(request.url()).pathname;
  15 |     const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, PATCH, OPTIONS", "access-control-allow-headers": "content-type" };
  16 |     if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
  17 |     if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
  18 |     if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
  19 |     if (path.endsWith("/events")) return route.fulfill({ headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
  20 |     if (path.endsWith("/findings/one") && request.method() === "PATCH") return route.fulfill({ status: 409, json: { detail: "stale" }, headers });
  21 |     if (path === `/api/reviews/${id}`) return route.fulfill({ json: review, headers });
  22 |     throw new Error(`Unexpected fixture request ${path}`);
  23 |   });
> 24 |   await page.goto("/");
     |              ^ Error: page.goto: Protocol error (Page.navigate): Cannot navigate to invalid URL
  25 |   await page.getByLabel("Review ID").fill(id);
  26 |   await page.getByRole("button", { name: "Load review" }).click();
  27 |   await page.getByRole("button", { name: "Edit", exact: true }).click();
  28 |   await page.getByLabel("Title", { exact: true }).fill("Unsaved change");
  29 |   await page.getByRole("button", { name: "Save edit" }).click();
  30 |   await expect(page.getByRole("alert")).toContainText("The draft changed");
  31 |   await expect(page.getByText("Original finding").first()).toBeVisible();
  32 | });
  33 |
```