import { expect, test } from "@playwright/test";

test("shows the heading", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("ciwf e2e");
});

test("the button reacts", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Go" }).click();
  await expect(page.locator("#out")).toHaveText("clicked");
});
