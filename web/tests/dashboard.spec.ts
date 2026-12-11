import { expect, test } from "@playwright/test";
import type { Locator, Page, Route } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";

async function capture(page: Page, name: string, region?: Locator) {
  const directory = process.env.RELIANT_CAPTURE_DIR;
  if (!directory) return;
  await mkdir(directory, { recursive: true });
  const options = { path: join(directory, `${name}.jpg`), quality: 88 };
  if (region) await region.screenshot(options);
  else await page.screenshot({ ...options, fullPage: true });
}

async function fillCase(page: Page, order: string, message: string) {
  await page.getByRole("button", { name: "New case" }).click();
  const dialog = page.getByRole("dialog", { name: "Submit a case" });
  await dialog.getByLabel("Customer reference").fill("customer-101");
  await dialog.getByLabel("Order reference").fill(order);
  await dialog.getByLabel("Customer message").fill(message);
  return dialog;
}

test("operator can submit, review both refund outcomes, and inspect the real trace and metrics", async ({ page }) => {
  const dashboardErrors: Error[] = [];
  page.on("pageerror", (error) => dashboardErrors.push(error));
  await page.goto("/");
  await page.getByLabel("Operator token").fill("incorrect-token");
  await page.getByRole("button", { name: "Open dashboard" }).click();
  await expect(page.getByRole("alert")).toContainText("valid operator bearer token");
  await page.getByLabel("Operator token").fill("reliant-local-demo");
  await page.getByRole("button", { name: "Open dashboard" }).click();

  const queue = page.getByRole("region", { name: "Case queue" });
  const detail = page.getByRole("region", { name: "Case detail" });
  const trace = page.getByRole("region", { name: "Execution trace" });
  const metrics = page.getByRole("region", { name: "Workflow metrics" });
  const ledger = detail.getByRole("region", { name: "Refund ledger" });
  await expect(metrics.locator(".metric-card").filter({ hasText: "Total cases" })).toContainText("4");
  await expect(queue.getByRole("button", { name: /order-211/ })).toBeVisible();
  await queue.getByLabel("Filter cases by status").selectOption("failed");
  await expect(queue.getByText("No cases match this status.")).toBeVisible();
  await queue.getByLabel("Filter cases by status").selectOption("");

  const first = await fillCase(page, "order-204", "The order arrived unopened. I'd like to return it for a full refund.");
  await capture(page, "submit");
  let firstKey: string | undefined;
  const loseFirstResponse = async (route: Route) => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch();
    const key = route.request().headers()["idempotency-key"];
    if (firstKey === undefined) {
      expect(response.status()).toBe(201);
      firstKey = key;
      await route.abort("failed");
    } else {
      expect(key).toBe(firstKey);
      expect(response.status()).toBe(200);
      await route.fulfill({ response });
    }
  };
  await page.route("**/v1/cases", loseFirstResponse);
  await first.getByRole("button", { name: "Submit case" }).click();
  await expect(first.getByRole("alert")).toContainText("Could not reach the operator API");
  await first.getByRole("button", { name: "Submit case" }).click();
  await expect(first).toBeHidden();
  await page.unroute("**/v1/cases", loseFirstResponse);
  await expect(detail.getByRole("heading", { name: "order-204" })).toBeVisible();
  await expect(detail.getByRole("button", { name: "Approve refund" })).toBeVisible();
  await expect(trace.getByText("Approval requested", { exact: true })).toBeVisible();
  await expect(ledger.getByText("No refund recorded.")).toBeVisible();
  await detail.getByLabel(/Decision note/).fill("Return condition verified. Approving the full amount.");
  await capture(page, "review");
  await detail.getByRole("button", { name: "Approve refund" }).click();
  await expect(ledger).toContainText("$120.00 recorded");
  await expect(trace.getByText("Refund approved", { exact: true })).toBeVisible();
  await expect(trace.getByText("Refund recorded", { exact: true })).toBeVisible();
  await expect(trace.getByText("Run finished", { exact: true })).toBeVisible();
  await expect(metrics.locator(".metric-card").filter({ hasText: "Total cases" })).toContainText("5");
  await capture(page, "approved");

  const second = await fillCase(page, "order-210", "Please review my request to return this order.");
  await second.getByRole("button", { name: "Submit case" }).click();
  await expect(second).toBeHidden();
  await expect(detail.getByRole("heading", { name: "order-210" })).toBeVisible();
  await expect(detail.getByRole("button", { name: "Deny refund" })).toBeVisible();
  await detail.getByLabel(/Decision note/).fill("Sending the case to support for a manual review.");
  await detail.getByRole("button", { name: "Deny refund" }).click();
  await expect(detail.getByText("Escalated", { exact: true })).toBeVisible();
  await expect(ledger.getByText("No refund recorded.")).toBeVisible();
  await expect(trace.getByText("Refund denied", { exact: true })).toBeVisible();
  await expect(trace.getByText("Case escalated", { exact: true })).toBeVisible();
  await trace.getByRole("listitem").filter({ hasText: "Refund denied" }).locator("summary").click();
  await expect(trace.getByText("approval.denied", { exact: true })).toBeVisible();
  await expect(metrics.locator(".metric-card").filter({ hasText: "Total cases" })).toContainText("6");
  await metrics.getByLabel("Metrics time window").selectOption("1");
  await expect(metrics.getByText("Case time includes approval wait.")).toBeVisible();
  await expect(metrics.locator(".metric-breakdown div").filter({ hasText: "Escalated" })).toContainText("2");
  await capture(page, "denied");
  await capture(page, "metrics", metrics);

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("heading", { name: "Support operations" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  await page.getByRole("button", { name: "Disconnect" }).click();
  await expect(page.getByLabel("Operator token")).toBeVisible();
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(dashboardErrors).toEqual([]);
});
