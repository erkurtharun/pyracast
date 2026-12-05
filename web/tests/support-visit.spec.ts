import enCore from "../messages/en/core.json";
import enForecast from "../messages/en/forecast.json";
import enShell from "../messages/en/shell.json";
import enWorkspace from "../messages/en/workspace.json";
import trCore from "../messages/tr/core.json";
import trForecast from "../messages/tr/forecast.json";
import trShell from "../messages/tr/shell.json";
import trWorkspace from "../messages/tr/workspace.json";
import { cadence } from "../src/lib/api/query";
import { hourlyComparison, publishedForecast } from "./support/forecast-series";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { withFont } from "./support/font";
import {
    focusWindow,
    readsApplied,
    sessionAnswer,
    tagObserver,
    trackReads,
} from "./support/session";
import type { Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    adminUser,
    mockApi,
    paged,
    plant,
    region,
    tenantRow,
} from "./support/workspace";

const workspace = "/app/w/7/";
const consoleWorkspace = "/admin/workspaces/7/";
const siteId = region.id;
const site = `${workspace}plants/${siteId}/`;
const portfolioName = "Support customer";
const plantName = "Customer solar array";
const support = {
    visit_id: 71,
    tenant_id: 7,
    workspace: portfolioName,
};

async function visitPage(
    page: Page,
    language: "en" | "tr" = "en",
    minutes = 32,
) {
    const account = accountWith(adminUser);
    await mockApi(page, { account: { current: account } });
    const now = await page.evaluate(() => Date.now());
    const opened = {
        ...support,
        ends_at: new Date(now + minutes * 60_000).toISOString(),
    };
    let current: typeof opened | null = opened;
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionAnswer(account, null),
                language,
                support: current,
            },
        }),
    );
    const requests: { path: string; headers: Record<string, string> }[] = [];
    page.on("request", (request) => {
        const path = new URL(request.url()).pathname;
        if (
            path.startsWith("/api/tenants/") ||
            path === "/api/tenants/" ||
            path === "/api/session/support/end/"
        ) {
            requests.push({ path, headers: request.headers() });
        }
    });
    await page.route("**/api/tenants/7/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    name: plantName,
                    plant: { ...plant, name: plantName },
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 3, name: "Own workspace", role: "viewer" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/3/sites/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.route("**/admin/workspaces/7/", (route) =>
        route.fulfill({
            contentType: "text/html",
            body: "<h1>Workspace console</h1>",
        }),
    );
    return {
        requests,
        replace() {
            current = { ...opened, visit_id: 72 };
        },
        withdraw() {
            current = null;
        },
        restore() {
            current = opened;
        },
        headers: account.tag,
    };
}

test.use({ timezoneId: "Europe/Istanbul" });

