import { mockHourlyComparison, plantPath } from "./support/forecast-series";
import { expect, test } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";

const address = `${plantPath}/production/?view=comparison`;
const upload = (text: string) => ({
    name: "plan.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(text),
});

test("a Turkish admin imports a priced schedule using decimal commas and sees the receipt", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "admin");
    await page.setViewportSize({ width: 320, height: 760 });
    const calls: unknown[] = [];
    await page.route("**/production-plan/", async (route) => {
        calls.push(route.request().postDataJSON());
        await route.fulfill({
            json: { plans_recorded: 1, plans_enriched: 0, plans_unchanged: 0 },
        });
    });
    await page.goto(address);
    const trigger = page.getByRole("button", { name: "Santral planı yükle" });
    await trigger.click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    const template = await dialog
        .getByRole("link", { name: "CSV şablonunu indir" })
        .getAttribute("href");
    const header = decodeURIComponent(
        template!.slice(template!.indexOf(",") + 1),
    ).split("\r\n")[0];
    const file = dialog.getByLabel("Plan dosyası");
    await file.setInputFiles(
        upload(
            `${header}\r\n2026-11-11T11:00:00+03:00;2026-11-10T10:30:00+03:00;-1;;;;\r\n`,
        ),
    );
    await expect(dialog.getByRole("alert")).toContainText("2. satıra");
    await expect(
        dialog.getByRole("button", { name: "Yükle", exact: true }),
    ).toBeDisabled();
    await file.setInputFiles(
        upload(
            `${header}\r\n2026-11-11T11:00:00+03:00;2026-11-10T10:30:00+03:00;1,35;ABC;120,5;-20;TRY\r\n`,
        ),
    );
    await expect(dialog.getByText("1 gün · 1 saat")).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
    await dialog.getByRole("button", { name: "Yükle", exact: true }).click();
    await expect(dialog.getByRole("status")).toHaveText(
        "Santral planı kaydedildi.",
    );
    expect(calls).toEqual([
        {
            plans: [
                {
                    target_date: "2026-11-11",
                    decision_at: "2026-11-10T10:30:00+03:00",
                    source_version: "ABC",
                    measurement_basis: "net_export",
                    hours: [
                        {
                            starts_at: "2026-11-11T11:00:00+03:00",
                            energy_mwh: "1.35",
                            shortfall_cost_per_mwh: "120.5",
                            surplus_cost_per_mwh: "-20",
                            currency: "TRY",
                        },
                    ],
                },
            ],
        },
    ]);
    await dialog.getByRole("button", { name: "Kapat" }).click();
    await expect(trigger).toBeFocused();
});

test("a workspace viewer can compare plans without an import action", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer");
    await page.goto(address);
    await expect(
        page.getByRole("button", { name: "Download Excel" }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Import plant plan" }),
    ).toHaveCount(0);
});
