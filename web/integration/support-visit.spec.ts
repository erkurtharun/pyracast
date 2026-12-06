import { expect, test } from "@playwright/test";
import { signInToConsole } from "./support/console";

test("the console opens one visit and leave returns to the workspace", async ({
    page,
    context,
}) => {
    const first = `/admin/workspaces/${process.env.BROWSER_SUPPORT_TENANT}/`;
    const second = `/admin/workspaces/${process.env.BROWSER_SUPPORT_OTHER}/`;
    const codes = process.env.BROWSER_CONSOLE_RECOVERY_CODES!;
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        codes,
    );

    await page.goto(first);
    await page.getByLabel(/^Reason/).fill("Check the forecast");
    await page.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    await page.getByRole("button", { name: /Visit forecast plant/ }).click();
    await expect(page).toHaveURL(/\/forecast\//);
    await expect(page.getByLabel("Forecast date")).toHaveValue(
        process.env.BROWSER_DATE!,
    );
    await expect(page.locator(".forecast-stats strong")).toHaveText(
        process.env.BROWSER_FORECAST_TOTAL!,
    );
    await page.getByRole("button", { name: "Production", exact: true }).click();
    const source = page.locator(".production-source");
    await source
        .getByText("Source of actual production", { exact: true })
        .click();
    await expect(
        source.getByText("Not connected", { exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "Import CSV" })).toHaveCount(
        0,
    );
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toBeVisible();

    const other = await context.newPage();
    await other.goto(second);
    await other.getByLabel(/^Reason/).fill("Review another workspace");
    await other.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        other.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();

    await page.bringToFront();
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByText("Support visit ended.", { exact: true }),
    ).toBeVisible();
    await other.getByRole("button", { name: "Leave" }).click();
    await expect(other).toHaveURL(second);
});