for (const [language, landmark, leave, stripText] of [
    [
        "en",
        "Support visit",
        "Leave",
        /View only\s*·\s*Ends\s+15:32\s*·\s*Leave/,
    ],
    [
        "tr",
        "Destek ziyareti",
        "Ayrıl",
        /Salt okunur\s*·\s*Bitiş\s+15:32\s*·\s*Ayrıl/,
    ],
] as const) {
    for (const width of [320, 390, 1280]) {
        test(`the ${language} support controls fit a ${width}px screen`, async ({
            page,
        }) => {
            const session = await visitPage(page, language);
            await page.setViewportSize({ width, height: 844 });
            await page.goto(workspace);
            const banner = page.getByRole("region", { name: landmark });
            const leaveButton = banner.getByRole("button", { name: leave });
            await expect(banner).toHaveText(stripText);
            await expect(banner).not.toContainText(portfolioName);
            await expect(
                page.getByText(portfolioName, { exact: true }),
            ).toBeVisible();
            await expect(
                page.getByText(plantName, { exact: true }).first(),
            ).toBeVisible();
            await leaveButton.focus();
            await expect(leaveButton).toBeFocused();
            await expect(leaveButton).toHaveCSS("outline-style", "solid");
            await expect(leaveButton).toHaveCSS("border-top-width", "0px");
            await withFont(page, "Verdana", async () => {
                const bounds = await leaveButton.boundingBox();
                expect(bounds?.width).toBeGreaterThanOrEqual(44);
                expect(bounds?.height).toBeGreaterThanOrEqual(44);
                const screen = await banner.evaluate((element) => ({
                    scroll: document.documentElement.scrollWidth,
                    width: document.documentElement.clientWidth,
                    line: element.getBoundingClientRect().height,
                }));
                expect(screen.scroll).toBe(screen.width);
                expect(screen.line).toBeLessThanOrEqual(
                    (bounds?.height ?? 0) + 12,
                );
            });
            expect(await accessibilityViolations(page)).toEqual([]);
            await banner.evaluate(() => {
                const largerText = new CSSStyleSheet();
                largerText.replaceSync(
                    ".support-strip { font-size: 200%; } .support-strip > button { font-size: inherit; }",
                );
                document.adoptedStyleSheets = [
                    ...document.adoptedStyleSheets,
                    largerText,
                ];
            });
            await expect(leaveButton).toBeInViewport();
            expect(
                await banner.evaluate(
                    (element) => element.scrollWidth <= element.clientWidth,
                ),
            ).toBe(true);
            expect(session.requests).not.toContainEqual(
                expect.objectContaining({ path: "/api/tenants/" }),
            );
            expect(session.requests.length).toBeGreaterThan(0);
            for (const request of session.requests) {
                expect(request.headers["x-support-visit"]).toBe(
                    String(support.visit_id),
                );
                expect(request.headers["x-session-tag"]).toBe(session.headers);
            }
            await expect(page.locator(".tenant-select")).toHaveCount(0);
            const { Dashboard, InstallApp } =
                language === "tr" ? trCore : enCore;
            for (const label of [
                Dashboard.members,
                Dashboard.inbox,
                Dashboard.accountSettings,
                InstallApp.install,
                Dashboard.addPlant,
                Dashboard.recycleBin,
                Dashboard.administration,
            ]) {
                await expect(
                    page.getByRole("button", { name: label, exact: true }),
                ).toHaveCount(0);
                await expect(
                    page.getByRole("link", { name: label, exact: true }),
                ).toHaveCount(0);
            }
        });
    }
}

test("closed workspace and plant addresses open a screen allowed during the visit", async ({
    page,
}) => {
    const session = await visitPage(page);
    for (const [from, to] of [
        [`${workspace}members/`, workspace],
        [`${workspace}inbox/`, workspace],
        [`${site}production/`, `${site}production/?view=comparison`],
        [`${site}outages/`, `${site}forecast/`],
        [`${site}settings/?view=reminders`, `${site}settings/`],
    ] as const) {
        await page.goto(from);
        await expect(page).toHaveURL(to);
    }
    await page.goto(`${site}settings/?view=location`);
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: /report|request|save/i }),
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: /csv|excel/i })).toHaveCount(
        0,
    );
    expect(
        session.requests.filter(({ path }) =>
            /\/(days|change-requests|location-change-requests|reminders|production)\/$/.test(
                path,
            ),
        ),
    ).toEqual([]);
});

test("leave hides figures before the response and returns to the workspace console", async ({
    page,
}) => {
    await visitPage(page);
    let respond: () => void = () => {};
    const blocked = new Promise<void>((resolve) => {
        respond = resolve;
    });
    await page.route("**/api/session/support/end/", async (route) => {
        await blocked;
        await route.fulfill({ status: 204 });
    });
    await page.goto(workspace);
    const request = page.waitForRequest("**/api/session/support/end/");
    await page.getByRole("button", { name: "Leave" }).click();
    expect((await request).headers()["x-support-visit"]).toBe(
        String(support.visit_id),
    );
    try {
        await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
    } finally {
        respond();
    }
    await expect(page).toHaveURL(consoleWorkspace);
});

test("a failed leave keeps the exit available and hides the workspace figures", async ({
    page,
}) => {
    await visitPage(page);
    await page.route("**/api/session/support/end/", (route) =>
        route.fulfill({
            status: 403,
            json: errorBody("permission_denied", "Permission denied."),
        }),
    );
    await page.goto(workspace);
    const leave = page.getByRole("button", { name: "Leave" });
    await leave.click();
    await expect(leave).toBeEnabled();
    await expect(page.getByText("Permission denied.")).toBeVisible();
    await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
});

