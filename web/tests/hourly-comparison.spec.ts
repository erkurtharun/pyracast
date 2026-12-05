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
        count: "12 hours compared",
        day: "Day",
        time: "Forecast time",
        range: "Date range",
        start: "Start date",
        show: "Show",
        missing: "No value.",
        note: "— means no value.",
        unavailable: "No hourly data for 9 Nov 2026.",
        notCompared: "Days not compared",
        compared: "Days compared",
        dailyOverview: "Daily comparison",
        excel: "Download Excel",
        provisional: "Provisional",
        provisionalWarning: "Includes provisional production values.",
        first: "11 Nov 2026",
        second: "10 Nov 2026",
    },
    tr: {
        hourly: "Saatlik karşılaştırma",
        hourlyError: "Ortalama saatlik hata",
        dailyError: "Ortalama günlük hata",
        count: "12 saat karşılaştırıldı",
        day: "Gün",
        time: "Tahmin saati",
        range: "Tarih aralığı",
        start: "Başlangıç tarihi",
        show: "Göster",
        missing: "Değer yok.",
        note: "— değer olmadığını gösterir.",
        unavailable: "9 Kasım 2026 için saatlik veri yok.",
        notCompared: "Karşılaştırılamayan günler",
        compared: "Karşılaştırılan günler",
        dailyOverview: "Günlük karşılaştırma",
        excel: "Excel indir",
        provisional: "Geçici",
        provisionalWarning: "Geçici üretim değerleri içerir.",
        first: "11 Kasım 2026",
        second: "10 Kasım 2026",
    },
};

