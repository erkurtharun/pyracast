import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { missingPerformanceDay } from "./support/workspace";

const comparison = `${plantPath}/production/?view=comparison`;
const singleDay = `${comparison}&start=${methodDate}&end=${methodDate}`;
const plantPlan = {
    source: "epias_first_kgup" as const,
    measurement_basis_matches: true,
    forecast_calculated_at: "2026-11-12T08:00:00Z",
    forecast_configuration_assumed: true,
    matched_hours: 2,
    planned_hours: 2,
    planned_energy_mwh: 20,
    hours: [
        {
            start: `${methodDate}T03:00:00Z`,
            end: `${methodDate}T04:00:00Z`,
            planned_energy_mwh: 0,
            actual_energy_mwh: 2,
            forecast_energy_mwh: 0,
            provisional_production: false,
        },
        {
            start: `${methodDate}T04:00:00Z`,
            end: `${methodDate}T05:00:00Z`,
            planned_energy_mwh: 11,
            actual_energy_mwh: 8,
            forecast_energy_mwh: 9,
            provisional_production: false,
        },
    ],
};
const summary = {
    mode: "automatic",
    source: "epias_first_kgup",
    availability: "available",
    planned_hours: 2,
    matched_hours: 2,
    historical_assumed_days: 1,
    absolute_error_reduction_mwh: 2,
    plan_absolute_error_mwh: 5,
    forecast_absolute_error_mwh: 3,
} as const;

