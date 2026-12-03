import { accessibilityViolations } from "./support/accessibility";
import { expect, test, type Page } from "./support/test";
import {
    forecastIssue,
    methodComparison,
    methodDate,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import {
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const labels = {
    en: {
        closest: "Closest to actual of recent forecasts",
        best: "Closest to actual of all forecasts",
        time: "Forecast time",
        data: "Forecast data:",
        download: "Download CSV",
        comparisonDownload: "Download daily CSV",
        forecastFile: "-closest-to-actual-of-recent-forecasts-generation.csv",
        bestFile: "-closest-to-actual-of-all-forecasts-generation.csv",
        comparisonFile: "-automatic-comparison.csv",
        comparison: "Comparison",
    },
    tr: {
        closest: "Son tahminlerden gerçeğe en yakın",
        best: "Tüm tahminlerden gerçeğe en yakın",
        time: "Tahmin saati",
        data: "Tahmin verisi:",
        download: "CSV indir",
        comparisonDownload: "Günlük CSV indir",
        forecastFile: "-son-tahminlerden-gercege-en-yakin-uretim.csv",
        bestFile: "-tum-tahminlerden-gercege-en-yakin-uretim.csv",
        comparisonFile: "-otomatik-karsilastirma.csv",
        comparison: "Karşılaştırma",
    },
};

async function openWorkspace(
    page: Page,
    language: "en" | "tr",
    role: "admin" | "viewer",
) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
}

async function assertNoOverflow(page: Page) {
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
}

for (const language of ["en", "tr"] as const) {
    const words = labels[language];
    for (const [pattern, slots, compared] of [
        [
            "two mornings",
            ["2026-11-10T05:40:00Z", "2026-11-09T05:40:00Z"],
            false,
        ],
        ["only catch-up", ["2026-11-10T06:25:00Z"], false],
        [
            "older morning and catch-up",
            ["2026-11-10T06:25:00Z", "2026-11-09T05:40:00Z"],
            false,
        ],
        [
            "same morning and catch-up",
            ["2026-11-10T06:25:00Z", "2026-11-10T05:40:00Z"],
            true,
        ],
    ] as const) {
        test(`past forecasts show a comparison label only when they competed for ${pattern} in ${language}`, async ({
            page,
        }) => {
            await openWorkspace(page, language, "viewer");
            await page.route("**/plants/21/forecast/**", (route) => {
                const best =
                    new URL(route.request().url()).searchParams.get(
                        "selection_mode",
                    ) === "best";
                return route.fulfill({
                    json: {
                        ...publishedForecast(60),
                        selection: {
                            mode: best ? "best" : "auto",
                            rule:
                                best || compared
                                    ? "closest_to_production"
                                    : "latest",
                            forecast_id: 1,
                            options: slots.map((slot, index) => ({
                                forecast_id: index + 1,
                                fetched_at: slot,
                                slot_at: slot,
                            })),
                        },
                    },
                });
            });
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            const panel = page.locator("section.panel");
            await expect(
                panel.getByText(new RegExp(`^${words.data}`)),
            ).toBeVisible();
            await expect(
                panel.getByText(words.closest, { exact: true }),
            ).toHaveCount(compared ? 1 : 0);
            const select = page.getByLabel(words.time, { exact: true });
            if (slots.length === 1) {
                await expect(select).toHaveCount(0);
            } else {
                await expect(select).toBeVisible();
                if (pattern === "two mornings") {
                    const entries = select
                        .locator("option")
                        .filter({ hasText: "08:40" });
                    await expect(entries).toHaveCount(2);
                    const [first, second] = await entries.allTextContents();
                    expect(first).not.toBe(second);
                    await select.selectOption("best");
                    await expect(
                        panel.getByText(words.best, { exact: true }),
                    ).toBeVisible();
                }
            }
            await assertNoOverflow(page);
            if (pattern === "two mornings")
                expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
    for (const role of ["admin", "viewer"] as const) {
        for (const mode of [
            "auto",
            "best",
            "manual",
            "past-latest",
            "today",
        ] as const) {
            test(`the data line labels the ${mode} forecast for an ${role} in ${language}`, async ({
                page,
            }) => {
                await openWorkspace(page, language, role);
                const today = "2026-11-12";
                await page.route("**/plants/21/forecast/**", (route) => {
                    const query = new URL(route.request().url()).searchParams;
                    const date = query.get("date") ?? methodDate;
                    const selectionMode = query.has("forecast_id")
                        ? "manual"
                        : query.get("selection_mode") === "best"
                          ? "best"
                          : "auto";
                    return route.fulfill({
                        json: {
                            ...publishedForecast(60),
                            date,
                            selection: {
                                mode: selectionMode,
                                rule:
                                    selectionMode === "manual"
                                        ? null
                                        : mode === "past-latest" ||
                                            date === today
                                          ? "latest"
                                          : "closest_to_production",
                                forecast_id: 1,
                                options: [
                                    {
                                        forecast_id: 1,
                                        fetched_at: forecastIssue.issued_at,
                                        slot_at: forecastIssue.slot_at,
                                    },
                                    {
                                        forecast_id: 2,
                                        fetched_at: "2026-11-10T05:57:00Z",
                                        slot_at: "2026-11-10T05:50:00Z",
                                    },
                                ],
                            },
                        },
                    });
                });
                const date = mode === "today" ? today : methodDate;
                await page.goto(`${plantPath}/forecast/?date=${date}`);
                const panel = page.locator("section.panel");
                const select = page.getByLabel(words.time, { exact: true });
                if (mode === "manual" || mode === "best") {
                    const token =
                        mode === "manual"
                            ? "forecast_id=1"
                            : "selection_mode=best";
                    const response = page.waitForResponse((answer) =>
                        answer.url().includes(token),
                    );
                    await select.selectOption(mode === "manual" ? "1" : "best");
                    expect((await response).ok()).toBe(true);
                }
                await expect(
                    panel.getByText(new RegExp(`^${words.data}`)),
                ).toBeVisible();
                const tag = panel.getByText(
                    mode === "best" ? words.best : words.closest,
                    { exact: true },
                );
                if (mode === "auto" || mode === "best") {
                    await expect.soft(tag).toBeVisible();
                    expect(await tag.innerText()).toBe(
                        mode === "best" ? words.best : words.closest,
                    );
                    const file = page.waitForEvent("download");
                    await panel
                        .getByRole("button", { name: words.download })
                        .click();
                    expect((await file).suggestedFilename()).toMatch(
                        new RegExp(
                            `${mode === "best" ? words.bestFile : words.forecastFile}$`,
                        ),
                    );
                } else {
                    await expect(tag).toHaveCount(0);
                }
                await assertNoOverflow(page);
            });
        }
        for (const allClosest of [true, false]) {
            test(`Comparison with ${allClosest ? "only closest picks" : "mixed picks"} labels the file for an ${role} in ${language}`, async ({
                page,
            }) => {
                await openWorkspace(page, language, role);
                await page.route("**/plants/21/performance/**", (route) => {
                    const answer = methodComparison();
                    return route.fulfill({
                        json: allClosest
                            ? answer
                            : {
                                  ...answer,
                                  days: answer.days?.map((day) =>
                                      day.date === methodDate
                                          ? {
                                                ...day,
                                                rule: "latest",
                                            }
                                          : day,
                                  ),
                              },
                    });
                });
                await page.goto(`${plantPath}/production/?view=comparison`);
                const panel = page.locator("section").filter({
                    has: page.getByRole("heading", {
                        name: words.comparison,
                        exact: true,
                    }),
                });
                await expect(panel.locator(".stats").first()).toBeVisible();
                const tag = panel
                    .getByRole("heading", {
                        name: words.comparison,
                        exact: true,
                    })
                    .locator("..")
                    .getByText(words.closest, { exact: true });
                if (allClosest) {
                    await expect.soft(tag).toBeVisible();
                    expect(await tag.innerText()).toBe(words.closest);
                } else await expect(tag).toHaveCount(0);
                const file = page.waitForEvent("download");
                await panel
                    .getByRole("button", { name: words.comparisonDownload })
                    .click();
                expect((await file).suggestedFilename()).toMatch(
                    new RegExp(`${words.comparisonFile}$`),
                );
                await assertNoOverflow(page);
            });
        }
    }
}
