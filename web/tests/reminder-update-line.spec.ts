import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    accountWith,
    paged,
    region,
    reminderApi,
    sessionIdentity,
    tenantRow,
    type ReminderOptions,
} from "./support/workspace";

const previous = "Forecast from the previous day's 16:00 update";
const next = "Forecast from the 08:50 update";
const none = "No forecast updates scheduled";
const linkText = "Edit update times";
const noLines = /^(Forecast from|No forecast updates scheduled)/;
const sendTime = (page: Page, index = 1) =>
    page.getByLabel(`Send time ${index}`, { exact: true });
const editTimes = (page: Page) => page.getByRole("link", { name: linkText });
const setting = `/app/w/1/plants/${region.id}/settings/`;

function collectionAnswer(times: string[]) {
    return {
        enabled: true,
        times,
        timezone: region.timezone,
        effective_from: "2026-11-01T00:00:00Z",
        last_success_at: null,
        next_collection_at: null,
        state: "collecting",
        inactive_reason: null,
        max_forecast_times: 9,
    };
}

async function open(
    page: Page,
    options: ReminderOptions,
    role: "admin" | "viewer" = "admin",
    language: "en" | "tr" = "en",
) {
    const { account } = await reminderApi(page, {
        enabled: true,
        ...options,
        viewer: () => role === "viewer",
    });
    account.current = accountWith({ language_preference: language });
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
    await page.goto(`${setting}?view=reminders`);
}

test("the administrator sees a forecast below each time on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, {
        times: ["09:00", "10:00", "08:00", "07:00"],
        forecastUpdates: { times: ["08:50", "09:50"], editable: true },
    });
    const line = page.getByText(next, { exact: true });
    const input = sendTime(page);
    const remove = page.getByRole("button", { name: "Remove send time 1" });
    await expect(line).toBeVisible();
    await expect(input).toHaveAccessibleDescription(next);
    await expect(
        page.getByText("Forecast from the 09:50 update", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Forecast from the previous day's 09:50 update", {
            exact: true,
        }),
    ).toHaveCount(2);
    await expect(editTimes(page)).toHaveCount(1);
    await expect(sendTime(page, 3)).toHaveAccessibleDescription(
        "Forecast from the previous day's 09:50 update",
    );
    await expect(sendTime(page, 3)).toHaveValue("08:00");
    const firstGap = page
        .locator(".reminder-send-time")
        .filter({ has: sendTime(page, 3) });
    const gapLink = firstGap.getByRole("link", { name: linkText });
    await expect(gapLink).toBeVisible();
    const gapLineBox = (await firstGap
        .getByText("Forecast from the previous day's 09:50 update", {
            exact: true,
        })
        .boundingBox())!;
    const gapLinkBox = (await gapLink.boundingBox())!;
    const followingInputBox = (await sendTime(page, 4).boundingBox())!;
    expect(gapLinkBox.y).toBeGreaterThanOrEqual(
        gapLineBox.y + gapLineBox.height,
    );
    expect(gapLinkBox.y + gapLinkBox.height).toBeLessThanOrEqual(
        followingInputBox.y,
    );
    const inputBox = (await input.boundingBox())!;
    const removeBox = (await remove.boundingBox())!;
    const lineBox = (await line.boundingBox())!;
    expect(removeBox.x).toBeGreaterThanOrEqual(inputBox.x + inputBox.width);
    expect(removeBox.y).toBeLessThan(inputBox.y + inputBox.height);
    expect(lineBox.y).toBeGreaterThanOrEqual(inputBox.y + inputBox.height);
    expect(
        (await editTimes(page).boundingBox())!.height,
    ).toBeGreaterThanOrEqual(44);
    expect(await accessibilityViolations(page)).toEqual([]);
    for (const width of [390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(width);
    }
});

test("keyboard focus on the edit link clears the forecast line on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, { times: ["09:00", "10:00"] });
    const link = editTimes(page);
    await page.getByRole("button", { name: "Remove send time 1" }).focus();
    await page.keyboard.press("Tab");
    await expect(link).toBeFocused();
    const ring = await link.evaluate((element) => {
        const style = getComputedStyle(element);
        const width = Number.parseFloat(style.outlineWidth);
        return {
            style: style.outlineStyle,
            width,
            top:
                element.getBoundingClientRect().top -
                width -
                Number.parseFloat(style.outlineOffset),
        };
    });
    const lineBottom = await page
        .getByText(previous, { exact: true })
        .first()
        .evaluate((element) => element.getBoundingClientRect().bottom);
    expect(ring.style).toBe("solid");
    expect(ring.width).toBeGreaterThan(0);
    expect(ring.top).toBeGreaterThanOrEqual(lineBottom);
});

test("a workspace member sees the Turkish forecast lines without an edit link", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(
        page,
        {
            times: ["09:00", "08:00"],
            forecastUpdates: { times: ["09:00"], editable: true },
        },
        "viewer",
        "tr",
    );
    await expect(
        page.getByText("09:00 güncellemesindeki tahmin", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Önceki günün 09:00 güncellemesindeki tahmin", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Güncelleme saatlerini düzenle" }),
    ).toHaveCount(0);
});

for (const editable of [true, false]) {
    test(`unscheduled update times show a gap ${editable ? "with" : "without"} a way to edit`, async ({
        page,
    }) => {
        await open(page, {
            times: ["09:00", "10:00"],
            forecastUpdates: { times: [], editable },
        });
        await expect(page.getByText(none, { exact: true })).toHaveCount(2);
        await expect(editTimes(page)).toHaveCount(editable ? 1 : 0);
    });
}