test("a wide hourly table with a missing last value scrolls within the phone viewport", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    const data = hourlyComparison();
    const latest = data.days.at(-1)!;
    const wideValue = 123456789012.01;
    await mockHourlyComparison(page, "tr", "viewer", () => ({
        ...data,
        days: [
            ...data.days.slice(0, -1),
            {
                ...latest,
                hours: latest.hours.map((hour) => ({
                    ...hour,
                    predicted_energy_mwh: wideValue,
                    measured_energy_mwh:
                        hour.measured_energy_mwh == null ? null : wideValue,
                    error_mwh: hour.error_mwh == null ? null : wideValue,
                })),
            },
        ],
    }));
    await page.goto(address);
    const region = page.getByRole("region", {
        name: labels.tr.hourly,
        exact: true,
    });
    await expect(
        region.locator("tbody tr").first().locator("td").last(),
    ).toContainText(labels.tr.missing);
    expect(
        await region.evaluate(
            ({ scrollWidth, clientWidth }) => scrollWidth - clientWidth,
        ),
    ).toBeGreaterThan(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
});

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`daylight hours start open for a ${role} in ${language}`, async ({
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
            const block = page.locator("details", {
                has: page.locator("summary", { hasText: words.hourly }),
            });
            const summary = block.locator("summary");
            const day = block.getByLabel(words.day, { exact: true });
            const table = block.getByRole("table");
            const rows = table.locator("tbody tr");
            const download = page.getByRole("button", {
                name: words.excel,
                exact: true,
            });
            const notCompared = page.locator("summary", {
                hasText: `${words.notCompared} (1)`,
            });
            const dailyOverview = page
                .locator("summary")
                .getByText(words.dailyOverview, { exact: true });
            await expect(block).toHaveJSProperty("open", true);
            await expect(table).toBeVisible();
            await expect(table.locator("caption")).toContainText(words.first);
            await expect(hourlyError.locator("strong")).toHaveText(
                language === "tr" ? "3,50 MW" : "3.50 MW",
            );
            await expect(hourlyError).toContainText(words.count);
            await expect(table.locator("caption")).toBeVisible();
            await expect(table.locator("caption")).toContainText(
                `${words.time}: ${words.second}, 09:00`,
            );
            await expect(table.locator("caption")).not.toContainText(
                words.provisional,
            );
            await expect(
                page.getByRole("rowheader").getByText(words.provisional, {
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                page.getByText(words.provisionalWarning, { exact: true }),
            ).toBeVisible();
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
                    download,
                    hourlyError,
                    page.locator(".stat").filter({ hasText: words.dailyError }),
                    notCompared,
                    dailyOverview,
                    summary,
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
                download,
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
            await expect(block).toHaveJSProperty("open", true);
            await expect(table).toBeVisible();
            await expect(table.locator("caption")).toContainText(words.first);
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
                        reason: matched ? null : "incomplete_or_invalid_day",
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
            if (scenario === "one day") {
                await expect(error.locator("strong")).toHaveText(
                    language === "tr" ? "3,50 MW" : "3.50 MW",
                );
                await expect(error).toContainText(
                    language === "tr"
                        ? "9 saat karşılaştırıldı"
                        : "9 hours compared",
                );
            } else {
                await expect(error).toHaveCount(0);
            }
            await expect(
                block.getByRole("table").locator("caption"),
            ).toContainText(words.first);
            await expect(
                block.getByLabel(words.day, { exact: true }),
            ).toHaveCount(0);
        } else {
            await expect(error).toHaveCount(0);
            await expect(block).toHaveCount(0);
            const download = page.getByRole("button", {
                name: words.excel,
                exact: true,
            });
            await expect(download).toBeEnabled();
            if (scenario === "no compared days") {
                await expect(
                    page.getByText(
                        "Production values are missing or not usable",
                        {
                            exact: true,
                        },
                    ),
                ).toBeVisible();
                await expect(
                    page.locator("details", {
                        has: page.locator("summary", {
                            hasText: words.notCompared,
                        }),
                    }),
                ).toHaveCount(0);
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
    await expect(hourly.locator("caption")).toHaveText("11 Nov 2026");
    await expect(
        page.getByRole("status").filter({ hasText: "Forecast time:" }),
    ).toContainText("Forecast time: 10 Nov 2026, 09:00");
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
        page.getByText("No forecast to compare", {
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
        await expect(
            page.locator(".stat").filter({ hasText: words.compared }),
        ).toContainText("3");
        await expect(
            page
                .locator("summary")
                .getByText(words.dailyOverview, { exact: true }),
        ).toBeVisible();
        for (const summary of [words.hourly, words.dailyOverview]) {
            const columnCount = summary === words.hourly ? 4 : 5;
            const table = page
                .locator("details", {
                    has: page.locator("summary", { hasText: summary }),
                })
                .getByRole("table");
            const headers = table.getByRole("columnheader");
            await expect(headers).toHaveCount(columnCount);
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
            expect(cells, summary).toEqual(
                Array.from({ length: columnCount }, () => true),
            );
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

test("the Excel download fits the viewport and keeps the results in place", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer");
    await page.goto(address);
    const download = page.getByRole("button", {
        name: labels.en.excel,
        exact: true,
    });
    const result = page.getByRole("img", { name: "Absolute error by day" });

    await expect(result).toBeVisible();
    await expect(download).toHaveCount(1);
    await expect(
        page.getByRole("button", { name: /download.*csv/i }),
    ).toHaveCount(0);

    const resultPosition = () =>
        result.evaluate((element) => {
            const { left, top, width, height } =
                element.getBoundingClientRect();
            return [left + window.scrollX, top + window.scrollY, width, height];
        });
    for (const width of [1440, 390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        await download.scrollIntoViewIfNeeded();
        const before = await resultPosition();
        const button = (await download.boundingBox())!;
        expect(button.x).toBeGreaterThanOrEqual(0);
        expect(button.x + button.width).toBeLessThanOrEqual(width);
        expect(button.y).toBeGreaterThanOrEqual(0);
        expect(button.y + button.height).toBeLessThanOrEqual(844);

        await page.getByLabel(labels.en.time, { exact: true }).focus();
        await page.keyboard.press("Tab");
        await expect(download).toBeFocused();
        expect(await resultPosition()).toEqual(before);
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
