import { accessibilityViolations } from "./support/accessibility";
import { methodComparison, plantPath } from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const address = `${plantPath}/production/?view=comparison`;
const range = "&start=2026-11-10&end=2026-11-11";
const chosen = "&time=08%3A50";
const labels = {
    en: {
        time: "Forecast time",
        auto: "Automatic",
        start: "Start date",
        reason: "No forecast at the chosen time",
        download: "Download daily CSV",
        count: "Days compared",
        suffix: "comparison",
        mode: "automatic",
        closest: "Closest to actual of recent forecasts",
        show: "Show",
    },
    tr: {
        time: "Tahmin saati",
        auto: "Otomatik",
        start: "Başlangıç tarihi",
        reason: "Seçilen saatte tahmin yok",
        download: "Günlük CSV indir",
        count: "Karşılaştırılan günler",
        suffix: "karsilastirma",
        mode: "otomatik",
        closest: "Son tahminlerden gerçeğe en yakın",
        show: "Göster",
    },
};

for (const language of ["en", "tr"] as const) {
    for (const rangeKind of [
        "sole candidates",
        "mixed selection rules",
    ] as const) {
        test(`a range with one morning clock and ${rangeKind} shows scores without a time chooser or a closeness tag in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            await page.setViewportSize({ width: 390, height: 844 });
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            const account = await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.route("**/plants/21/performance/**", (route) => {
                const answer = methodComparison();
                return route.fulfill({
                    json: {
                        ...answer,
                        forecast_times: ["08:40"],
                        days: answer.days?.map((day, index) => ({
                            ...day,
                            rule:
                                rangeKind === "mixed selection rules" &&
                                index === 0
                                    ? "closest_to_production"
                                    : "latest",
                        })),
                    },
                });
            });
            await page.goto(address + range);
            await expect(page.getByRole("table")).toBeVisible();
            await expect(
                page.getByText(words.count, { exact: true }),
            ).toBeVisible();
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByText(words.closest, { exact: true }),
            ).toHaveCount(0);
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`comparison keeps a chosen update time for a ${role} in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            const params = () => new URL(page.url()).searchParams;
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
                    json: paged([
                        tenantRow({ id: 1, name: "Sunfield Energy", role }),
                    ]),
                }),
            );
            let offered = ["09:50", "08:50"];
            let refuse = false;
            const requests: URLSearchParams[] = [];
            await page.route("**/plants/21/performance/**", (route) => {
                const query = new URL(route.request().url()).searchParams;
                requests.push(query);
                const time = query.get("forecast_time");
                if (time && refuse)
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "invalid_request",
                            message:
                                "Check the highlighted values and try again.",
                            fields: {
                                forecast_time:
                                    "Choose one of this range's forecast times.",
                            },
                        },
                    });
                const answer = methodComparison();
                return route.fulfill({
                    json: {
                        ...answer,
                        forecast_times: offered,
                        forecast_time: time,
                        matched_days: time ? 1 : 2,
                        days: time
                            ? answer.days?.map((day, index) =>
                                  index === 0
                                      ? {
                                            ...day,
                                            status: "missing",
                                            reason: "no_forecast_at_time",
                                            predicted_energy_mwh: null,
                                            error_mwh: null,
                                            rule: null,
                                        }
                                      : {
                                            ...day,
                                            issue: {
                                                ...day.issue,
                                                slot_at: "2026-11-10T05:50:00Z",
                                            },
                                        },
                              )
                            : answer.days,
                    },
                });
            });
            await page.goto(address + range);
            const select = page.getByLabel(words.time);
            const download = page.getByRole("button", { name: words.download });
            const fileName = async () => {
                const file = page.waitForEvent("download");
                await download.click();
                return (await file).suggestedFilename();
            };
            await expect(select.locator("option")).toHaveText([
                words.auto,
                "09:50",
                "08:50",
            ]);
            expect(await fileName()).toContain(
                `-${words.mode}-${words.suffix}.csv`,
            );
            await page
                .getByLabel(words.start, { exact: true })
                .fill("2026-11-09");
            expect(params().get("start")).toBe("2026-11-10");
            await select.focus();
            let earlierRefusal;
            if (role === "viewer" && language === "en") {
                const pending = Promise.withResolvers<void>();
                await page.route(
                    "**/plants/21/performance/**",
                    async (route) => {
                        const query = new URL(route.request().url())
                            .searchParams;
                        if (query.get("forecast_time") !== "09:50")
                            return route.fallback();
                        await pending.promise;
                        return route.fulfill({
                            status: 400,
                            json: {
                                code: "invalid_request",
                                message:
                                    "Check the highlighted values and try again.",
                                fields: {
                                    forecast_time:
                                        "Choose one of this range's forecast times.",
                                },
                            },
                        });
                    },
                );
                const earlier = page.waitForRequest(
                    (request) =>
                        new URL(request.url()).searchParams.get(
                            "forecast_time",
                        ) === "09:50",
                );
                await select.selectOption("09:50");
                await earlier;
                earlierRefusal = pending;
            }
            await select.selectOption("08:50");
            await expect(select).toBeFocused();
            await expect.poll(() => params().get("time")).toBe("08:50");
            earlierRefusal?.resolve();
            await expect(
                page.getByRole("table").locator("tbody tr td").first(),
            ).toContainText("08:50");
            await expect(
                page.getByText(words.closest, { exact: true }),
            ).toHaveCount(0);
            expect(requests.at(-1)?.get("start_date")).toBe("2026-11-10");
            expect(requests.at(-1)?.get("forecast_time")).toBe("08:50");
            const count = page.getByText(words.count, { exact: true });
            expect((await count.boundingBox())!.y).toBeLessThan(
                (await download.boundingBox())!.y,
            );
            await page
                .getByText(/^(Days not compared|Karşılaştırılamayan günler)/)
                .click();
            await expect(
                page.getByRole("listitem").filter({ hasText: words.reason }),
            ).toBeVisible();
            expect(await fileName()).toContain(`-T0850-${words.suffix}.csv`);
            for (const width of [390, 320]) {
                await page.setViewportSize({ width, height: 844 });
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
            }
            if (role === "viewer" && language === "en") {
                expect(await accessibilityViolations(page)).toEqual([]);
            }
            offered = ["08:50"];
            await page.reload();
            await expect(select.locator("option")).toHaveText([
                words.auto,
                "08:50",
            ]);
            await expect(select).toHaveValue("08:50");
            expect(params().get("end")).toBe("2026-11-11");
            await select.focus();
            await select.press("Home");
            await expect(select).toHaveCount(0);
            await expect(
                page.getByRole("button", { name: words.show, exact: true }),
            ).toBeFocused();
            refuse = true;
            await page.goto(address + range + chosen);
            await expect.poll(() => params().has("time")).toBe(false);
            await expect(select).toHaveCount(0);
            await expect(download).toBeVisible();
        });
    }
}

