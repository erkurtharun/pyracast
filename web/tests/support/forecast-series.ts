import type { components } from "../../src/lib/schema";
import type { Page } from "@playwright/test";
import { answer, mockApi, region, sessionIdentity } from "./workspace";

export const forecastIssue = {
    version: "open-blend-v2",
    slot_at: "2026-11-10T06:00:00Z",
    issued_at: "2026-11-10T06:15:00Z",
} satisfies components["schemas"]["IssueOutput"];

export const methodDate = "2026-11-11";
export const plantPath = "/app/w/1/plants/11";

export function publishedForecast(resolution: 30 | 60) {
    const start = Date.parse("2026-11-11T06:00:00Z");
    const intervals = Array.from({ length: 60 / resolution }, (_, index) => ({
        start: new Date(start + index * resolution * 60_000).toISOString(),
        end: new Date(start + (index + 1) * resolution * 60_000).toISOString(),
        mean_power_mw: 12,
        energy_mwh: 12 * (resolution / 60),
    }));
    return answer("PlantForecastOutput", {
        date: methodDate,
        timezone: region.timezone,
        freshness: "fresh",
        source_kind: "forecast",
        issue: forecastIssue,
        selection: {
            mode: "auto",
            rule: "latest",
            forecast_id: 1,
            options: [
                {
                    forecast_id: 1,
                    fetched_at: forecastIssue.issued_at,
                    slot_at: forecastIssue.slot_at,
                },
            ],
        },
        result: {
            complete: true,
            energy_mwh: 12,
            resolution_minutes: resolution,
            intervals,
        },
    });
}

export async function mockPublishedForecast(page: Page, language: "en" | "tr") {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: publishedForecast(
                new URL(route.request().url()).searchParams.get(
                    "resolution_minutes",
                ) === "30"
                    ? 30
                    : 60,
            ),
        }),
    );
}

export function methodComparison() {
    return answer("PerformanceOutput", {
        data_source: "forecast",
        forecast_time: null,
        forecast_times: ["09:50", "08:50"],
        start_date: "2026-11-10",
        end_date: methodDate,
        matched_days: 2,
        requested_days: 2,
        relative_error: 0.1,
        daily_mae_mwh: 1,
        daily_bias_mwh: 1,
        days: [
            {
                date: "2026-11-10",
                status: "matched",
                measured_energy_mwh: 8,
                predicted_energy_mwh: 8,
                error_mwh: 0,
                forecast_id: 12,
                calibration_id: null,
                issue: null,
                rule: "closest_to_production",
                provisional_production: false,
            },
            {
                date: methodDate,
                status: "matched",
                measured_energy_mwh: 10,
                predicted_energy_mwh: 12,
                error_mwh: 2,
                forecast_id: null,
                calibration_id: null,
                issue: forecastIssue,
                rule: "closest_to_production",
                provisional_production: false,
            },
        ],
    });
}
