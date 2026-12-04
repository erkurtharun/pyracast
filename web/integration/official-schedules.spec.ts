import { expect, test } from "@playwright/test";
import {
    checkPage,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

test("a platform operator retries the official catalog, chooses the unit and requests history", async ({
    page,
}, testInfo) => {
    test.setTimeout(70_000);
    const violations = await recordCspViolations(page);
    await page.setViewportSize({ width: 360, height: 800 });
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_CONSOLE_RECOVERY_CODES!,
    );
    const first = process.env.BROWSER_KGUP_FIRST!;
    await page.goto(`/admin/plants/${process.env.BROWSER_KGUP_REGION!}/`);
    await page.getByRole("link", { name: "Official first KGÜP" }).click();
    const find = page.getByRole("button", { name: "Find market units" });
    await page.getByLabel(/^EPİAŞ organization ID:?$/).fill("31");
    await page.getByLabel(/^Catalog date:?$/).fill(first);
    await find.click();
    await expect(
        page.getByText(
            "EPİAŞ access is unavailable. Check the platform provider credentials.",
        ),
    ).toBeVisible();
    await find.click();
    await page.getByRole("radio", { name: /Verified solar block/ }).check();
    await page.getByRole("button", { name: "Use selected unit" }).click();
    await expect(page.getByLabel("First effective date")).toHaveValue(first);
    await expect(page.getByLabel(/^Organization ID:?$/)).toHaveValue("31");
    await expect(page.getByLabel(/^UEVÇB ID:?$/)).toHaveValue("841");
    await page.getByRole("button", { name: "Verify and save mapping" }).click();
    await expect(page.getByText(/Verified solar block.*841/)).toBeVisible();
    const history = page.getByRole("region", { name: "Official plan history" });
    await history.getByLabel(/^From:?$/).fill(first);
    await history
        .getByLabel(/^Through:?$/)
        .fill(process.env.BROWSER_KGUP_LAST!);
    await history
        .getByRole("button", { name: "Collect history for these dates" })
        .click();
    await expect(history.getByRole("status")).toContainText(
        /Queued or running\s*2/,
    );
    await checkPage(page, testInfo, "official-schedule-history-mobile");
    expect(violations).toEqual([]);
});