for (const trigger of [
    "the deadline",
    "a different visit on focus",
    "an ended API answer",
] as const) {
    test(`${trigger} clears the workspace from the visit document`, async ({
        page,
    }) => {
        const session = await visitPage(page);
        if (trigger === "an ended API answer") {
            await page.route("**/api/tenants/7/sites/", (route) =>
                route.fulfill({
                    status: 403,
                    json: {
                        code: "support_ended",
                        message: "Support visit ended.",
                    },
                }),
            );
        }
        await page.goto(workspace);
        if (trigger !== "an ended API answer") {
            await expect(
                page.getByText(plantName, { exact: true }).first(),
            ).toBeVisible();
            if (trigger === "the deadline") {
                await page.clock.fastForward(32 * 60_000);
            } else {
                session.replace();
                await focusWindow(page);
            }
        }
        await expect(
            page.getByText("Support visit ended.", { exact: true }),
        ).toBeVisible();
        const back = page.getByRole("link", {
            name: enWorkspace.Support.console,
        });
        await expect(back).toHaveAttribute("href", consoleWorkspace);
        const bounds = await back.boundingBox();
        expect(bounds?.height).toBeGreaterThanOrEqual(44);
        expect(bounds?.width).toBeGreaterThanOrEqual(44);
        await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
        await expect(
            page.getByRole("region", { name: "Support visit" }),
        ).toHaveCount(0);
    });
}

test("a visit that ended on focus stays ended when the same visit returns", async ({
    page,
}) => {
    const session = await visitPage(page);
    await trackReads(page, "/api/session/");
    await page.goto(workspace);
    await expect(
        page.getByText(plantName, { exact: true }).first(),
    ).toBeVisible();
    session.withdraw();
    await focusWindow(page);
    const ended = page.getByText(enWorkspace.Support.ended, { exact: true });
    await expect(ended).toBeVisible();
    const tenantReads = session.requests.length;
    session.restore();
    const restored = page.waitForResponse("**/api/session/");
    await focusWindow(page);
    await restored;
    await readsApplied(page, "/api/session/");
    await page.evaluate(
        () =>
            new Promise<void>((resolve) =>
                requestAnimationFrame(() =>
                    requestAnimationFrame(() => resolve()),
                ),
            ),
    );
    await expect(ended).toBeVisible();
    await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toHaveCount(0);
    expect(session.requests.slice(tenantReads)).toEqual([]);
});

const portfolioPath = "/api/tenants/7/sites/";

function portfolioQueries(page: Page) {
    const queries: string[] = [];
    page.on("request", (request) => {
        const url = new URL(request.url());
        if (url.pathname === portfolioPath) queries.push(url.search);
    });
    return queries;
}

async function endOnFocus(
    page: Page,
    session: Awaited<ReturnType<typeof visitPage>>,
) {
    session.withdraw();
    await focusWindow(page);
    await expect(
        page.getByText(enWorkspace.Support.ended, { exact: true }),
    ).toBeVisible();
}

test("a portfolio page answered after the visit ended does not lead to the next page", async ({
    page,
}) => {
    const session = await visitPage(page);
    await trackReads(page, portfolioPath);
    const queries = portfolioQueries(page);
    let arrive = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    let release = () => {};
    const released = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route(`**${portfolioPath}**`, async (route) => {
        if (new URL(route.request().url()).search) {
            await route.fulfill({ json: paged([]) });
            return;
        }
        arrive();
        await released;
        await route.fulfill({
            json: {
                ...paged([{ ...region, plant, reminder: null }]),
                count: 2,
                next: `${portfolioPath}?page=2`,
            },
        });
    });
    await page.goto(workspace);
    await arrived;
    await endOnFocus(page, session);
    release();
    await readsApplied(page, portfolioPath);
    expect(queries).toEqual([""]);
});