test("KGÜP adds its daylight hours without changing the selected Pyracast forecast", async ({
    page,
}) => {
    await page.setViewportSize({ width: 360, height: 800 });
    const requests = await mockHourlyComparison(
        page,
        "tr",
        "admin",
        (query) => {
            const data = hourlyComparison();
            const current = data.days.at(-1)!;
            const first = current.hours[0]!;
            const second = current.hours[1]!;
            const time = query.get("forecast_time");
            const forecast = time === "08:50" ? 18 : time === "16:00" ? 22 : 20;
            const reference =
                time === "08:50"
                    ? "2026-11-10T05:50:00Z"
                    : time === "16:00"
                      ? "2026-11-10T13:00:00Z"
                      : "2026-11-10T06:00:00Z";
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                requested_days: 1,
                matched_days: 1,
                matched_hours: 2,
                hourly_mae_mwh: (forecast - 7) / 2,
                forecast_times: ["08:50", "16:00"],
                days: [
                    {
                        ...current,
                        forecast_slot_at: reference,
                        provisional_production: false,
                        measured_energy_mwh: 17,
                        predicted_energy_mwh: forecast + 6,
                        error_mwh: forecast - 11,
                        plan_comparison: {
                            ...plantPlan,
                            forecast_calculated_at: time
                                ? plantPlan.forecast_calculated_at
                                : null,
                            forecast_configuration_assumed: time !== null,
                            matched_hours:
                                time === "16:00" ? 0 : plantPlan.matched_hours,
                        },
                        hours: [
                            {
                                ...first,
                                measured_energy_mwh: 8,
                                predicted_energy_mwh: forecast,
                                error_mwh: forecast - 8,
                            },
                            second,
                        ],
                    },
                ],
                plan_comparison:
                    time === "16:00"
                        ? {
                              ...summary,
                              matched_hours: 0,
                              absolute_error_reduction_mwh: null,
                              plan_absolute_error_mwh: null,
                              forecast_absolute_error_mwh: null,
                          }
                        : summary,
            };
        },
    );
    await page.goto(
        `${singleDay}&time=08%3A50&plan_source=company&plan_mode=historical`,
    );

    const time = page.getByRole("combobox", { name: "Tahmin saati" });
    const report = page.getByRole("article", {
        name: "Santral planıyla karşılaştırma",
    });
    const table = page.getByRole("table");
    const rows = table.locator("tbody tr");
    await expect(time).toHaveValue("08:50");
    await expect(table).toHaveCount(1);
    await expect(table.locator("caption")).toHaveText("11 Kasım 2026");
    await expect(
        page.getByText("Tahmin referansı", { exact: false }),
    ).toContainText("08:50");
    await expect(
        table.getByRole("columnheader", {
            name: "Santral planı (KGÜP), MWh",
            exact: true,
        }),
    ).toBeVisible();
    await expect(table.getByRole("columnheader")).toHaveText([
        "Saat",
        "Gerçekleşen (MWh)",
        "Pyracast (MWh)",
        "Santral planı (KGÜP)",
        "Tahmin − gerçekleşen (MWh)",
    ]);
    await expect(rows.getByRole("rowheader")).toHaveText([
        "06:00–07:00",
        "07:00–08:00",
        "08:00–09:00",
    ]);
    await expect(rows.nth(0).locator("td")).toHaveText([
        "2,00",
        /—/,
        "0,00",
        /—/,
    ]);
    await expect(rows.nth(1).locator("td")).toHaveText([
        "8,00",
        "18,00",
        "11,00",
        "+10,00",
    ]);
    await expect(rows.nth(2).locator("td").nth(2)).toContainText("Değer yok.");
    await expect(
        page.locator(".stat").filter({ hasText: "Santral planı (KGÜP)" }),
    ).toContainText("20,00");
    await expect(report).toContainText(
        "Pyracast ile sapma 2,00 MWh daha düşük",
    );
    await expect(report).toContainText(
        "Plandaki 2 gündüz saatinden 2 saat karşılaştırıldı.",
    );
    const replay = report.getByText(
        "1 günün tahmini arşivlenmiş hava tahminleriyle sonradan hesaplandı.",
    );
    const configuration = report.getByText(/kayıtlı en eski ayarları/);
    await expect(replay).toBeHidden();
    await expect(configuration).toBeHidden();
    const help = report.getByText("Nasıl hesaplanır?", { exact: true });
    await time.focus();
    await page.keyboard.press("Tab");
    await expect(
        page.getByRole("button", { name: "Excel indir" }),
    ).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(help).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(replay).toBeVisible();
    await expect(configuration).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(
        page
            .locator("summary")
            .getByText("Saatlik karşılaştırma", { exact: true }),
    ).toBeFocused();

    await table.evaluate((element) => {
        element.style.minWidth = "480px";
    });
    const scroll = page.getByRole("region", { name: "Saatlik karşılaştırma" });
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await page.keyboard.press("Tab");
    await expect(scroll).toBeFocused();
    await page.keyboard.press("ArrowRight");
    await expect
        .poll(() => scroll.evaluate((element) => element.scrollLeft))
        .toBeGreaterThan(0);
    await table.evaluate((element) => {
        element.style.removeProperty("min-width");
    });
    await expect(
        page.getByRole("combobox", {
            name: /Plan kaynağı|Pyracast tahmini/,
        }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: /planı yükle/i }),
    ).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(360);
    expect(await accessibilityViolations(page)).toEqual([]);

    await time.selectOption("");
    await expect(rows.nth(1).locator("td").nth(1)).toHaveText("20,00");
    await expect(replay).toHaveCount(0);
    await expect(configuration).toHaveCount(0);
    await expect(page).not.toHaveURL(/plan_source|plan_mode|[?&]time=/);
    await time.selectOption("16:00");
    await expect(rows.nth(1).locator("td").nth(1)).toHaveText("22,00");
    await expect(report.getByText("Pyracast mutlak sapması")).toHaveCount(0);
    await expect(replay).toHaveCount(0);
    await expect(configuration).toHaveCount(0);
    await expect(report).toContainText(
        "Plandaki 2 gündüz saatinden 0 saat karşılaştırıldı.",
    );
    expect(requests.map((request) => Object.fromEntries(request))).toEqual([
        {
            start_date: methodDate,
            end_date: methodDate,
            forecast_time: "08:50",
            plan_mode: "automatic",
        },
        {
            start_date: methodDate,
            end_date: methodDate,
            plan_mode: "automatic",
        },
        {
            start_date: methodDate,
            end_date: methodDate,
            forecast_time: "16:00",
            plan_mode: "automatic",
        },
    ]);
});

