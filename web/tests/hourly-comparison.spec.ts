import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";

const address = `${plantPath}/production/?view=comparison&start=2026-11-09&end=2026-11-11`;
const labels = {
    en: {
        hourly: "Hourly comparison",
        hourlyError: "Average hourly error",
        dailyError: "Average daily error",
        count: "Hours compared",
        day: "Day",
        time: "Forecast time",
        show: "Show",
        missing: "No value.",
        note: "— means no value.",
        unavailable: "No hourly data for 9 Nov 2026.",
        daily: "Download daily CSV",
        download: "Download hourly CSV",
        notCompared: "Days not compared",
        compared: "Days compared",
        first: "11 Nov 2026",
        second: "10 Nov 2026",
    },
    tr: {
        hourly: "Saatlik karşılaştırma",
        hourlyError: "Ortalama saatlik hata",
        dailyError: "Ortalama günlük hata",
        count: "Karşılaştırılan saatler",
        day: "Gün",
        time: "Tahmin saati",
        show: "Göster",
        missing: "Değer yok.",
        note: "— değer olmadığını gösterir.",
        unavailable: "9 Kasım 2026 için saatlik veri yok.",
        daily: "Günlük CSV indir",
        download: "Saatlik CSV indir",
        notCompared: "Karşılaştırılamayan günler",
        compared: "Karşılaştırılan günler",
        first: "11 Kasım 2026",
        second: "10 Kasım 2026",
    },
};

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`daylight hours open for a ${role} in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            await page.setViewportSize({ width: 390, height: 844 });
            const requests = await mockHourlyComparison(
                page,
                language,
                role,
                (query) => {
                    const data = hourlyComparison();
                    if (!query.has("forecast_time")) return data;
                    return {
                        ...data,
                        days: data.days.map((day) =>
                            day.date === "2026-11-10"
                                ? {
                                      ...day,
                                      hours: day.hours.map((hour) => ({
                                          ...hour,
                                          predicted_energy_mwh: 30,
                                          error_mwh: 13.5,
                                      })),
                                  }
                                : day,
                        ),
                    };
                },
            );
            await page.goto(address);

            const hourlyError = page
                .locator(".stat")
                .filter({ hasText: words.hourlyError });
            await expect(hourlyError).toContainText(
                language === "tr" ? "3,50 MWh" : "3.50 MWh",
            );
            await expect(
                page.locator(".stat").filter({ hasText: words.count }),
            ).toContainText("12");
            const block = page.locator("details", {
                has: page.locator("summary", { hasText: words.hourly }),
            });
            const summary = block.locator("summary");
            const day = block.getByLabel(words.day, { exact: true });
            const table = block.getByRole("table");
            const rows = table.locator("tbody tr");
            const daily = page.getByRole("button", {
                name: words.daily,
                exact: true,
            });
            const download = page.getByRole("button", {
                name: words.download,
                exact: true,
            });
            await expect(block).toHaveJSProperty("open", true);
            await expect(table.locator("caption")).toContainText(words.first);
            await expect(table.locator("caption")).toContainText("09:00");
            await expect(rows).toHaveCount(10);
            await expect(rows.first().getByRole("rowheader")).toHaveText(
                "07:00–08:00",
            );
            await expect(rows.last().getByRole("rowheader")).toHaveText(
                "16:00–17:00",
            );
            await expect(
                rows.first().getByText(words.missing, { exact: true }),
            ).toHaveCount(2);
            await expect(
                block.getByText(words.note, { exact: true }),
            ).toBeVisible();
            await expect(rows.nth(3)).toContainText(
                language === "tr" ? "+3,00" : "+3.00",
            );
            await expect(day.locator("option")).toHaveText([
                words.first,
                words.second,
            ]);
            await expect(page.locator("main")).not.toContainText("EPİAŞ");

            const cells = await rows
                .nth(5)
                .locator("th, td")
                .evaluateAll((elements) =>
                    elements.map((cell) => {
                        const { left, right } = cell.getBoundingClientRect();
                        return left >= 0 && right <= window.innerWidth;
                    }),
                );
            expect(cells).toEqual([true, true, true, true]);
            for (const width of [320, 390, 1440]) {
                await page.setViewportSize({ width, height: 844 });
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            }
            await page.setViewportSize({ width: 390, height: 844 });
            const order = await Promise.all(
                [
                    page.locator(".stat").filter({ hasText: words.dailyError }),
                    hourlyError,
                    page.getByText(new RegExp(`^${words.notCompared} \\(`)),
                    daily,
                    summary,
                    page.locator("summary", {
                        hasText: new RegExp(`^${words.compared} \\(`),
                    }),
                ].map(async (element) => {
                    const box = await element.boundingBox();
                    return box?.y;
                }),
            );
            expect(order).toEqual(
                [...order].sort((a, b) => (a ?? 0) - (b ?? 0)),
            );
            expect(order.every((y) => y !== undefined)).toBe(true);
            await page.getByLabel(words.time, { exact: true }).focus();
            for (const control of [daily, download, summary, day]) {
                await page.keyboard.press("Tab");
                await expect(control).toBeFocused();
                expect(
                    await control.evaluate((element) =>
                        element.matches(":focus-visible"),
                    ),
                ).toBe(true);
            }
            expect(await accessibilityViolations(page)).toEqual([]);

            const history = await page.evaluate(() => window.history.length);
            const count = requests.length;
            await day.selectOption("2026-11-10");
            await expect(rows).toHaveCount(3);
            await expect(day).toBeFocused();
            await expect(page).toHaveURL(/day=2026-11-10/);
            expect(requests).toHaveLength(count);
            expect(await page.evaluate(() => window.history.length)).toBe(
                history,
            );
            await page.reload();
            await expect(rows).toHaveCount(3);
            await page
                .getByLabel(words.time, { exact: true })
                .selectOption("08:50");
            await expect(rows.first()).toContainText(
                language === "tr" ? "30,00" : "30.00",
            );
            await expect(page).toHaveURL(/day=2026-11-10/);
            expect(requests.at(-1)?.get("forecast_time")).toBe("08:50");
            await page
                .getByRole("button", { name: words.show, exact: true })
                .click();
            await expect(page).not.toHaveURL(/day=/);
            await expect(rows).toHaveCount(10);

            await page.goto(`${address}&day=2026-11-09`);
            await expect(
                block.getByText(words.unavailable, { exact: true }),
            ).toBeVisible();
            await expect(day.locator("option:checked")).toBeDisabled();
            await expect(table).toHaveCount(0);
            await day.selectOption("2026-11-11");
            await expect(rows).toHaveCount(10);
            await summary.click();
            await expect(table).toBeHidden();
        });
    }
}

for (const scenario of [
    "one day",
    "no complete hours",
    "no hours",
    "no compared days",
] as const) {
    test(`hourly comparison with ${scenario}`, async ({ page }) => {
        await mockHourlyComparison(page, "en", "viewer", () => {
            const data = hourlyComparison();
            const zero = scenario !== "one day";
            const matched = scenario !== "no compared days";
            return {
                ...data,
                matched_days: matched ? 1 : 0,
                matched_hours: zero ? 0 : 9,
                hourly_mae_mwh: zero ? null : 3.5,
                days: data.days
                    .filter((day) => day.date === "2026-11-11")
                    .map((day) => ({
                        ...day,
                        status: matched ? "matched" : "missing",
                        hours:
                            scenario === "one day"
                                ? day.hours
                                : scenario === "no complete hours"
                                  ? day.hours.map((hour) => ({
                                        ...hour,
                                        measured_energy_mwh: null,
                                        error_mwh: null,
                                        provisional_production: false,
                                    }))
                                  : [],
                    })),
            };
        });
        await page.goto(address);
        const words = labels.en;
        const block = page.locator("details", {
            has: page.locator("summary", { hasText: words.hourly }),
        });
        const error = page
            .locator(".stat")
            .filter({ hasText: words.hourlyError });
        if (scenario === "one day" || scenario === "no complete hours") {
            await expect(error).toContainText(
                scenario === "one day" ? "3.50 MWh" : "—",
            );
            await expect(
                block.getByRole("table").locator("caption"),
            ).toContainText(words.first);
            await expect(
                block.getByLabel(words.day, { exact: true }),
            ).toHaveCount(0);
            if (scenario === "no complete hours")
                await expect(
                    page.locator(".stat").filter({ hasText: words.count }),
                ).toHaveText("Hours compared0");
        } else {
            await expect(page.getByText(/^Days not compared \(/)).toBeVisible();
            await expect(error).toHaveCount(0);
            await expect(block).toHaveCount(0);
            await expect(
                page.getByRole("button", { name: words.download, exact: true }),
            ).toHaveCount(0);
            if (scenario === "no compared days") {
                await expect(
                    page.locator("details", {
                        has: page.locator("summary", {
                            hasText: words.notCompared,
                        }),
                    }),
                ).toHaveJSProperty("open", true);
            }
        }
    });
}