test("a retry pending after a busy answer is not sent once the visit ended", async ({
    page,
}) => {
    const session = await visitPage(page);
    await trackReads(page, portfolioPath);
    const queries = portfolioQueries(page);
    await page.route(`**${portfolioPath}`, async (route) => {
        await pauseClock(page);
        await route.fulfill({
            status: 429,
            json: errorBody("session_busy", "Busy.", { retry_after: 2 }),
        });
    });
    const busy = page.waitForResponse(`**${portfolioPath}`);
    await page.goto(workspace);
    await busy;
    await readsApplied(page, portfolioPath);
    await endOnFocus(page, session);
    await page.clock.fastForward(2_000);
    await readsApplied(page, portfolioPath);
    expect(queries).toEqual([""]);
});

// A paused clock fires a retry timer only when the test advances it, however slow the runner is.
async function pauseClock(page: Page) {
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1_000));
}

// Another tab observes a different session: the visit's screens unmount while the confirming
// session read stays unanswered.
async function hideScreens(page: Page) {
    const observe = await tagObserver(page);
    let reach = () => {};
    const reached = new Promise<void>((resolve) => {
        reach = resolve;
    });
    await page.route("**/api/session/", () => reach());
    await observe("tag-of-another-tab");
    await reached;
    await expect(
        page.getByRole("region", { name: enWorkspace.Support.label }),
    ).toHaveCount(0);
}

for (const [passing, pass] of [
    ["the deadline passes", (page: Page) => page.clock.fastForward(61_000)],
    [
        "the clock passes the deadline before its timer runs",
        async (page: Page) =>
            page.clock.setSystemTime(
                await page.evaluate(() => Date.now() + 61_000),
            ),
    ],
] as const) {
    test(`a portfolio page answered after ${passing} with the screens hidden does not lead to the next page`, async ({
        page,
    }) => {
        // The page's fetch times out 95 s after it was sent, so the visit is shorter than that.
        const session = await visitPage(page, "en", 1);
        await trackReads(page, portfolioPath);
        const queries = portfolioQueries(page);
        let arrive = () => {};
        const arrived = new Promise<void>((resolve) => {
            arrive = resolve;
        });
        let release = () => {};
        const released = new Promise<void>((resolve) => {
            release = resolve;
        });
        await page.route(`**${portfolioPath}**`, async (route) => {
            if (new URL(route.request().url()).search) {
                await route.fulfill({ json: paged([]) });
                return;
            }
            arrive();
            await released;
            await route.fulfill({
                json: {
                    ...paged([{ ...region, plant, reminder: null }]),
                    count: 2,
                    next: `${portfolioPath}?page=2`,
                },
            });
        });
        await page.goto(workspace);
        await arrived;
        await expect(
            page.getByRole("region", { name: enWorkspace.Support.label }),
        ).toBeVisible();
        await hideScreens(page);
        await pass(page);
        release();
        await readsApplied(page, portfolioPath);
        expect(queries).toEqual([""]);
        expect(session.requests.map(({ path }) => path)).toEqual([
            portfolioPath,
        ]);
    });
}

