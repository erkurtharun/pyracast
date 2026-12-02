import { test, expect, type Page } from "./support/test";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import schema from "../openapi.json";

type Schedule = components["schemas"]["CollectionScheduleOutput"];
type Region = components["schemas"]["RegionOutput"];
type Language = "en" | "tr";

const navigation = {
    en: {
        date: "Forecast date",
        settings: "Settings",
        data: "Forecast update times",
    },
    tr: {
        date: "Tahmin tarihi",
        settings: "Ayarlar",
        data: "Tahmin güncelleme saatleri",
    },
};

function schedule(overrides: Partial<Schedule>): Schedule {
    return {
        enabled: true,
        times: ["16:00"],
        timezone: region.timezone,
        effective_from: "2026-01-01T00:00:00Z",
        last_success_at: "2026-01-01T13:05:00Z",
        next_collection_at: "2026-01-01T21:00:00Z",
        state: "collecting",
        inactive_reason: null,
        max_forecast_times: 9,
        ...overrides,
    };
}

async function openCollection(
    page: Page,
    language: Language,
    data: Schedule,
    status: Region["status"] = "approved",
    role: "admin" | "viewer" = "admin",
) {
    const account = await mockApi(page);
    if (role === "viewer")
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
    await page.route(
        (url) => url.pathname === "/api/tenants/1/sites/",
        (route) =>
            route.fulfill({
                json: answer(
                    "PaginatedSiteOutputList",
                    paged([{ ...region, status, plant, reminder: null }]),
                ),
            }),
    );
    if (language === "tr") {
        account.current = accountWith({ language_preference: "tr" });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: answer("SessionOutput", {
                    ...sessionIdentity(account.current),
                    language: "tr",
                }),
            }),
        );
    }
    await page.route("**/collection-schedule/", (route) =>
        route.fulfill({ json: answer("CollectionScheduleOutput", data) }),
    );
    await page.goto("/app/");
    const labels = navigation[language];
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(page.getByLabel(labels.date)).toBeVisible();
    await page
        .getByRole("button", { name: labels.settings, exact: true })
        .click();
    await page.getByRole("button", { name: labels.data }).click();
    return page.getByRole("region", {
        name: language === "tr" ? "Güncelleme durumu" : "Update status",
    });
}

const collecting = {
    en: {
        state: "Updating automatically",
        next: "Next planned update",
        time: "2 Jan 2026, 00:00",
        absent: [
            "Forecast data requests today (UTC)",
            "Recent update jobs",
            "Update details",
            /is updated daily at/,
            /· 1 attempt/,
        ],
    },
    tr: {
        state: "Otomatik güncelleniyor",
        next: "Planlanan sonraki güncelleme",
        time: "2 Ocak 2026, 00:00",
        absent: [
            "Bugünkü tahmin verisi istekleri (UTC)",
            "Son güncelleme işleri",
            "Güncelleme ayrıntıları",
            /her gün .* saatinde güncellenir/,
            /· 1 deneme/,
        ],
    },
};

test("changing a time while approval is pending keeps automatic updates enabled", async ({
    page,
}) => {
    const data = schedule({
        state: "waiting_for_approval",
        inactive_reason: "not_approved",
        next_collection_at: null,
    });
    await openCollection(page, "en", data, "pending");
    await expect(
        page.getByRole("checkbox", { name: "Update forecasts automatically" }),
    ).toBeChecked();
    const submitted = page.waitForRequest(
        (request) =>
            request.url().endsWith("/collection-schedule/") &&
            request.method() === "PUT",
    );
    await page.getByLabel("Update time 1", { exact: true }).fill("08:50");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    expect((await submitted).postDataJSON()).toEqual({
        enabled: true,
        times: ["08:50"],
    });
});

for (const language of ["en", "tr"] as const)
    test(`a collecting plant shows its state and next planned update without request counts, job log or daily satellite line (${language})`, async ({
        page,
    }) => {
        const status = await openCollection(page, language, schedule({}));
        const names = collecting[language];

        await expect(
            status.getByText(names.state, { exact: true }),
        ).toBeVisible();
        await expect(status.getByText(names.next).locator("..")).toContainText(
            names.time,
        );
        await expect(status.getByRole("status")).toHaveCount(0);
        for (const text of names.absent)
            await expect(page.getByText(text)).toHaveCount(0);
    });

const lastUpdate = {
    en: {
        label: "Last update",
        time: "1 Jan 2026, 12:05",
        forecastData: "Forecast data",
    },
    tr: {
        label: "Son güncelleme",
        time: "1 Ocak 2026, 12:05",
        forecastData: "Tahmin verisi",
    },
};

const stateLabels: Record<Schedule["state"], string> = {
    collecting: "Updating automatically",
    waiting_for_approval: "Waiting for approval by Pyracast",
    paused: "Not updating",
};

