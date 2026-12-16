import { expect, test } from "@playwright/test";

test("a stream reset reloads status and partial coverage", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  let release: () => void = () => {};
  const resume = new Promise<void>((resolve) => { release = resolve; });
  let finished = false;
  const base = { id, pr_url: "https://github.com/a/b/pull/1", status: "queued", draft_revision: 0,
    decision_recorded: false, cancellation_requested: false, deletion_requested: false, error: null,
    coverage: null as object | null, snapshot: {}, findings: [], evidence_ranges: [], files: [], source_limitations: [],
    publication_status: "not_requested", publication_attempts: [] };
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const path = new URL(route.request().url()).pathname, headers = { "access-control-allow-origin": "*" };
    if (path === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (path === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (path.endsWith("/events")) {
      await resume;
      finished = true;
      return route.fulfill({ headers: { ...headers, "content-type": "text/event-stream" }, body: "event: reset\ndata: {}\n\nid: 42\nevent: progress\ndata: {\"type\":\"tool_read_file\"}\n\n" });
    }
    if (path === `/api/reviews/${id}`) return route.fulfill({ json: finished ? { ...base, status: "completed", coverage: { initial_context: { partial: true, skipped_sides: 1 } } } : base, headers });
    throw new Error(`Unexpected fixture request ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Review ID").fill(id);
  await page.getByRole("button", { name: "Load review" }).click();
  await expect(page.getByText("queued", { exact: true })).toBeVisible();
  release();
  await expect(page.getByText("completed", { exact: true })).toBeVisible();
  await expect(page.getByText(/Partial coverage:/)).toBeVisible();
  await expect(page.getByText("Skipped file sides: 1")).toBeVisible();
  await expect(page.getByText("Read source context")).toBeVisible();
});