test("a retry pending after a busy answer is not sent once an ended answer arrived with the screens hidden", async ({
    page,
}) => {
    const session = await visitPage(page);
    const forecastPath = `/api/tenants/7/regions/${siteId}/plants/${plant.id}/forecast/`;
    await trackReads(page, portfolioPath);
    await trackReads(page, forecastPath);
    let holdForecast = false;
    let arrive = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    let release = () => {};
    const released = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route(`**${forecastPath}**`, async (route) => {
        if (!holdForecast) return route.fallback();
        arrive();
        await released;
        return route.fulfill({
            status: 403,
            json: errorBody("support_ended", "Support visit ended."),
        });
    });
    let portfolioReads = 0;
    await page.route(`**${portfolioPath}`, (route) => {
        portfolioReads += 1;
        return route.fulfill(
            portfolioReads === 1
                ? {
                      json: paged([
                          {
                              ...region,
                              name: plantName,
                              plant: { ...plant, name: plantName },
                              reminder: null,
                          },
                      ]),
                  }
                : {
                      status: 429,
                      json: errorBody("session_busy", "Busy.", {
                          retry_after: 2,
                      }),
                  },
        );
    });
    await page.goto(`${site}forecast/`);
    await expect(page.getByRole("heading", { name: plantName })).toBeVisible();
    await readsApplied(page, forecastPath);
    await pauseClock(page);
    // The forecast polls every 30 s and the plant list every 120 s; the held forecast poll times
    // out 95 s after it was sent, long after the busy retry is due.
    await page.clock.fastForward(60_000);
    await readsApplied(page, forecastPath);
    holdForecast = true;
    await page.clock.fastForward(30_000);
    await arrived;
    const busy = page.waitForResponse(
        (response) =>
            new URL(response.url()).pathname === portfolioPath &&
            response.status() === 429,
    );
    await page.clock.fastForward(cadence.background - 90_000);
    await busy;
    await readsApplied(page, portfolioPath);
    const sent = session.requests.length;
    await hideScreens(page);
    release();
    await readsApplied(page, forecastPath);
    await page.clock.fastForward(2_000);
    await readsApplied(page, portfolioPath);
    expect(portfolioReads).toBe(2);
    expect(session.requests.slice(sent)).toEqual([]);
});

const leavePath = "/api/session/support/end/";

function answerBusy(route: Route) {
    return route.fulfill({
        status: 429,
        json: errorBody("session_busy", "Busy.", { retry_after: 2 }),
    });
}

test("a retry pending after a busy answer is not sent after Leave before the console loads", async ({
    page,
}) => {
    const session = await visitPage(page);
    await trackReads(page, portfolioPath);
    const queries = portfolioQueries(page);
    await page.route(`**${portfolioPath}`, async (route) => {
        await pauseClock(page);
        await answerBusy(route);
    });
    await page.route(`**${leavePath}`, (route) =>
        route.fulfill({ status: 204 }),
    );
    // A console load answered without content leaves the visit document running; the page clock
    // cannot be advanced while a navigation is still pending.
    await page.route(`**${consoleWorkspace}`, (route) =>
        route.fulfill({ status: 204 }),
    );
    const busy = page.waitForResponse(`**${portfolioPath}`);
    await page.goto(workspace);
    await busy;
    await readsApplied(page, portfolioPath);
    const left = page.waitForResponse(`**${leavePath}`);
    const held = page.waitForResponse(`**${consoleWorkspace}`);
    await page.getByRole("button", { name: "Leave" }).click();
    expect((await left).status()).toBe(204);
    await held;
    await page.clock.fastForward(2_000);
    await readsApplied(page, portfolioPath);
    await expect(page).toHaveURL(workspace);
    expect(queries).toEqual([""]);
    expect(session.requests.map(({ path }) => path)).toEqual([
        portfolioPath,
        leavePath,
    ]);
});

test("after a failed Leave the visit shows no figure, sends no workspace request and can still be left", async ({
    page,
}) => {
    const session = await visitPage(page);
    await trackReads(page, portfolioPath);
    await trackReads(page, "/api/session/");
    const queries = portfolioQueries(page);
    let portfolioReads = 0;
    await page.route(`**${portfolioPath}`, (route) => {
        portfolioReads += 1;
        if (portfolioReads > 1) return answerBusy(route);
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    name: plantName,
                    plant: { ...plant, name: plantName },
                    reminder: null,
                },
            ]),
        });
    });
    let leaves = 0;
    await page.route(`**${leavePath}`, (route) => {
        leaves += 1;
        return route.fulfill(
            leaves === 1
                ? {
                      status: 403,
                      json: errorBody(
                          "permission_denied",
                          "Permission denied.",
                      ),
                  }
                : { status: 204 },
        );
    });
    await page.goto(workspace);
    await expect(
        page.getByText(plantName, { exact: true }).first(),
    ).toBeVisible();
    await pauseClock(page);
    const busy = page.waitForResponse(
        (response) =>
            new URL(response.url()).pathname === portfolioPath &&
            response.status() === 429,
    );
    await page.clock.fastForward(cadence.live);
    await busy;
    await readsApplied(page, portfolioPath);
    const leave = page.getByRole("button", { name: "Leave" });
    await leave.click();
    await expect(page.getByText("Permission denied.")).toBeVisible();
    await page.clock.fastForward(2_000);
    await readsApplied(page, portfolioPath);
    await focusWindow(page);
    await readsApplied(page, "/api/session/");
    await expect(
        page.getByRole("region", { name: enWorkspace.Support.label }),
    ).toBeVisible();
    await expect(leave).toBeEnabled();
    await expect(page.getByText("Permission denied.")).toBeVisible();
    await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
    expect(queries).toEqual(["", ""]);
    await leave.click();
    await expect(page).toHaveURL(consoleWorkspace);
    expect(session.requests.map(({ path }) => path)).toEqual([
        portfolioPath,
        portfolioPath,
        leavePath,
        leavePath,
    ]);
});

