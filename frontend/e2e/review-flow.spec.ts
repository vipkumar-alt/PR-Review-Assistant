import { expect, test } from "@playwright/test";

test("reviews, edits, previews and saves a fixture without external writes", async ({ page }) => {
  const id = "72dba114-d8b6-4918-ae7e-c03ccb8b5b31";
  const head = "a".repeat(40);
  const location = { repository_id: 1, revision: head, path: "main.py", side: "RIGHT", start_line: 1, end_line: 1 };
  const finding = { title: "Incorrect result", severity: "high", category: "correctness", explanation: "Returns the wrong value.",
    failure_scenario: "The caller receives the wrong result.", suggested_fix: "Return the expected value.", confidence: "high",
    confidence_rationale: "The source shows the return value.", location, evidence: [{ source: location, content_sha256: "b".repeat(64) }] };
  const snapshot = { id, pr_url: "https://github.com/owner/repo/pull/1", status: "awaiting_approval", draft_revision: 1,
    decision_recorded: false, error: null, coverage: { initial_context: { partial: false }, validation_feedback: { partial: false } },
    snapshot: { repo_identity: "owner/repo", head_sha: head, base_sha: "c".repeat(40), merge_base_sha: "d".repeat(40) },
    publication_status: "not_requested", publication_attempts: [], cancellation_requested: false, deletion_requested: false, files: [], source_limitations: [],
    evidence_ranges: [{ id: "evidence-one", repository_id: "1", revision: head, path: "main.py", start_line: 1, end_line: 1, content_sha256: "b".repeat(64) }],
    findings: [{ stable_id: "one", disposition: "pending", original: finding, current: { ...finding } },
      { stable_id: "two", disposition: "pending", original: { ...finding, title: "Dismissible finding" }, current: { ...finding, title: "Dismissible finding" } }] };
  const requests: { method: string; path: string }[] = [];
  const blockedRequests: string[] = [];
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin === "http://127.0.0.1:4173") return route.continue();
    blockedRequests.push(url.origin);
    return route.abort();
  });
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    requests.push({ method: request.method(), path });
    const headers = { "access-control-allow-origin": "*", "access-control-allow-methods": "GET, POST, PATCH, OPTIONS", "access-control-allow-headers": "content-type" };
    const respond = (json: object, status = 200) => route.fulfill({ status, json, headers });
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (path === "/api/health/ready") return respond({ worker: "available" });
    if (path === "/api/reviews" && request.method() === "GET") return respond({ items: [], next_offset: null });
    if (path === "/api/reviews" && request.method() === "POST") return respond({ review_id: id }, 202);
    if (path.endsWith("/events")) return route.fulfill({ status: 200, headers: { ...headers, "content-type": "text/event-stream" }, body: "event: progress\ndata: {}\n\n" });
    if (path === `/api/reviews/${id}`) return respond(snapshot);
    if (path === `/api/reviews/${id}/evidence/evidence-one`) return respond({ lines: [{ number: 1, text: "return '<script>untrusted</script>'" }] });
    if ((path.endsWith("/findings/one") || path.endsWith("/findings/two")) && request.method() === "PATCH") {
      const data = request.postDataJSON();
      expect(data.draft_revision).toBe(snapshot.draft_revision);
      const target = snapshot.findings[path.endsWith("/two") ? 1 : 0];
      target.disposition = data.disposition;
      if (data.changes.title) target.current.title = data.changes.title;
      if (data.changes.severity) target.current.severity = data.changes.severity;
      snapshot.draft_revision += 1;
      return respond({ draft_revision: snapshot.draft_revision });
    }
    if (path.endsWith("/publication-preview")) {
      return respond({ preview_id: request.postDataJSON().preview_id,
        payload: { event: "COMMENT", commit_id: head, body: "Fixture preview" }, payload_sha256: "f".repeat(64), confirmation_sha256: "e".repeat(64) });
    }
    if (path.endsWith("/decision")) {
      expect(request.postDataJSON().action).toBe("save");
      expect(request.postDataJSON().finding_ids).toEqual(["one"]);
      snapshot.decision_recorded = true;
      snapshot.status = "completed";
      return respond({ decision_id: id }, 202);
    }
    throw new Error(`Unexpected fixture request: ${request.method()} ${path}`);
  });
  await page.goto("/");
  await page.getByLabel("Public GitHub pull request URL").fill(snapshot.pr_url);
  await page.getByRole("button", { name: "Submit review" }).click();
  await expect(page.getByText("Incorrect result").first()).toBeVisible();
  await expect(page.getByText("Review completed within the captured scope.", { exact: false })).toBeVisible();
  await page.getByRole("article").filter({ hasText: "Incorrect result" }).getByRole("button", { name: /View evidence/ }).click();
  await expect(page.getByText("1: return '<script>untrusted</script>'")).toBeVisible();
  await expect(page.locator("pre script")).toHaveCount(0);
  await page.getByRole("article").filter({ hasText: "Dismissible finding" }).getByRole("button", { name: "Dismiss" }).click();
  await expect(page.getByRole("article").filter({ hasText: "Dismissible finding" }).getByText("Dismissed")).toBeVisible();
  await page.getByRole("article").filter({ hasText: "Incorrect result" }).getByRole("button", { name: "Edit", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Corrected finding");
  await page.getByLabel("Severity").selectOption("medium");
  await page.getByRole("button", { name: "Save changes" }).click();
  await expect(page.getByText("Corrected finding").first()).toBeVisible();
  await expect(page.getByText("medium severity")).toBeVisible();
  const originalDraft = page.locator("details").filter({ hasText: "Original AI draft" });
  await expect(originalDraft).toHaveJSProperty("open", false);
  await originalDraft.locator("summary").click();
  await expect(originalDraft.getByText("Incorrect result")).toBeVisible();
  await expect(originalDraft.getByText("high", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Preview GitHub COMMENT payload" }).click();
  await expect(page.getByText(/Fixture preview/)).toBeVisible();
  await page.getByRole("button", { name: "Save local review" }).click();
  await expect(page.getByText("completed", { exact: true })).toBeVisible();
  expect(requests.filter((item) => item.method === "POST").map((item) => item.path)).toEqual([
    "/api/reviews", `/api/reviews/${id}/publication-preview`, `/api/reviews/${id}/decision`,
  ]);
  expect(blockedRequests).toEqual([]);
});