test("invalid drafts stay in the form and a refused address restores the default range", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        requests.push(query);
        if (query.has("forecast_time"))
            return route.fulfill({
                status: 400,
                json: {
                    code: "invalid_request",
                    message: "Check the highlighted values and try again.",
                    fields: {
                        start_date: "Choose a date range of 1 to 90 days.",
                    },
                },
            });
        return route.fulfill({ json: methodComparison() });
    });
    await page.goto(address + "&date=2026-11-09" + range);
    const table = page.getByRole("table");
    await expect(table).toBeVisible();
    const displayed = await table.textContent();
    const initial = page.url();
    const start = page.getByLabel("Start date", { exact: true });
    const show = page.getByRole("button", { name: "Show", exact: true });
    for (const [invalid, last] of [
        ["2026-08-13", "2026-11-11"],
        ["2025-11-10", "2025-11-11"],
    ] as const) {
        await page.getByLabel("End date", { exact: true }).fill(last);
        await start.fill(invalid);
        await show.click();
        expect(
            await start.evaluate(
                (input: HTMLInputElement) => input.validity.rangeUnderflow,
            ),
        ).toBe(true);
        expect(page.url()).toBe(initial);
        expect(await table.textContent()).toBe(displayed);
        expect(requests).toHaveLength(1);
        expect(requests[0]?.has("date")).toBe(false);
    }
    await page.goto(
        address + "&date=2026-11-09&start=2026-08-13&end=2026-11-11" + chosen,
    );
    await expect(page).toHaveURL(/\?date=2026-11-09&view=comparison$/);
    await expect(start).toHaveValue("2026-10-13");
    await expect(table).toBeVisible();
    expect(requests.at(-1)?.toString()).toBe("");
});

for (const returnToRefused of [false, true]) {
    test(
        returnToRefused
            ? "a refusal clears the displayed time after navigation returns to it"
            : "a late refusal leaves the newer pending comparison time in the address",
        async ({ page }) => {
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            await mockApi(page);
            const earlierRead = Promise.withResolvers<void>();
            const releaseRefusal = Promise.withResolvers<void>();
            const newerNavigation = Promise.withResolvers<void>();
            const releaseNavigation = Promise.withResolvers<void>();
            const unexpected: string[] = [];
            let refusalShown = false;
            const message = "Choose one of this range's forecast times.";
            await page.route(
                (url) =>
                    url.pathname.endsWith("/production/") &&
                    url.searchParams.has("_rsc"),
                async (route) => {
                    const url = new URL(route.request().url());
                    if (url.searchParams.get("time") === "08:50") {
                        newerNavigation.resolve();
                        await releaseNavigation.promise;
                    } else if (
                        !(returnToRefused && refusalShown) &&
                        !url.searchParams.has("time")
                    ) {
                        unexpected.push(url.search);
                        await releaseNavigation.promise;
                    }
                    return route.fallback();
                },
            );
            await page.route("**/plants/21/performance/**", async (route) => {
                const time = new URL(route.request().url()).searchParams.get(
                    "forecast_time",
                );
                if (time === "09:50") {
                    earlierRead.resolve();
                    await releaseRefusal.promise;
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "invalid_request",
                            message,
                            fields: { forecast_time: message },
                        },
                    });
                }
                return route.fulfill({
                    json: {
                        ...methodComparison(),
                        forecast_times: ["09:50", "08:50"],
                        forecast_time: time,
                    },
                });
            });
            await page.goto(address + range);
            const time = page.getByLabel("Forecast time", { exact: true });
            try {
                await time.selectOption("09:50");
                await earlierRead.promise;
                await time.selectOption("08:50");
                await newerNavigation.promise;
                await expect(
                    page.getByRole("navigation", { name: "Plant sections" }),
                ).toHaveAttribute("aria-busy", "true");
                await expect(page).toHaveURL(/time=09%3A50$/);
                releaseRefusal.resolve();
                await expect(
                    page.getByRole("alert").filter({ hasText: message }),
                ).toBeVisible();
                if (returnToRefused) {
                    refusalShown = true;
                    await expect(page).toHaveURL(/time=09%3A50$/);
                    await time.selectOption("09:50");
                }
            } finally {
                releaseRefusal.resolve();
                releaseNavigation.resolve();
            }
            await expect(page).toHaveURL(
                returnToRefused ? /&end=2026-11-11$/ : /time=08%3A50$/,
            );
            await expect(time).toHaveValue(returnToRefused ? "" : "08:50");
            await expect(page.getByRole("table")).toBeVisible();
            expect(unexpected).toEqual([]);
        },
    );
}