// Counts the answers of workspace requests the query cache holds. The page exposes the query client
// only through React's fibers, which the session screens also have while the visit's are unmounted.
function tenantAnswersCached() {
    type Query = { queryKey: readonly unknown[]; state: { data: unknown } };
    type Fiber = {
        memoizedProps?: {
            client?: { getQueryCache?: () => { getAll: () => Query[] } };
        };
        return: Fiber | null;
    };
    for (const element of document.body.querySelectorAll("*")) {
        const key = Object.keys(element).find((name) =>
            name.startsWith("__reactFiber$"),
        );
        let fiber = (key ? Reflect.get(element, key) : null) as Fiber | null;
        while (fiber && !fiber.memoizedProps?.client?.getQueryCache)
            fiber = fiber.return;
        const cache = fiber?.memoizedProps?.client?.getQueryCache?.();
        if (cache)
            return cache
                .getAll()
                .filter(
                    ({ queryKey, state }) =>
                        state.data !== undefined &&
                        queryKey.some(
                            (part) =>
                                typeof part === "string" &&
                                part.startsWith("/api/tenants/"),
                        ),
                ).length;
    }
    return undefined;
}

test("the deadline clears the cached workspace answers while the screens are hidden", async ({
    page,
}) => {
    // A visit shorter than the confirming read's 95 s fetch timeout keeps that read held.
    await visitPage(page, "en", 1);
    await page.goto(workspace);
    await expect(
        page.getByText(plantName, { exact: true }).first(),
    ).toBeVisible();
    await hideScreens(page);
    expect(await page.evaluate(tenantAnswersCached)).toBeGreaterThan(0);
    await page.clock.fastForward(61_000);
    await expect.poll(() => page.evaluate(tenantAnswersCached)).toBe(0);
});

test("an ended answer clears the cached workspace answers while the screens are hidden", async ({
    page,
}) => {
    await visitPage(page);
    await trackReads(page, portfolioPath);
    let hold = false;
    let arrive = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    let release = () => {};
    const released = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route(`**${portfolioPath}`, async (route) => {
        if (!hold) return route.fallback();
        arrive();
        await released;
        return route.fulfill({
            status: 403,
            json: errorBody("support_ended", "Support visit ended."),
        });
    });
    await page.goto(workspace);
    await expect(
        page.getByText(plantName, { exact: true }).first(),
    ).toBeVisible();
    await readsApplied(page, portfolioPath);
    await pauseClock(page);
    hold = true;
    await page.clock.fastForward(cadence.live);
    await arrived;
    await hideScreens(page);
    expect(await page.evaluate(tenantAnswersCached)).toBeGreaterThan(0);
    const ended = page.waitForResponse(`**${portfolioPath}`);
    release();
    await ended;
    await readsApplied(page, portfolioPath);
    await expect.poll(() => page.evaluate(tenantAnswersCached)).toBe(0);
});

