import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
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
        range: "Date range",
        start: "Start date",
        show: "Show",
        missing: "No value.",
        note: "— means no value.",
        unavailable: "No hourly data for 9 Nov 2026.",
        daily: "Download daily CSV",
        download: "Download hourly CSV",
        notCompared: "Days not compared",
        compared: "Days compared",
        dailyOverview: "Daily comparison",
        export: "Download",
        excel: "Download Excel",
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
        range: "Tarih aralığı",
        start: "Başlangıç tarihi",
        show: "Göster",
        missing: "Değer yok.",
        note: "— değer olmadığını gösterir.",
        unavailable: "9 Kasım 2026 için saatlik veri yok.",
        daily: "Günlük CSV indir",
        download: "Saatlik CSV indir",
        notCompared: "Karşılaştırılamayan günler",
        compared: "Karşılaştırılan günler",
        dailyOverview: "Günlük karşılaştırma",
        export: "İndir",
        excel: "Excel indir",
        first: "11 Kasım 2026",
        second: "10 Kasım 2026",
    },
};

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`daylight hours can be opened for a ${role} in ${language}`, async ({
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
                    return {
                        ...data,
                        matched_days: 2,
                        days: data.days.map((day) => {
                            if (day.date === "2026-11-09")
                                return {
                                    ...day,
                                    status: "missing",
                                    reason: "incomplete_or_invalid_day",
                                    measured_energy_mwh: null,
                                    error_mwh: null,
                                };
                            if (
                                day.date !== "2026-11-10" ||
                                !query.has("forecast_time")
                            )
                                return day;
                            return {
                                ...day,
                                hours: day.hours.map((hour) => ({
                                    ...hour,
                                    predicted_energy_mwh: 30,
                                    error_mwh: 13.5,
                                })),
                            };
                        }),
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
            const trigger = page.getByRole("button", {
                name: words.export,
                exact: true,
            });
            const notCompared = page.locator("summary", {
                hasText: `${words.notCompared} (1)`,
            });
            const dailyOverview = page
                .locator("summary")
                .getByText(words.dailyOverview, { exact: true });
            await expect(block).toHaveJSProperty("open", false);
            await summary.click();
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
            expect(
                await table.evaluate((element) => {
                    const region = element.parentElement!;
                    return region.scrollWidth - region.clientWidth;
                }),
            ).toBe(0);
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
                    trigger,
                    page.locator(".stat").filter({ hasText: words.dailyError }),
                    notCompared,
                    dailyOverview,
                    summary,
                    hourlyError,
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
            for (const control of [
                trigger,
                notCompared,
                dailyOverview,
                summary,
                day,
            ]) {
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
            const range = page.getByLabel(words.range, { exact: true });
            const show = page.getByRole("button", {
                name: words.show,
                exact: true,
            });
            await range.selectOption("custom_range");
            const beforeReapply = page.url();
            await show.click();
            await expect(show).toBeHidden();
            await expect(page).toHaveURL(beforeReapply);
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveValue("08:50");
            await expect(day).toHaveValue("2026-11-10");
            await range.selectOption("custom_range");
            await page
                .getByLabel(words.start, { exact: true })
                .fill("2026-11-08");
            await show.click();
            await expect(page).toHaveURL(/start=2026-11-08&end=2026-11-11/);
            await expect(page).not.toHaveURL(/day=/);
            await expect(page).not.toHaveURL(/time=/);
            await expect(block).toHaveJSProperty("open", false);
            await summary.click();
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

for (const [scenario, language] of [
    ["one day", "en"],
    ["one day", "tr"],
    ["no complete hours", "en"],
    ["no complete hours", "tr"],
    ["no hours", "en"],
    ["no compared days", "en"],
] as const) {
    test(`hourly comparison with ${scenario} in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const zero = scenario !== "one day";
            const matched = scenario !== "no compared days";
            return {
                ...data,
                requested_days: 1,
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
        const words = labels[language];
        const block = page.locator("details", {
            has: page.locator("summary", { hasText: words.hourly }),
        });
        const error = page
            .locator(".stat")
            .filter({ hasText: words.hourlyError });
        if (scenario === "one day" || scenario === "no complete hours") {
            const value = language === "tr" ? "3,50 MWh" : "3.50 MWh";
            await expect(error).toHaveText(
                `${words.hourlyError}${scenario === "one day" ? value : "—"}`,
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
                ).toHaveText(`${words.count}0`);
        } else {
            await expect(error).toHaveCount(0);
            await expect(block).toHaveCount(0);
            const trigger = page.getByRole("button", {
                name: words.export,
                exact: true,
            });
            await trigger.click();
            await expect(
                page.getByRole("button", { name: words.download, exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByRole("button", { name: words.daily, exact: true }),
            ).toBeVisible();
            await trigger.press("Escape");
            if (scenario === "no compared days") {
                await expect(
                    page.getByText("Days not compared (1)", { exact: true }),
                ).toBeVisible();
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

test("choosing the only day moves focus into the hourly table", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        return {
            ...data,
            matched_hours: 9,
            days: data.days.map((day) =>
                day.date === "2026-11-11" ? day : { ...day, hours: [] },
            ),
        };
    });
    await page.goto(`${address}&day=2026-11-09`);
    const block = page.locator("details", {
        has: page.locator("summary", { hasText: labels.en.hourly }),
    });
    const select = block.getByLabel(labels.en.day, { exact: true });
    const table = block.getByRole("table");
    await expect(
        block.getByText(labels.en.unavailable, { exact: true }),
    ).toBeVisible();
    await expect(select.locator("option:checked")).toHaveText("9 Nov 2026");
    await expect(select.locator("option:checked")).toBeDisabled();
    await select.focus();
    await select.selectOption("2026-11-11");
    await expect(table.locator("tbody tr")).toHaveCount(10);
    await expect(select).toHaveCount(0);
    await expect(block.locator(":focus")).toHaveCount(1);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("a historical forecast keeps its hourly values when production is missing", async ({
    page,
}) => {
    const date = "2026-11-11";
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        const forecast = data.days.find((day) => day.date === date)!;
        return {
            ...data,
            start_date: date,
            end_date: date,
            requested_days: 1,
            matched_days: 0,
            matched_hours: 0,
            hourly_mae_mwh: null,
            days: [
                {
                    ...forecast,
                    status: "missing",
                    reason: "incomplete_or_invalid_day",
                    issue: null,
                    forecast_slot_at: "2026-11-10T06:00:00Z",
                    measured_energy_mwh: null,
                    error_mwh: null,
                    hours: forecast.hours.map((hour) => ({
                        ...hour,
                        measured_energy_mwh: null,
                        error_mwh: null,
                        provisional_production: false,
                    })),
                },
            ],
        };
    });
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
    );
    const hourly = page.locator("details", {
        has: page.locator("summary", { hasText: "Hourly comparison" }),
    });
    await expect(hourly).toHaveJSProperty("open", true);
    await expect(hourly.locator("caption")).toContainText("10 Nov 2026, 09:00");
    const row = hourly.getByRole("row").filter({
        has: page.getByRole("rowheader", { name: "07:00–08:00", exact: true }),
    });
    await expect(
        row.getByRole("cell", { name: "No value.", exact: true }),
    ).toHaveCount(2);
    await expect(
        row.getByRole("cell", { name: "1.00", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("No forecast to compare for these dates.", {
            exact: true,
        }),
    ).toHaveCount(0);
});

test("a refused comparison range clears the range and hourly day from the address", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        return {
            ...data,
            start_date: "2026-11-11",
            end_date: "2026-11-11",
            requested_days: 1,
            matched_days: 1,
            days: data.days.filter((day) => day.date === "2026-11-11"),
        };
    });
    await page.route("**/plants/21/performance/**", (route) => {
        if (!new URL(route.request().url()).searchParams.has("start_date"))
            return route.fallback();
        return route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the dates and try again.",
                {
                    fields: {
                        start_date: "Choose a start date within the past year.",
                    },
                },
            ),
        });
    });
    await page.goto(`${address}&day=2026-11-10`);
    await expect(page).toHaveURL(`${plantPath}/production/?view=comparison`);
    await expect(
        page.getByRole("table", { name: /^11 Nov 2026/ }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    test(`comparison column headings keep whole words at phone width in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        await page.setViewportSize({ width: 390, height: 844 });
        await mockHourlyComparison(page, language, "viewer");
        await page.goto(address);
        await page
            .locator("summary")
            .getByText(words.hourly, { exact: true })
            .click();
        for (const summary of [words.hourly, `${words.compared} (3)`]) {
            const table = page
                .locator("details", {
                    has: page.locator("summary", { hasText: summary }),
                })
                .getByRole("table");
            const headers = table.getByRole("columnheader");
            await expect(headers).toHaveCount(4);
            const splitWords = await headers.evaluateAll((elements) =>
                elements.flatMap((header) => {
                    const text = header.firstChild;
                    if (!(text instanceof Text))
                        throw new Error("Expected a text heading.");
                    const range = document.createRange();
                    return [...text.data.matchAll(/\S+/g)].flatMap(
                        ({ 0: word, index }) => {
                            range.setStart(text, index);
                            range.setEnd(text, index + word.length);
                            return range.getClientRects().length === 1
                                ? []
                                : [word];
                        },
                    );
                }),
            );
            expect(splitWords, summary).toEqual([]);
            const cells = await table
                .locator("tbody tr")
                .first()
                .locator("th, td")
                .evaluateAll((elements) =>
                    elements.map((cell) => {
                        const { left, right } = cell.getBoundingClientRect();
                        return left >= 0 && right <= window.innerWidth;
                    }),
                );
            expect(cells, summary).toEqual([true, true, true, true]);
            expect(
                await table.evaluate((element) => {
                    const region = element.parentElement!;
                    return region.scrollWidth - region.clientWidth;
                }),
                summary,
            ).toBe(0);
        }
    });
}

test("the download popover fits the viewport and keeps the results in place", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer");
    await page.goto(address);
    const trigger = page.getByRole("button", {
        name: labels.en.export,
        exact: true,
    });
    const panel = page.getByRole("group", {
        name: labels.en.export,
        exact: true,
    });
    const result = page.getByRole("img", { name: "Absolute error by day" });
    const heading = page.getByRole("heading", {
        name: "Comparison",
        exact: true,
    });
    await expect(result).toBeVisible();
    for (const width of [1440, 390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        await heading.scrollIntoViewIfNeeded();
        const before = await result.boundingBox();
        await expect(panel).toBeHidden();
        await trigger.press("Enter");
        await expect(panel).toBeVisible();
        await expect(panel.getByRole("button")).toHaveText([
            labels.en.excel,
            labels.en.daily,
            labels.en.download,
        ]);
        const {
            x,
            y,
            width: panelWidth,
            height,
        } = (await panel.boundingBox())!;
        expect(x).toBeGreaterThanOrEqual(0);
        expect(x + panelWidth).toBeLessThanOrEqual(width);
        expect(y).toBeGreaterThanOrEqual(0);
        expect(y + height).toBeLessThanOrEqual(844);
        const button = (await trigger.boundingBox())!;
        expect(x + panelWidth).toBeCloseTo(button.x + button.width, 0);
        const gap = Math.max(
            y - (button.y + button.height),
            button.y - (y + height),
        );
        expect(gap).toBeGreaterThanOrEqual(6);
        expect(gap).toBeLessThanOrEqual(10);
        expect(await result.boundingBox()).toEqual(before);
        await page.keyboard.press("Tab");
        await expect(
            panel.getByRole("button", { name: labels.en.excel }),
        ).toBeFocused();
        await page.keyboard.press("Escape");
        await expect(panel).toBeHidden();
        await expect(trigger).toBeFocused();
        await trigger.click();
        await heading.click();
        await expect(panel).toBeHidden();
    }
});

test("the forecast time in the hourly caption uses the clock of the comparison answer", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        timezone: "Europe/Berlin",
    }));
    await page.goto(`${address}&day=2026-11-10`);
    const table = page.getByRole("table").filter({
        has: page.locator("caption", { hasText: labels.en.second }),
    });
    await expect(table.locator("caption")).toContainText("07:00");
    await expect(table.locator("caption")).not.toContainText("09:00");
});