test("KGÜP describes only the replayed forecast in a mix of published and replayed days", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        return {
            ...data,
            days: data.days.map((day) =>
                day.date === "2026-11-09"
                    ? day
                    : {
                          ...day,
                          plan_comparison: {
                              ...plantPlan,
                              matched_hours: 1,
                              forecast_calculated_at:
                                  day.date === methodDate
                                      ? plantPlan.forecast_calculated_at
                                      : null,
                              forecast_issued_at:
                                  day.date === methodDate
                                      ? null
                                      : (day.issue?.issued_at ?? null),
                              forecast_configuration_assumed: false,
                          },
                      },
            ),
            plan_comparison: { ...summary, historical_assumed_days: 0 },
        };
    });
    await page.goto(comparison);
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    const replay = report.getByText(
        "The forecast for 1 day was calculated later using archived weather forecasts.",
    );
    await expect(replay).toBeHidden();
    await report.getByText("How is this calculated?").click();
    await expect(replay).toBeVisible();
    await expect(
        report.getByText(/earliest saved plant configuration/),
    ).toHaveCount(0);
});

test("unverified KGÜP values remain visible for a plan-only day without a deviation score", async ({
    page,
}) => {
    const data = hourlyComparison();
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...data,
        matched_days: 2,
        days: [
            ...data.days.slice(0, -1),
            {
                ...missingPerformanceDay(methodDate),
                plan_comparison: {
                    ...plantPlan,
                    measurement_basis_matches: false,
                    matched_hours: 0,
                },
            },
        ],
        plan_comparison: {
            ...summary,
            incompatible_plan_days: 1,
            matched_hours: 0,
            absolute_error_reduction_mwh: null,
            plan_absolute_error_mwh: null,
            forecast_absolute_error_mwh: null,
        },
    }));
    await page.goto(
        `${comparison}&start=2026-11-09&end=${methodDate}&day=${methodDate}`,
    );
    const report = page.getByRole("article", { name: "Plant plan comparison" });
    await expect(report).toContainText(
        "1 day was excluded from the deviation calculation",
    );
    await expect(report.getByText(/absolute deviation/)).toHaveCount(0);

    const daily = page.getByRole("table", { name: /9 Nov 2026/ });
    const row = daily.getByRole("row").filter({ hasText: "11 Nov 2026" });
    await expect(row.getByRole("cell").nth(2)).toHaveText("20.00");
    await expect(
        daily
            .getByRole("row")
            .filter({ hasText: "10 Nov 2026" })
            .getByRole("cell")
            .nth(2),
    ).toHaveAttribute("aria-label", "No value.");

    const hourly = page.getByRole("table", {
        name: "11 Nov 2026",
        exact: true,
    });
    await expect(hourly.locator("tbody tr")).toHaveCount(2);
    await expect(hourly.locator("tbody tr").first().locator("td")).toHaveText([
        "2.00",
        /—/,
        "0.00",
        /—/,
    ]);
    await page
        .getByRole("combobox", { name: "Day", exact: true })
        .selectOption("2026-11-10");
    await expect(page).toHaveURL(/day=2026-11-10/);
    await expect(
        page
            .getByRole("table", { name: /10 Nov 2026/ })
            .locator("tbody tr")
            .first()
            .locator("td")
            .nth(2),
    ).toContainText("No value.");
});

test("the comparison distinguishes an unmapped plant from a period without KGÜP", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", (query) => ({
        ...hourlyComparison(),
        plan_comparison: {
            ...summary,
            availability: query.has("start_date")
                ? "missing_plan"
                : "missing_mapping",
            planned_hours: 0,
            matched_hours: 0,
        },
    }));
    await page.goto(comparison);
    await expect(
        page.getByText(
            "The plant needs an EPİAŞ unit mapping to show its plan (KGÜP).",
        ),
    ).toBeVisible();
    await page
        .getByRole("combobox", { name: "Date range" })
        .selectOption("last_week");
    await expect(
        page.getByText("No plant plan (KGÜP) is available for these dates."),
    ).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: "Plant plan (KGÜP)" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("columnheader", { name: "Pyracast (MWh)" }).first(),
    ).toBeVisible();
});

test("a plant outside the KGÜP market keeps the normal forecast comparison", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        timezone: "Europe/Berlin",
        plan_comparison: {
            ...summary,
            availability: "not_applicable",
            planned_hours: 0,
            matched_hours: 0,
        },
    }));
    await page.goto(comparison);
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: "Pyracast (MWh)" }).first(),
    ).toBeVisible();
    await expect(page.getByRole("main")).not.toContainText(/EPİAŞ|KGÜP/);
});