test("a visit keeps no workspace data on the device and belongs to its own tab", async ({
    page,
}) => {
    await visitPage(page);
    await page.addInitScript(() =>
        localStorage.setItem("pyracast.workspace", "3"),
    );
    await page.goto(workspace);
    await expect(
        page.getByText(plantName, { exact: true }).first(),
    ).toBeVisible();
    const storage = await page.evaluate(async () => {
        const keys = JSON.stringify({ ...localStorage, ...sessionStorage });
        const names = await indexedDB.databases();
        const saved = names.find(({ name }) => name === "pyracast-saved");
        let figures = "";
        if (saved) {
            const db = await new Promise<IDBDatabase>((resolve, reject) => {
                const request = indexedDB.open("pyracast-saved");
                request.onsuccess = () => resolve(request.result);
                request.onerror = () =>
                    reject(
                        request.error ??
                            new Error(
                                "Could not open the saved figures database.",
                            ),
                    );
            });
            try {
                const stores = Array.from(db.objectStoreNames);
                const tx = db.transaction(stores);
                figures = JSON.stringify(
                    await Promise.all(
                        stores.map(
                            (name) =>
                                new Promise((resolve, reject) => {
                                    const request = tx
                                        .objectStore(name)
                                        .getAll();
                                    request.onsuccess = () =>
                                        resolve(request.result);
                                    request.onerror = () =>
                                        reject(
                                            request.error ??
                                                new Error(
                                                    "Could not read the saved figures.",
                                                ),
                                        );
                                }),
                        ),
                    ),
                );
            } finally {
                db.close();
            }
        }
        return {
            keys,
            figures,
            chosen: localStorage.getItem("pyracast.workspace"),
        };
    });
    expect(storage.chosen).toBe("3");
    for (const value of [
        portfolioName,
        plantName,
        '"tenant":7',
        '"visit_id":71',
    ]) {
        expect(storage.keys + storage.figures).not.toContain(value);
    }
    const member = await page.context().newPage();
    await visitPage(member);
    await member.goto("/app/w/3/");
    await expect(
        member.getByRole("banner").getByText("Own workspace", { exact: true }),
    ).toBeVisible();
    await expect(
        member.getByRole("region", { name: "Support visit" }),
    ).toHaveCount(0);

    await page.evaluate(() =>
        window.dispatchEvent(
            new PageTransitionEvent("pagehide", { persisted: true }),
        ),
    );
    await expect(page.getByText(plantName, { exact: true })).toBeHidden();
});

test("the address without a trailing slash opens the visit portfolio", async ({
    page,
}) => {
    await visitPage(page);
    await page.goto(workspace.slice(0, -1));
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    await expect(page).toHaveURL(workspace);
});

