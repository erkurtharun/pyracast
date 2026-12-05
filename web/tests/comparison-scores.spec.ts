import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";

const comparison = `${plantPath}/production/?view=comparison`;
const labels = {
    en: {
        hourly: "Average hourly error",
        day: "Day total (MWh)",
        hours: "Hourly comparison (MWh)",
        daily: "Daily comparison",
        back: "Back to days",
        waiting: "Production values not in yet",
    },
    tr: {
        hourly: "Ortalama saatlik hata",
        day: "Gün toplamı (MWh)",
        hours: "Saatlik karşılaştırma (MWh)",
        daily: "Günlük karşılaştırma",
        back: "Günlere dön",
        waiting: "Üretim değerleri henüz gelmedi",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = labels[language];
    test(`shows the two daily measures with the hourly values in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                days: [data.days.at(-1)!],
            };
        });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByRole("heading", { name: copy.hourly, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: copy.day, exact: true }),
        ).toBeVisible();
        await expect(page.getByText(copy.hours, { exact: true })).toBeVisible();
    });

    test(`opens a loaded day and returns to its row in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 320, height: 740 });
        const requests = await mockHourlyComparison(page, language, "admin");
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(
            page.getByRole("heading", { name: copy.daily, exact: true }),
        ).toBeVisible();
        const button = page
            .getByRole("row")
            .filter({ hasText: language === "tr" ? "10 Kas" : "10 Nov" })
            .getByRole("button");
        const count = requests.length;
        await button.click();
        await expect(page).toHaveURL(/day=2026-11-10/);
        await expect(button).toHaveAttribute("aria-current", "true");
        await page.getByRole("button", { name: copy.back }).click();
        await expect(button).toBeFocused();
        expect(requests).toHaveLength(count);
        for (const width of [320, 390]) {
            await page.setViewportSize({ width, height: 740 });
            for (const font of [null, "Arial, Liberation Sans, sans-serif"]) {
                const style =
                    font &&
                    (await page.addStyleTag({
                        content: `* { font-family: ${font} !important; }`,
                    }));
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
                for (const table of await page.locator(".table-scroll").all()) {
                    expect(
                        await table.evaluate(
                            (element) =>
                                element.scrollWidth - element.clientWidth,
                        ),
                    ).toBe(0);
                }
                if (style) await style.evaluate((element) => element.remove());
            }
        }
    });

    test(`shows one notice when production is pending in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const current = data.days.at(-1)!;
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                matched_days: 0,
                matched_hours: 0,
                hourly_mae_mwh: null,
                daily_mae_mwh: null,
                days: [
                    {
                        ...current,
                        status: "missing",
                        reason: "production_not_in_yet" as never,
                        measured_energy_mwh: null,
                        error_mwh: null,
                        hours: [],
                    },
                ],
            };
        });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(page.getByText(copy.waiting, { exact: true })).toHaveCount(
            1,
        );
        await expect(
            page.getByRole("heading", { name: copy.day, exact: true }),
        ).toHaveCount(0);
    });
}
