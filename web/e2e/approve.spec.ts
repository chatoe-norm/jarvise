import { expect, test, type Page, type Route } from "@playwright/test";
import { APPROVAL_ID, dashboardPayload } from "./dashboardMocks";

async function fulfillJson(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

async function stubDashboard(page: Page, getter: () => unknown) {
  await page.route("**/api/dashboard", async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    await fulfillJson(route, getter());
  });
}

function kpiCard(page: Page, label: string) {
  return page.locator("div.rounded-lg.border").filter({ hasText: label }).first();
}

test.describe("paper approval queue", () => {
  test("approve fills and updates queue plus open-position KPI", async ({ page }) => {
    let approved = false;
    await stubDashboard(page, () =>
      dashboardPayload({ pending: !approved, openPosition: approved }),
    );
    await page.route("**/approvals/approve", async (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().postData() ?? "").toContain(`id=${APPROVAL_ID}`);
      approved = true;
      await fulfillJson(route, { ok: true });
    });

    await page.goto("/");
    await expect(page.getByText("Jarvise")).toBeVisible();
    await expect(page.getByText("BTCUSDT")).toBeVisible();
    await expect(kpiCard(page, "Open positions")).toContainText("0");

    await page.getByRole("button", { name: /^Approve/ }).click();
    await expect(page.getByText("No pending approvals")).toBeVisible();
    await expect(page.getByText("BTCUSDT")).toHaveCount(0);
    await expect(kpiCard(page, "Open positions")).toContainText("1");
  });

  test("reject clears the queue without opening a position", async ({ page }) => {
    let rejected = false;
    await stubDashboard(page, () =>
      dashboardPayload({ pending: !rejected, openPosition: false }),
    );
    await page.route("**/approvals/reject", async (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().postData() ?? "").toContain(`id=${APPROVAL_ID}`);
      rejected = true;
      await fulfillJson(route, { ok: true });
    });

    await page.goto("/");
    await expect(page.getByText("BTCUSDT")).toBeVisible();
    await page.getByRole("button", { name: /^Reject/ }).click();
    await expect(page.getByText("No pending approvals")).toBeVisible();
    await expect(kpiCard(page, "Open positions")).toContainText("0");
  });

  test("kill-switch engaged blocks approve and shows owner-protective copy", async ({
    page,
  }) => {
    await stubDashboard(page, () => dashboardPayload({ killSwitch: true }));
    let approveCalled = false;
    await page.route("**/approvals/approve", async (route) => {
      approveCalled = true;
      await fulfillJson(route, { ok: false, error: "kill_switch" }, 403);
    });

    await page.goto("/");
    await expect(page.getByText("Kill ENGAGED")).toBeVisible();
    await expect(page.getByText("Kill switch engaged — approve blocked")).toBeVisible();
    await expect(page.getByRole("button", { name: /^Approve/ })).toBeDisabled();
    expect(approveCalled).toBe(false);
  });

  test("poll refresh shows a new fill without a manual reload", async ({ page }) => {
    let generation = 0;
    await stubDashboard(page, () =>
      dashboardPayload({
        pending: generation === 0,
        openPosition: generation > 0,
      }),
    );

    await page.clock.install();
    await page.goto("/");
    await expect(page.getByText("BTCUSDT")).toBeVisible();
    await expect(kpiCard(page, "Open positions")).toContainText("0");

    generation = 1;
    await page.clock.fastForward(30_000);
    await expect(page.getByText("No pending approvals")).toBeVisible();
    await expect(kpiCard(page, "Open positions")).toContainText("1");
  });
});
