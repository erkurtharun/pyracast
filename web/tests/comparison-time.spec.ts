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
        download: "Download CSV",
        count: "Days compared",
        suffix: "comparison",
        mode: "automatic",
    },
    tr: {
        time: "Tahmin saati",
        auto: "Otomatik",
        start: "Başlangıç tarihi",
        reason: "Seçilen saatte tahmin yok",
        download: "CSV indir",
        count: "Karşılaştırılan günler",
        suffix: "karsilastirma",
        mode: "otomatik",
    },
};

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
                                            rule: null,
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
            await select.selectOption("");
            await expect(select).toHaveCount(0);
            refuse = true;
            await page.goto(address + range + chosen);
            await expect.poll(() => params().has("time")).toBe(false);
            await expect(select).toHaveCount(0);
            await expect(download).toBeVisible();
        });
    }
}
