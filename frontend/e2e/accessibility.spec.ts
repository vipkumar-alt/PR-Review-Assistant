import { expect, test } from "@playwright/test";

test("keyboard access and a failed lookup remain usable", async ({ page }) => {
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const url = new URL(route.request().url());
    const headers = { "access-control-allow-origin": "*" };
    if (url.pathname === "/api/health/ready") return route.fulfill({ json: { worker: "available" }, headers });
    if (url.pathname === "/api/reviews") return route.fulfill({ json: { items: [], next_offset: null }, headers });
    if (url.pathname.endsWith("/events")) return route.fulfill({ status: 503, headers });
    return route.fulfill({ status: 404, json: { detail: "not found" }, headers });
  });
  await page.goto("/");
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("Public GitHub pull request URL")).toBeFocused();
  await page.getByLabel("Review ID").focus();
  await page.keyboard.type("72dba114-d8b6-4918-ae7e-c03ccb8b5b31");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Load review" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("alert")).toHaveText("Review not found.");
  await expect(page.getByLabel("Review ID")).toBeEditable();
});
