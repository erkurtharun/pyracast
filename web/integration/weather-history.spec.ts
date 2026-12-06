import { expect, test, type Locator } from "@playwright/test";
import { signInToConsole } from "./support/console";

async function visibleBox(locator: Locator) {
    await expect(locator).toBeVisible();
    const box = await locator.boundingBox();
    if (!box) throw new Error("Visible control has no bounding box");
    return box;
}

test("weather history controls fit mobile and desktop in both languages", async ({
    page,
}) => {
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_CONSOLE_RECOVERY_CODES!,
    );
    const plant = `/admin/plants/${process.env.BROWSER_WEATHER_REGION!}/#weather-history`;
    for (const labels of [
        {
            preparation: "Preparation",
            history: "Weather history",
            stopped: "Stopped: The weather service is not responding",
            retry: "Retry",
            detail: /calls in this load$/,
            load: "Call limit per load",
            month: "Monthly call limit",
        },
        {
            preparation: "Hazırlık",
            history: "Hava geçmişi",
            stopped: "Durdu: Hava servisi yanıt vermiyor",
            retry: "Yeniden dene",
            detail: /Bu yüklemede .* çağrı$/,
            load: "Yükleme başına çağrı sınırı",
            month: "Aylık çağrı sınırı",
        },
    ]) {
        if (labels.history === "Hava geçmişi") {
            await page.getByRole("button", { name: "Türkçe" }).click();
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        }
        for (const width of [390, 1440]) {
            await page.setViewportSize({ width, height: 900 });
            await page.goto(plant);
            const panel = page.getByRole("region", {
                name: labels.preparation,
            });
            await expect(panel).toHaveCount(1);
            const title = await visibleBox(
                panel.getByText(labels.history, { exact: true }),
            );
            const state = await visibleBox(
                panel.getByText(labels.stopped, { exact: true }),
            );
            const detail = await visibleBox(panel.getByText(labels.detail));
            const retry = panel.getByRole("button", {
                name: labels.retry,
                exact: true,
            });
            const action = await visibleBox(retry);
            await retry.focus();
            await expect(retry).toBeFocused();
            if (width === 390) {
                expect(state.y).toBeGreaterThanOrEqual(title.y + title.height);
                expect(detail.y).toBeGreaterThanOrEqual(state.y + state.height);
                expect(action.y).toBeGreaterThanOrEqual(
                    detail.y + detail.height,
                );
            } else {
                expect(state.x).toBeGreaterThan(title.x);
                expect(action.x).toBeGreaterThan(title.x);
                expect(Math.abs(state.y - title.y)).toBeLessThan(action.height);
                expect(Math.abs(action.y - title.y)).toBeLessThan(
                    action.height,
                );
            }
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);

            await page.goto("/admin/settings/#weather-history");
            for (const field of [labels.load, labels.month]) {
                const accessibleName = new RegExp(`^${field}:?$`);
                const input = await visibleBox(page.getByLabel(accessibleName));
                const label = await visibleBox(
                    page.locator("label").filter({ hasText: accessibleName }),
                );
                expect(input.y).toBeGreaterThanOrEqual(label.y + label.height);
            }
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
        }
    }
});