for (const value of schema.components.schemas.CollectionStateEnum.enum) {
    const state = value as Schedule["state"];
    test(`the ${state} update status shows both update times on a phone`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const status = await openCollection(
            page,
            "en",
            schedule({
                state,
                last_success_at: "2026-01-01T09:05:00Z",
                next_collection_at:
                    state === "collecting" ? "2026-01-01T21:00:00Z" : null,
            }),
            state === "waiting_for_approval" ? "pending" : "approved",
        );

        await expect(
            status.getByText(stateLabels[state], { exact: true }),
        ).toBeVisible();
        await expect(
            status
                .getByText(lastUpdate.en.label, { exact: true })
                .locator(".."),
        ).toContainText(lastUpdate.en.time);
        await expect(
            status.getByText(collecting.en.next, { exact: true }).locator(".."),
        ).toContainText(
            state === "collecting" ? collecting.en.time : "Not planned",
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(390);
    });
}

for (const language of ["en", "tr"] as const)
    test(`the schedule shows the last update time returned by the server (${language})`, async ({
        page,
    }) => {
        const status = await openCollection(
            page,
            language,
            schedule({ last_success_at: "2026-01-01T09:05:00Z" }),
        );
        const names = lastUpdate[language];

        await expect(
            status.getByText(names.label, { exact: true }).locator(".."),
        ).toContainText(names.time);
        await expect(
            status.getByText(names.forecastData, { exact: true }),
        ).toHaveCount(0);
    });

const inactive = [
    {
        language: "en",
        state: "paused",
        reason: "schedule_disabled",
        label: "Not updating",
        sentence: "Automatic forecast updates are turned off for this plant.",
        next: "Not planned",
    },
    {
        language: "tr",
        state: "paused",
        reason: "schedule_disabled",
        label: "Güncellenmiyor",
        sentence: "Bu santral için tahminlerin otomatik güncellenmesi kapalı.",
        next: "Planlanmadı",
    },
] as const;

for (const item of inactive)
    test(`an inactive reason is explained: ${item.reason} (${item.language})`, async ({
        page,
    }) => {
        const status = await openCollection(
            page,
            item.language,
            schedule({
                state: item.state,
                inactive_reason: item.reason,
                next_collection_at: null,
            }),
        );

        await expect(
            status.getByText(item.label, { exact: true }),
        ).toBeVisible();
        await expect(status.getByRole("status")).toHaveText(item.sentence);
        const next = status.getByText(collecting[item.language].next);
        await expect(next.locator("..")).toContainText(item.next);
    });

const notStarted = {
    en: {
        state: "Not updating",
        next: "Not planned",
        sentence: "Pyracast has not started forecasts for this plant yet.",
    },
    tr: {
        state: "Güncellenmiyor",
        next: "Planlanmadı",
        sentence: "Pyracast bu santral için tahminleri henüz başlatmadı.",
    },
};

for (const language of ["en", "tr"] as const)
    for (const role of ["admin", "viewer"] as const)
        test(`an approved plant explains that forecasts have yet to start (${language}, ${role})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            const status = await openCollection(
                page,
                language,
                schedule({
                    state: "paused",
                    inactive_reason: "not_started",
                    next_collection_at: null,
                }),
                "approved",
                role,
            );
            const labels = notStarted[language];
            await expect(
                status.getByText(labels.state, { exact: true }),
            ).toBeVisible();
            await expect(
                status.getByText(labels.next, { exact: true }),
            ).toBeVisible();
            await expect(status.getByRole("status")).toHaveText(
                labels.sentence,
            );
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(390);
        });

const plantStates = [
    {
        status: "pending",
        state: "waiting_for_approval",
        reason: "not_approved",
        label: "Waiting for approval by Pyracast",
        sentence: "Waiting for approval by Pyracast.",
        resubmit: false,
    },
    {
        status: "suspended",
        state: "paused",
        reason: "not_approved",
        label: "Not updating",
        sentence:
            "Forecasts for this plant are stopped. Write to Pyracast: info@pyracast.app",
        resubmit: false,
    },
    {
        status: "rejected",
        state: "paused",
        reason: "not_approved",
        label: "Not updating",
        sentence: "Pyracast did not approve this plant.",
        resubmit: true,
    },
    {
        status: "approved",
        state: "paused",
        reason: "not_approved",
        label: "Not updating",
        sentence: "Forecasts start once Pyracast approves the plant.",
        resubmit: false,
    },
    {
        status: "approved",
        state: "collecting",
        reason: null,
        label: "Updating automatically",
        sentence: null,
        resubmit: false,
    },
] as const;

for (const item of plantStates)
    test(`one sentence says why collection is off: ${item.status} plant, ${item.state}`, async ({
        page,
    }) => {
        const status = await openCollection(
            page,
            "en",
            schedule({
                state: item.state,
                inactive_reason: item.reason,
                ...(item.state === "paused" && { next_collection_at: null }),
            }),
            item.status,
        );

        await expect(
            status.getByText(item.label, { exact: true }),
        ).toBeVisible();
        if (item.state === "paused")
            await expect(
                status.getByText("Not planned", { exact: true }),
            ).toBeVisible();
        const notices = page.locator(".notice");
        if (!item.sentence) {
            await expect(notices).toHaveCount(0);
            return;
        }
        await expect(notices).toHaveCount(1);
        await expect(
            notices.getByText(item.sentence, { exact: true }),
        ).toBeVisible();
        await expect(
            notices.getByRole("button", { name: "Send for approval again" }),
        ).toHaveCount(item.resubmit ? 1 : 0);
    });