test("a workspace whose number only begins with the visited one's opens without the visit", async ({
    page,
}) => {
    await visitPage(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({
                    id: 70,
                    name: "Neighbour workspace",
                    role: "viewer",
                }),
            ]),
        }),
    );
    await page.route("**/api/tenants/70/sites/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.goto("/app/w/70/");
    await expect(
        page
            .getByRole("banner")
            .getByText("Neighbour workspace", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toHaveCount(0);
});

test("a lost Leave answer shows the connection message and keeps the exit available", async ({
    page,
}) => {
    await visitPage(page);
    await page.route("**/api/session/support/end/", (route) =>
        route.abort("failed"),
    );
    await page.goto(workspace);
    const leave = page.getByRole("button", { name: "Leave" });
    await leave.click();
    await expect(
        page.getByText(enShell.Errors.network, { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText(enShell.Errors.unconfirmed, { exact: true }),
    ).toHaveCount(0);
    await expect(leave).toBeEnabled();
    await expect(page.getByText(plantName, { exact: true })).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    const translations =
        language === "tr"
            ? { ...trForecast, ...trWorkspace, ...trShell }
            : { ...enForecast, ...enWorkspace, ...enShell };
    const {
        PlantWorkspace: tabs,
        Forecast,
        ForecastPerformance,
        RegionSettings,
        Outages,
        RecycleBin,
        Support,
    } = translations;
    const forbidden = [
        tabs.outages,
        tabs.downloadPlantCSV,
        tabs.saveConfiguration,
        tabs.emailReminders,
        Forecast.download_csv,
        ForecastPerformance.download_excel,
        Outages.reportOutage,
        RecycleBin.deletePlant,
        RegionSettings.requestLocationChange,
        RegionSettings.submitLocationRequest,
        translations.ProductionHistory.save,
        translations.ChangeRequests.proposeOutage,
    ];

    async function readOnlyTabs(page: Page, active: string) {
        const sections = page.getByRole("navigation", {
            name: tabs.plantSections,
        });
        await expect(sections.getByRole("button")).toHaveText([
            tabs.forecast,
            tabs.comparison,
            tabs.settings,
        ]);
        await expect(
            sections.getByRole("button", { name: active, exact: true }),
        ).toHaveAttribute("aria-current", "page");
        await expect(
            page.getByRole("navigation", { name: tabs.productionViews }),
        ).toHaveCount(0);
        for (const label of forbidden) {
            await expect(
                page.getByRole("button", { name: label, exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByRole("link", { name: label, exact: true }),
            ).toHaveCount(0);
        }
    }

    test(`the populated ${language} plant screens show only visit controls`, async ({
        page,
    }) => {
        await visitPage(page, language);
        const forecast = publishedForecast(60);
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    ...forecast,
                    outage_scenario: {
                        status: "unknown_impact",
                        result: {
                            ...forecast.result,
                            quality_flags: ["outage_configuration_changed"],
                        },
                        incidents: [{ available_dc_mw: 3 }],
                    },
                },
            }),
        );
        const comparison = hourlyComparison();
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({
                json: {
                    ...comparison,
                    plan_comparison: {
                        mode: "automatic",
                        source: "company",
                        availability: "available",
                        financial_scenario: {
                            status: "available",
                            currency: "TRY",
                            matched_hours: 12,
                            priced_hours: 12,
                            plan_cost: "432.00",
                            pyracast_cost: "123.00",
                            savings: "309.00",
                        },
                    },
                },
            }),
        );

        await page.goto(`${site}forecast/?date=2026-11-11`);
        await expect(
            page.getByRole("heading", { name: Forecast.electrical_generation }),
        ).toBeVisible();
        await expect(
            page.getByText(
                Forecast.outage_impact_is_unknown_for_some_intervals,
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                Forecast.update_remaining_capacity_in_outages_after_this,
            ),
        ).toHaveCount(0);
        await readOnlyTabs(page, tabs.forecast);

        await page
            .getByRole("button", { name: tabs.comparison, exact: true })
            .click();
        await expect(
            page.getByRole("heading", {
                name: ForecastPerformance.daily_values,
                exact: true,
            }),
        ).toBeVisible();
        await expect(page).toHaveTitle(
            `${tabs.comparison} · ${plantName} | Pyracast`,
        );
        await readOnlyTabs(page, tabs.comparison);

        await page
            .getByRole("button", { name: tabs.settings, exact: true })
            .click();
        const settings = page.getByRole("navigation", {
            name: tabs.plantSettings,
        });
        await expect(settings.getByRole("button")).toHaveText([
            tabs.technicalDetails,
            tabs.location,
        ]);
        await expect(
            page.getByText(translations.PlantConfiguration.dcCapacityLabel, {
                exact: true,
            }),
        ).toBeVisible();
        await readOnlyTabs(page, tabs.settings);
        await settings.getByRole("button", { name: tabs.location }).click();
        await expect(settings.getByRole("button")).toHaveText([
            tabs.technicalDetails,
            tabs.location,
        ]);
        await readOnlyTabs(page, tabs.settings);
    });

    test(`a denied forecast keeps the visit and the plant screen in ${language}`, async ({
        page,
    }) => {
        await visitPage(page, language);
        const message =
            language === "tr"
                ? "Bu işlem için yetkiniz yok."
                : "You do not have permission for this action.";
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                status: 403,
                json: errorBody("permission_denied", message),
            }),
        );
        await page.goto(`${site}forecast/`);
        await expect(
            page.getByRole("region", { name: Support.label }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: plantName }),
        ).toBeVisible();
        await expect(page.getByText(message, { exact: false })).toBeVisible();
        await expect(
            page.getByText(Support.ended, { exact: true }),
        ).toHaveCount(0);
        await readOnlyTabs(page, tabs.forecast);
    });
}
