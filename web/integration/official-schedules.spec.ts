import { expect, test } from "@playwright/test";
import {
    checkPage,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

test("a platform operator fetches plant schedule history after manual or automatic verification", async ({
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
    const last = process.env.BROWSER_KGUP_LAST!;
    const history = page.getByRole("region", { name: "Past plans" });
    const start = history.getByLabel(/^From:?$/);
    const end = history.getByLabel(/^Through:?$/);
    const fetch = history.getByRole("button", { name: "Fetch missing days" });
    const progress = page.getByRole("region", { name: "Collection progress" });

    await test.step("recover catalog access and use the selected unit", async () => {
        await page.goto(`/admin/plants/${process.env.BROWSER_KGUP_REGION!}/`);
        await page.getByRole("link", { name: "Plant schedule (KGÜP)" }).click();
        await expect(fetch).toBeHidden();
        await page
            .getByRole("link", { name: "Advanced options" })
            .press("Enter");
        const find = page.getByRole("button", { name: "Find market units" });
        await page.getByLabel(/^EPİAŞ organization ID:?$/).fill("31");
        await page.getByLabel(/^Catalog date:?$/).fill(first);
        await find.press("Enter");
        const error = page.getByRole("alert");
        await expect(error).toContainText(
            "EPİAŞ access is unavailable. Check the platform provider credentials.",
        );
        await expect(error).toBeFocused();
        await page.evaluate(() =>
            window.scrollTo({ top: 0, behavior: "instant" }),
        );
        await page.screenshot({
            path: testInfo.outputPath(
                "plant-schedule-catalog-error-mobile.png",
            ),
            fullPage: true,
        });
        await find.press("Enter");
        await page
            .getByRole("radio", { name: /Other market unit/ })
            .press("Space");
        await page
            .getByRole("radio", { name: /Other market unit/ })
            .press("ArrowLeft");
        await expect(
            page.getByRole("radio", { name: /Verified solar block/ }),
        ).toBeChecked();
        await page
            .getByRole("button", { name: "Use selected unit" })
            .press("Enter");
        await expect(page.getByLabel("First effective date")).toHaveValue(
            first,
        );
        await expect(
            page.getByText("40W000000000841Z", { exact: true }),
        ).toBeVisible();
        await expect(page.getByLabel(/^Organization ID:?$/)).toBeHidden();
        await expect(page.getByLabel(/^UEVÇB ID:?$/)).toBeHidden();
        await page
            .getByRole("button", { name: "Verify and save mapping" })
            .press("Enter");
        await expect(page.getByText(/Verified solar block.*841/)).toBeVisible();
        await page
            .getByRole("link", { name: "Back to plan history" })
            .press("Enter");
        await expect(
            history.getByRole("heading", { name: "Past plans" }),
        ).toBeFocused();
        await start.fill(first);
        await end.fill(last);
        await fetch.press("Enter");
        await expect(progress.getByRole("status")).toContainText(
            /Queued or running\s*2/,
        );
        await expect(
            progress.getByRole("heading", { name: "Collection progress" }),
        ).toBeFocused();
        await page.evaluate(() =>
            window.scrollTo({ top: 0, behavior: "instant" }),
        );
        await checkPage(page, testInfo, "official-schedule-history-mobile");
    });

    await test.step("fetch history directly from a verified EPİAŞ connection", async () => {
        await page.goto(
            `/admin/plants/${process.env.BROWSER_KGUP_VERIFIED_REGION!}/`,
        );
        await page.getByRole("link", { name: "Plant schedule (KGÜP)" }).click();
        await expect(
            history.getByText(
                "Plans are collected automatically from your EPİAŞ connection.",
            ),
        ).toBeVisible();
        await expect(history.getByRole("button")).toHaveCount(1);
        await expect(start).toBeVisible();
        await expect(end).toBeVisible();
        await expect(fetch).toBeEnabled();
        await expect(
            page.getByRole("button", { name: "Find market units" }),
        ).toBeHidden();
        await expect(
            page.getByLabel("Verified measurement basis"),
        ).toBeHidden();

        await page.getByRole("button", { name: "Türkçe" }).click();
        await expect(
            page.getByRole("heading", {
                name: "Santral planı (KGÜP)",
                level: 1,
            }),
        ).toBeVisible();
        await expect(
            page
                .getByRole("region", { name: "Geçmiş planlar" })
                .getByText("Planlar EPİAŞ bağlantınızdan otomatik alınıyor."),
        ).toBeVisible();
        await checkPage(page, testInfo, "plant-schedule-verified-tr-mobile");
        await page.setViewportSize({ width: 1440, height: 900 });
        await checkPage(page, testInfo, "plant-schedule-verified-tr-desktop");
        await page.setViewportSize({ width: 360, height: 800 });
        await page.getByRole("button", { name: "English" }).click();

        await start.fill(last);
        await end.fill(first);
        await fetch.press("Enter");
        const rangeError = history.getByRole("alert");
        await expect(rangeError).toContainText(
            "Choose up to 366 days through today.",
        );
        await expect(rangeError).toBeFocused();
        await expect(start).toHaveValue(last);
        await expect(end).toHaveValue(first);

        await start.fill(first);
        await end.fill(last);
        await fetch.press("Enter");
        await expect(progress.getByRole("status")).toContainText(
            /Queued or running\s*2/,
        );
        for (let attempt = 0; attempt < 2; attempt++) {
            const [refreshed] = await Promise.all([
                page.waitForResponse(
                    (response) =>
                        response.request().isNavigationRequest() &&
                        response.request().method() === "GET" &&
                        new URL(response.url()).searchParams.get("first") ===
                            first,
                    { timeout: 10_000 },
                ),
                progress
                    .getByRole("button", { name: "Refresh progress" })
                    .press("Enter"),
            ]);
            expect(refreshed.ok()).toBe(true);
            await expect(progress.getByRole("status")).toContainText(
                /Queued or running\s*2/,
            );
            await expect(
                progress.getByRole("heading", { name: "Collection progress" }),
            ).toBeFocused();
        }
    });
    expect(violations).toEqual([]);
});