test("email off and an empty send time hide forecast lines", async ({
    page,
}) => {
    await open(page, { enabled: false, times: ["09:00"] });
    const enabled = page.getByLabel("Send forecast email for this plant");
    await expect(enabled).not.toBeChecked();
    await expect(page.getByText(noLines)).toHaveCount(0);
    await enabled.check();
    await expect(sendTime(page)).toHaveAccessibleDescription(previous);
    await page.getByRole("button", { name: "Add time", exact: true }).click();
    await expect(sendTime(page, 2)).toHaveValue("");
    await expect(sendTime(page, 2)).not.toHaveAttribute("aria-describedby");
    await expect(page.getByText(previous, { exact: true })).toHaveCount(1);
    await sendTime(page).fill("16:00");
    await expect(sendTime(page)).toHaveAccessibleDescription(
        "Forecast from the 16:00 update",
    );
    await expect(editTimes(page)).toHaveCount(0);
    await enabled.uncheck();
    await expect(page.getByText(noLines)).toHaveCount(0);
    await expect(editTimes(page)).toHaveCount(0);
});

test("settings without a currently approved binding show no forecast line", async ({
    page,
}) => {
    await open(page, { times: ["09:00"], forecastUpdates: null });
    await expect(sendTime(page)).toHaveValue("09:00");
    await expect(sendTime(page)).not.toHaveAttribute("aria-describedby");
    await expect(page.getByText(noLines)).toHaveCount(0);
    await expect(editTimes(page)).toHaveCount(0);
});

test("the email form becomes inert while the edit link opens update times", async ({
    page,
}) => {
    await open(page, { times: ["09:00"] });
    await page.route("**/collection-schedule/", (route) =>
        route.fulfill({ json: collectionAnswer(["16:00"]) }),
    );
    const input = sendTime(page);
    const settings = page.locator("fieldset").filter({
        has: page.locator("section").filter({ has: input }),
    });
    await expect(input).toBeEnabled();
    await expect(editTimes(page)).toHaveAttribute(
        "href",
        `${setting}?view=collection`,
    );
    const requested = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    await page.route(/\/settings\/\?view=collection(?:&|$)/, async (route) => {
        if (route.request().headers()["rsc"]) {
            requested.resolve();
            await release.promise;
        }
        await route.continue();
    });
    try {
        await editTimes(page).click();
        await requested.promise;
        await expect(settings).toHaveAttribute("inert", "");
        await expect(input).toBeDisabled();
    } finally {
        release.resolve();
    }
    await expect(page).toHaveURL(/\?view=collection$/);
    await expect(
        page.getByLabel("Update time 1", { exact: true }),
    ).toBeVisible();
});

test("the edit link opens update times and the saved update is shown on return", async ({
    page,
}) => {
    const forecastUpdates = { times: ["16:00"], editable: true };
    await open(page, { times: ["09:00"], forecastUpdates });
    await page.route("**/collection-schedule/", async (route) => {
        if (route.request().method() === "PUT") {
            forecastUpdates.times = ["08:50"];
            expect(route.request().postDataJSON()).toEqual({
                enabled: true,
                times: forecastUpdates.times,
            });
        }
        await route.fulfill({ json: collectionAnswer(forecastUpdates.times) });
    });
    await expect(page.getByText(previous, { exact: true })).toBeVisible();
    await editTimes(page).click();
    await expect(page).toHaveURL(/\?view=collection$/);
    await page.getByLabel("Update time 1", { exact: true }).fill("08:50");
    const refreshed = page.waitForResponse(
        (response) =>
            response.url().endsWith("/collection-schedule/") &&
            response.request().method() === "GET",
    );
    const save = page.getByRole("button", { name: "Save", exact: true });
    await save.click();
    const response = await refreshed;
    expect(response.ok()).toBe(true);
    expect(await response.json()).toMatchObject({ times: ["08:50"] });
    await expect(save).toBeEnabled();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await expect(sendTime(page)).toHaveAccessibleDescription(next);
    await expect(editTimes(page)).toHaveCount(0);
});

test("the edit link guards unsaved send times and keeps the draft when staying", async ({
    page,
}) => {
    await open(page, {
        times: ["09:00"],
        forecastUpdates: { times: ["08:50", "09:50"], editable: true },
    });
    await expect(sendTime(page)).toHaveAccessibleDescription(next);
    await sendTime(page).fill("08:00");
    await expect(sendTime(page)).toHaveAccessibleDescription(
        "Forecast from the previous day's 09:50 update",
    );
    const stay = page.waitForEvent("dialog").then(async (dialog) => {
        expect(dialog.type()).toBe("beforeunload");
        await dialog.dismiss();
    });
    await editTimes(page).click();
    await stay;
    await expect(page).toHaveURL(/\?view=reminders$/);
    await expect(sendTime(page)).toHaveValue("08:00");
    await expect(sendTime(page)).toHaveAccessibleDescription(
        "Forecast from the previous day's 09:50 update",
    );
    const leave = page.waitForEvent("dialog").then(async (dialog) => {
        expect(dialog.type()).toBe("beforeunload");
        await dialog.accept();
    });
    await editTimes(page).click();
    await leave;
    await expect(page).toHaveURL(/\?view=collection$/);
});
