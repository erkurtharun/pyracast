import enCore from "../messages/en/core.json";
import enForecast from "../messages/en/forecast.json";
import enShell from "../messages/en/shell.json";
import enWorkspace from "../messages/en/workspace.json";
import trCore from "../messages/tr/core.json";
import trForecast from "../messages/tr/forecast.json";
import trShell from "../messages/tr/shell.json";
import trWorkspace from "../messages/tr/workspace.json";
import workspaceAnswers from "../../tests/support/workspace_answers.json";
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
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import type { BrowserContext, Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    adminUser,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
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

type Switch = (
    editing: boolean,
) => { status: number; json?: unknown } | undefined;

const visitRow = {
    id: 7,
    name: portfolioName,
    role: "admin" as const,
    pending_review_count: 0,
    unread_outcome_count: 0,
    support_changed_at: null,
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
        editing: false,
    };
    let current: typeof opened | null = opened;
    const switches: boolean[] = [];
    let answerSwitch: Switch = () => undefined;
    const sessionBody = () => ({
        ...sessionAnswer(account, null),
        language,
        support: current,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: sessionBody() }),
    );
    await page.route("**/api/session/support/editing/", async (route) => {
        const editing = (route.request().postDataJSON() as { editing: boolean })
            .editing;
        switches.push(editing);
        const answer = answerSwitch(editing);
        if (answer) {
            await route.fulfill(answer);
            return;
        }
        if (current) current = { ...current, editing };
        await route.fulfill({ json: sessionBody() });
    });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged([visitRow]) }),
    );
    const requests: {
        path: string;
        method: string;
        headers: Record<string, string>;
    }[] = [];
    page.on("request", (request) => {
        const path = new URL(request.url()).pathname;
        if (
            path.startsWith("/api/tenants/") ||
            path === "/api/tenants/" ||
            path === "/api/session/support/end/"
        ) {
            requests.push({
                path,
                method: request.method(),
                headers: request.headers(),
            });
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
    await page.route("**/admin/workspaces/7/", (route) =>
        route.fulfill({
            contentType: "text/html",
            body: "<h1>Workspace console</h1>",
        }),
    );
    return {
        requests,
        switches,
        answerSwitchWith(answer: Switch) {
            answerSwitch = answer;
        },
        setEditing(editing: boolean) {
            if (current) current = { ...current, editing };
        },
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

for (const [language, landmark, leave, editing, stripText] of [
    [
        "en",
        "Support visit",
        "Leave",
        "Editing",
        /^Support visit\s*Ends\s+15:32\s*Editing\s*Leave$/,
    ],
    [
        "tr",
        "Destek ziyareti",
        "Ayrıl",
        "Düzenleme",
        /^Destek ziyareti\s*Bitiş\s+15:32\s*Düzenleme\s*Ayrıl$/,
    ],
] as const) {
    for (const width of [320, 390, 1280]) {
        test(`the ${language} support strip with its editing switch fits a ${width}px screen`, async ({
            page,
        }) => {
            const session = await visitPage(page, language);
            await page.setViewportSize({ width, height: 844 });
            await page.goto(workspace);
            const banner = page.getByRole("region", { name: landmark });
            const leaveButton = banner.getByRole("button", { name: leave });
            const editingSwitch = banner.getByRole("switch", { name: editing });
            await expect(banner).toHaveText(stripText);
            await expect(editingSwitch).toHaveAttribute(
                "aria-checked",
                "false",
            );
            await expect(banner).not.toContainText(portfolioName);
            await expect(
                page.locator("main").getByText(portfolioName, { exact: true }),
            ).toBeVisible();
            await expect(
                page.getByText(plantName, { exact: true }).first(),
            ).toBeVisible();
            await leaveButton.focus();
            await expect(leaveButton).toBeFocused();
            await expect(leaveButton).toHaveCSS("outline-style", "solid");
            await expect(leaveButton).toHaveCSS("border-top-width", "0px");
            const { Dashboard, InstallApp } =
                language === "tr" ? trCore : enCore;
            const navigation = page.getByRole("navigation", {
                name: Dashboard.navigation,
            });
            await expect(navigation.getByRole("button")).toHaveText([
                new RegExp(`${Dashboard.overview}$`),
                Dashboard.members,
                Dashboard.inbox,
            ]);
            await expect(
                navigation.getByRole("button").first(),
            ).toHaveAttribute("aria-current", "page");
            await editingSwitch.focus();
            await expect(editingSwitch).toHaveCSS("outline-style", "solid");
            await withFont(page, "Verdana", async () => {
                const bounds = await leaveButton.boundingBox();
                expect(bounds?.width).toBeGreaterThanOrEqual(44);
                expect(bounds?.height).toBeGreaterThanOrEqual(44);
                const switchBounds = await editingSwitch.boundingBox();
                expect(switchBounds?.width).toBeGreaterThanOrEqual(44);
                expect(switchBounds?.height).toBeGreaterThanOrEqual(44);
                const screen = await banner.evaluate((element) => ({
                    scroll: document.documentElement.scrollWidth,
                    width: document.documentElement.clientWidth,
                    line: element.getBoundingClientRect().height,
                }));
                expect(screen.scroll).toBe(screen.width);
                expect(screen.line).toBeLessThanOrEqual(
                    2 * (bounds?.height ?? 0) + 12,
                );
                const targets = await navigation.getByRole("button").all();
                const boxes = await Promise.all(
                    targets.map((target) => target.boundingBox()),
                );
                for (const box of boxes) {
                    expect(box?.width).toBeGreaterThanOrEqual(44);
                    expect(box?.height).toBeGreaterThanOrEqual(44);
                }
            });
            expect(await accessibilityViolations(page)).toEqual([]);
            await banner.evaluate(() => {
                const largerText = new CSSStyleSheet();
                largerText.replaceSync(
                    "html { font-size: 200%; } .support-strip > button, nav button { font-size: inherit; }",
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
            expect(
                await navigation.evaluate(
                    () => document.documentElement.scrollWidth,
                ),
            ).toBe(width);
            expect(session.requests).toContainEqual(
                expect.objectContaining({ path: "/api/tenants/" }),
            );
            for (const request of session.requests) {
                expect(request.headers["x-support-visit"]).toBe(
                    String(support.visit_id),
                );
                expect(request.headers["x-session-tag"]).toBe(session.headers);
            }
            await expect(page.locator(".tenant-select")).toHaveCount(0);
            for (const label of [
                Dashboard.account,
                Dashboard.accountSettings,
                InstallApp.install,
                Dashboard.administration,
            ]) {
                await expect(
                    page.getByRole("button", { name: label, exact: true }),
                ).toHaveCount(0);
                await expect(
                    page.getByRole("link", { name: label, exact: true }),
                ).toHaveCount(0);
            }
            await expect(
                page.getByText(Dashboard.recycleBin, { exact: true }),
            ).toBeVisible();
        });
    }
}

const longAddress =
    "support-parity-forecast-operations-overnight-distribution@example.test";
const viewerAddress = "support-parity-viewer@example.test";
const defaultAddress = "support-parity-default@example.test";
const outageTitle = "West inverter isolation at breaker 781";
const locationNote = "Keep the coordinates on the approved connection record";

async function serveWorkspaceScreens(page: Page) {
    const snapshot = workspaceAnswers.admin;
    const [first, second] = snapshot.sites.results;
    if (!first || !second) throw new Error("The workspace needs two plants.");
    const email = {
        ...snapshot.email,
        addresses: {
            ...snapshot.email.addresses,
            members: [
                ...snapshot.email.addresses.members,
                {
                    address: defaultAddress,
                    kind: "member",
                    memberships: [19],
                    placement: "cc",
                    role: null,
                },
            ],
            workspace_recipients: [
                ...snapshot.email.addresses.workspace_recipients,
                defaultAddress,
            ],
        },
        recipient_count: snapshot.email.recipient_count + 1,
    };
    await page.route("**/api/tenants/7/**", async (route) => {
        const url = new URL(route.request().url());
        const rows = url.pathname.split("/").filter(Boolean);
        const last = rows.at(-1);
        const json =
            last === "sites"
                ? paged([
                      {
                          ...region,
                          name: plantName,
                          plant: { ...plant, name: plantName },
                          reminder: first.reminder,
                      },
                      {
                          ...region,
                          id: 12,
                          name: "Second plant",
                          plant: {
                              ...plant,
                              id: 22,
                              region_id: 12,
                              name: "Second plant",
                          },
                          reminder: second.reminder,
                      },
                  ])
                : last === "reminders" && rows[4] === "12"
                  ? snapshot.hidden_email
                  : last === "reminders"
                    ? email
                    : last === "members"
                      ? snapshot.members
                      : last === "invitations"
                        ? snapshot.invitations
                        : last === "regions" && rows.at(-2) === "trash"
                          ? snapshot.trash
                          : last === "production"
                            ? snapshot.production
                            : last === "production-source"
                              ? snapshot.source
                              : last === "outages"
                                ? {
                                      ...snapshot.outages,
                                      proposal_unavailable_reason:
                                          "pending_request_limit",
                                  }
                                : last === "outage-candidates"
                                  ? snapshot.candidates
                                  : last === "location-change-requests"
                                    ? snapshot.location
                                    : last === "change-requests"
                                      ? url.searchParams.get("scope") ===
                                        "history"
                                          ? snapshot.history
                                          : snapshot.pending
                                      : rows.at(-2) === "change-requests"
                                        ? {
                                              ...(last ===
                                              String(snapshot.decided.id)
                                                  ? snapshot.decided
                                                  : snapshot.proposal),
                                              unread: true,
                                          }
                                        : undefined;
        if (json === undefined || route.request().method() !== "GET")
            await route.fallback();
        else await route.fulfill({ json });
    });
}

test("an invitation read can fail while the member list remains visible in a visit", async ({
    page,
}) => {
    await visitPage(page);
    await serveWorkspaceScreens(page);
    await page.route("**/api/tenants/7/invitations/", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody("busy", "Invitations are temporarily unavailable."),
        }),
    );
    await page.goto(`${workspace}members/`);
    await expect(page).toHaveURL(`${workspace}members/`);
    await expect(page.getByText(viewerAddress, { exact: true })).toBeVisible();
    await expect(
        page.getByText("Invitations are temporarily unavailable.", {
            exact: true,
        }),
    ).toBeVisible();
});

async function expectAccessibleScreen(page: Page, screen: string) {
    const violations = await accessibilityViolations(page);
    expect
        .soft(
            violations.map(({ id, nodes }) => ({
                id,
                targets: nodes.map(({ target }) => target),
            })),
            screen,
        )
        .toEqual([]);
}

async function servePlantFigures(page: Page) {
    const forecast = publishedForecast(60);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({ json: forecast }),
    );
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({ json: hourlyComparison() }),
    );
}

async function administratorPage(page: Page, language: "en" | "tr") {
    const account = { current: firstAccount };
    await mockApi(page, { account });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionAnswer(firstAccount, null), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged([visitRow]) }),
    );
    await serveWorkspaceScreens(page);
    await servePlantFigures(page);
}

type ParityScreen = {
    name: string;
    path: string;
    ready: (language: "en" | "tr") => string | RegExp;
};

const parityScreens: ParityScreen[] = [
    { name: "Plants", path: workspace, ready: () => plantName },
    {
        name: "Forecast",
        path: `${site}forecast/?date=2026-11-11`,
        ready: (language) =>
            (language === "en" ? enForecast : trForecast).Forecast
                .electrical_generation,
    },
    {
        name: "Comparison",
        path: `${site}production/?view=comparison`,
        ready: (language) =>
            (language === "en" ? enForecast : trForecast).ForecastPerformance
                .daily_values,
    },
    {
        name: "Production",
        path: `${site}production/?date=2026-11-09`,
        ready: (language) => (language === "tr" ? /7,25/ : /7\.25/),
    },
    { name: "Outages", path: `${site}outages/`, ready: () => outageTitle },
    {
        name: "Technical details",
        path: `${site}settings/`,
        ready: (language) =>
            (language === "en" ? enWorkspace : trWorkspace).PlantConfiguration
                .inverterCapacityLabel,
    },
    {
        name: "Location",
        path: `${site}settings/?view=location`,
        ready: (language) => (language === "tr" ? /36,9°/ : /36\.9°/),
    },
    {
        name: "Forecast email",
        path: `${site}settings/?view=reminders`,
        ready: () => longAddress,
    },
    {
        name: "Members",
        path: `${workspace}members/`,
        ready: () => viewerAddress,
    },
    {
        name: "Inbox",
        path: `${workspace}inbox/`,
        ready: (language) =>
            (language === "en" ? enWorkspace : trWorkspace).ChangeRequests
                .details,
    },
    {
        name: "Request details",
        path: `${workspace}inbox/?request=1`,
        ready: () => "Verified meter reading",
    },
    {
        name: "Recycle bin",
        path: `${workspace}trash/`,
        ready: () => "Retired site",
    },
];

async function openScreen(
    page: Page,
    screen: ParityScreen,
    language: "en" | "tr",
) {
    await page.goto(screen.path);
    await expect(
        page.locator("main").getByText(screen.ready(language)).first(),
    ).toBeVisible();
}

async function administratorView(
    context: BrowserContext,
    language: "en" | "tr",
    read: (page: Page) => Promise<string | string[]>,
) {
    const administrator = await context.newPage();
    await administrator.setViewportSize({ width: 390, height: 844 });
    await administratorPage(administrator, language);
    const shown = await read(administrator);
    await administrator.evaluate(() => {
        localStorage.clear();
        indexedDB.deleteDatabase("pyracast-saved");
    });
    await administrator.close();
    return shown;
}

async function visitedWorkspace(page: Page, language: "en" | "tr") {
    const session = await visitPage(page, language);
    await serveWorkspaceScreens(page);
    await servePlantFigures(page);
    await page.setViewportSize({ width: 390, height: 844 });
    return session;
}

for (const language of ["en", "tr"] as const) {
    for (const screen of parityScreens) {
        test(`a visit shows the administrator's ${screen.name} screen in ${language}`, async ({
            page,
            context,
        }) => {
            const owned = await administratorView(
                context,
                language,
                async (administrator) => {
                    await openScreen(administrator, screen, language);
                    return administrator.locator("main").ariaSnapshot();
                },
            );
            // The personal filter is the member's own; a visit acts for no one.
            const { mine } = (language === "en" ? enWorkspace : trWorkspace)
                .ChangeRequests;
            const shared = String(owned)
                .split("\n")
                .filter((line) => !line.trim().startsWith(`- button "${mine}"`))
                .join("\n");
            const session = await visitedWorkspace(page, language);
            await openScreen(page, screen, language);
            await expect(page.locator("main")).toMatchAriaSnapshot(shared);
            await expectAccessibleScreen(page, screen.name);
            for (const request of session.requests) {
                expect(request.method).toBe("GET");
                expect(request.headers["x-support-visit"]).toBe(
                    String(support.visit_id),
                );
                expect(request.headers["x-session-tag"]).toBe(session.headers);
            }
            const storage = await page.evaluate(async () => ({
                web: JSON.stringify({ ...localStorage, ...sessionStorage }),
                cache: await caches.keys(),
                databases: (await indexedDB.databases()).map(
                    ({ name }) => name,
                ),
            }));
            expect(storage.cache).toEqual([]);
            expect(storage.databases).not.toContain("pyracast-saved");
            for (const value of [
                longAddress,
                viewerAddress,
                outageTitle,
                locationNote,
                '"pyracast.workspace":"7"',
            ])
                expect(storage.web).not.toContain(value);
        });
    }

    test(`a visit shows the administrator's navigation without Account in ${language}`, async ({
        page,
        context,
    }) => {
        const { Dashboard } = language === "en" ? enCore : trCore;
        const entries = (shown: Page) =>
            shown
                .getByRole("navigation", { name: Dashboard.navigation })
                .getByRole("button")
                .allTextContents();
        const navigation = await administratorView(
            context,
            language,
            async (administrator) => {
                await openScreen(administrator, parityScreens[0]!, language);
                return entries(administrator);
            },
        );
        await visitedWorkspace(page, language);
        await openScreen(page, parityScreens[0]!, language);
        expect(await entries(page)).toEqual(
            [navigation]
                .flat()
                .filter((entry) => !entry.includes(Dashboard.account)),
        );
    });
}

const visitReaders = new Set([
    "features/workspace/workspace-shell.tsx",
    "features/workspace/support-workspace.tsx",
    "features/session/app-root.tsx",
    "ui/workspace-access.tsx",
    "lib/session-client.ts",
    "lib/api/lane.ts",
    "lib/api/errors.ts",
]);

test("only the shell, the strip, the session and the request lane read the visit", () => {
    const source = path.join(__dirname, "..", "src");
    const readers = readdirSync(source, { recursive: true, encoding: "utf8" })
        .map((file) => file.split(path.sep).join("/"))
        .filter((file) => /\.tsx?$/.test(file) && file !== "lib/schema.d.ts")
        .filter((file) =>
            /supportVisit|SupportVisit|support_read_only|visitCapabilities|adminView/.test(
                readFileSync(path.join(source, file), "utf8"),
            ),
        );
    expect(readers.filter((file) => !visitReaders.has(file))).toEqual([]);
});

test("an address the app does not know under the visited workspace shows the not-found page", async ({
    page,
}) => {
    await visitPage(page);
    await serveWorkspaceScreens(page);
    for (const path of [
        `${workspace}future/`,
        `${workspace}future`,
        `${site}unknown/`,
    ]) {
        await page.goto(path);
        await expect(
            page.getByRole("heading", { name: "Page not found", exact: true }),
        ).toBeVisible();
        await expect(page).toHaveURL(path);
    }
});

test("the account and other workspaces return a bound visit to Plants before loading a screen", async ({
    page,
}) => {
    const session = await visitPage(page);
    await serveWorkspaceScreens(page);
    await page.goto(workspace);
    const dashboard = enCore.Dashboard;
    const nav = page.getByRole("navigation", { name: dashboard.navigation });
    // A click on the address already shown commits later and would push its own entry over the next one.
    await nav.getByRole("button", { name: dashboard.members }).click();
    await expect(page).toHaveURL(`${workspace}members/`);
    for (const path of ["/app/account/", "/app/w/3/"]) {
        await page.evaluate(
            (address) => history.pushState(null, "", address),
            path,
        );
        await expect(page).toHaveURL(workspace);
        await page.goBack();
        await expect(page).toHaveURL(`${workspace}members/`);
        await expect(
            page.getByText(viewerAddress, { exact: true }),
        ).toBeVisible();
    }
    expect(
        session.requests.every(
            ({ path }) =>
                path === "/api/tenants/" || path.startsWith("/api/tenants/7/"),
        ),
    ).toBe(true);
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
            "/api/tenants/",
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
        "/api/tenants/",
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
        "/api/tenants/",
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
    const account = await page.context().newPage();
    await visitPage(account);
    await account.goto("/app/account/");
    await expect(
        account.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await expect(
        account.getByRole("region", { name: "Support visit" }),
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

test("a support visit does not grant access to a workspace with the same id prefix", async ({
    page,
}) => {
    await visitPage(page);
    await page.goto("/app/w/70/");
    await expect(
        page.getByRole("alert").filter({
            hasText: "You do not have access to this workspace.",
        }),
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
    const { PlantWorkspace: tabs, ForecastPerformance, Support } = translations;

    async function plantSections(page: Page, active: string) {
        const sections = page.getByRole("navigation", {
            name: tabs.plantSections,
        });
        await expect(sections.getByRole("button")).toHaveText([
            tabs.forecast,
            tabs.production,
            tabs.outages,
            tabs.settings,
        ]);
        await expect(
            sections.getByRole("button", { name: active, exact: true }),
        ).toHaveAttribute("aria-current", "page");
    }

    test(`a ${language} visit downloads production values and the comparison workbook`, async ({
        page,
    }) => {
        const session = await visitPage(page, language);
        await serveWorkspaceScreens(page);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({ json: hourlyComparison() }),
        );
        const exports: Record<string, string>[] = [];
        await page.route("**/plants/21/performance/export/**", (route) => {
            exports.push(route.request().headers());
            return route.fulfill({
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers: {
                    "Content-Disposition":
                        'attachment; filename="comparison.xlsx"',
                },
                body: "workbook",
            });
        });

        await page.goto(`${site}production/?date=2026-11-09`);
        await expect(
            page.getByRole("button", {
                name: translations.ProductionHistory.download_csv,
                exact: true,
            }),
        ).toBeVisible();
        await page
            .getByRole("navigation", { name: tabs.productionViews })
            .getByRole("button", { name: tabs.comparison, exact: true })
            .click();
        const workbook = page.getByRole("button", {
            name: ForecastPerformance.download_excel,
            exact: true,
        });
        await expect(workbook).toBeVisible();
        await expectAccessibleScreen(page, "Comparison download");
        await workbook.click();
        await expect.poll(() => exports.length).toBe(1);
        expect(exports[0]?.["x-support-visit"]).toBe(String(support.visit_id));
        expect(exports[0]?.["x-session-tag"]).toBe(session.headers);
        await expect(
            page.getByRole("region", { name: Support.label }),
        ).toBeVisible();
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
        await plantSections(page, tabs.forecast);
    });
}

const askPasskey = {
    status: 401,
    json: {
        code: "not_authenticated",
        message: "Enter your authenticator code or a recovery code.",
        status: 401,
        meta: { is_authenticated: true },
        errors: [
            {
                code: "mfa_reauthentication_required",
                message: "Enter your authenticator code or a recovery code.",
            },
        ],
        data: {
            flows: [{ id: "mfa_reauthenticate", types: ["totp", "webauthn"] }],
        },
    },
};
const readOnly = {
    en: "Editing is off. Turn it on, then try again.",
    tr: "Düzenleme kapalı. Açıp yeniden deneyin.",
};
const passkeyRequired = {
    en: "Add a passkey in the console to make changes.",
    tr: "Değişiklik yapmak için konsolda bir geçiş anahtarı ekleyin.",
};

function passkeyCredentials(page: Page, decline = false) {
    return page.addInitScript((decline) => {
        Object.defineProperty(
            PublicKeyCredential,
            "isConditionalMediationAvailable",
            { value: () => Promise.resolve(false) },
        );
        const credential = Object.create(PublicKeyCredential.prototype, {
            toJSON: { value: () => ({ id: "console-key" }) },
        });
        Object.defineProperty(CredentialsContainer.prototype, "get", {
            value: () =>
                decline
                    ? Promise.reject(
                          new DOMException("Dismissed", "NotAllowedError"),
                      )
                    : Promise.resolve(credential),
        });
    }, decline);
}

function passkeyConfirmation(page: Page, confirmed: () => void) {
    return page.route(
        "**/api/auth/browser/v1/auth/webauthn/reauthenticate",
        async (route) => {
            if (route.request().method() === "GET") {
                await route.fulfill({
                    json: {
                        status: 200,
                        data: {
                            request_options: {
                                publicKey: { challenge: "AQI" },
                            },
                        },
                    },
                });
                return;
            }
            confirmed();
            await route.fulfill({
                json: { status: 200, meta: { is_authenticated: true } },
            });
        },
    );
}

async function editingVisit(
    page: Page,
    language: "en" | "tr",
    decline = false,
) {
    const session = await visitPage(page, language);
    await passkeyCredentials(page, decline);
    let proved = false;
    await passkeyConfirmation(page, () => {
        proved = true;
    });
    session.answerSwitchWith((editing) =>
        editing && !proved ? askPasskey : undefined,
    );
    const { Support } = language === "en" ? enWorkspace : trWorkspace;
    const strip = page.getByRole("region", { name: Support.label });
    return {
        session,
        strip,
        toggle: strip.getByRole("switch", { name: Support.editing }),
    };
}

for (const language of ["en", "tr"] as const) {
    const { Passkeys, Security } = language === "en" ? enCore : trCore;
    const { PlantConfiguration, PlantWorkspace } =
        language === "en" ? enWorkspace : trWorkspace;

    test(`editing turns on with a passkey and off at once in ${language}`, async ({
        page,
    }) => {
        const { session, strip, toggle } = await editingVisit(page, language);
        await page.goto(workspace);
        await expect(toggle).toHaveAttribute("aria-checked", "false");
        const background = () =>
            strip.evaluate(
                (element) => getComputedStyle(element).backgroundColor,
            );
        const off = await background();
        await toggle.click();
        await page
            .getByRole("button", { name: Passkeys.verify, exact: true })
            .click();
        await expect(toggle).toHaveAttribute("aria-checked", "true");
        expect(session.switches).toEqual([true, true]);
        expect(await background()).not.toBe(off);
        expect(await accessibilityViolations(page)).toEqual([]);
        await toggle.click();
        await expect(toggle).toHaveAttribute("aria-checked", "false");
        expect(session.switches).toEqual([true, true, false]);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`a dismissed passkey leaves editing off with focus on the switch in ${language}`, async ({
        page,
    }) => {
        const { session, toggle } = await editingVisit(page, language, true);
        await page.goto(workspace);
        await toggle.click();
        await page
            .getByRole("button", { name: Passkeys.verify, exact: true })
            .click();
        await expect(page.getByText(Passkeys.cancelledOnly)).toBeVisible();
        await page
            .getByRole("button", { name: Security.cancel, exact: true })
            .click();
        await expect(toggle).toBeFocused();
        await expect(toggle).toHaveAttribute("aria-checked", "false");
        expect(session.switches).toEqual([true]);
    });

    test(`an operator without a passkey is told where to add one in ${language}`, async ({
        page,
    }) => {
        const { session, strip, toggle } = await editingVisit(page, language);
        session.answerSwitchWith(() => ({
            status: 403,
            json: errorBody("passkey_required", passkeyRequired[language]),
        }));
        await page.goto(workspace);
        await toggle.click();
        await expect(strip.getByText(passkeyRequired[language])).toBeVisible();
        await expect(toggle).toHaveAttribute("aria-checked", "false");
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`a save while editing is off leads to the switch and keeps the typed values in ${language}`, async ({
        page,
    }) => {
        const { session, strip, toggle } = await editingVisit(page, language);
        await serveWorkspaceScreens(page);
        await page.setViewportSize({ width: 390, height: 844 });
        const saves: number[] = [];
        await page.route(
            `**/api/tenants/7/regions/${siteId}/plants/21/`,
            (route) => {
                if (route.request().method() !== "PUT") return route.fallback();
                const editing = session.switches.at(-1) === true;
                saves.push(editing ? 200 : 403);
                return route.fulfill(
                    editing
                        ? {
                              json: {
                                  ...plant,
                                  parameters: {
                                      ...plant.parameters,
                                      inverter_capacity_mw: 12,
                                  },
                                  parameters_revision: 2,
                              },
                          }
                        : {
                              status: 403,
                              json: errorBody(
                                  "support_read_only",
                                  readOnly[language],
                              ),
                          },
                );
            },
        );
        await page.goto(`${site}settings/`);
        const capacity = page.getByLabel(
            PlantConfiguration.inverterCapacityLabel,
        );
        await capacity.fill("12");
        const save = page.getByRole("button", {
            name: PlantWorkspace.saveConfiguration,
            exact: true,
        });
        await save.click();
        await expect(
            page.locator("main").getByText(readOnly[language]),
        ).toBeVisible();
        await expect(strip.getByText(readOnly[language])).toBeVisible();
        await expect(toggle).toBeFocused();
        await expect(capacity).toHaveValue("12");
        expect(await accessibilityViolations(page)).toEqual([]);
        await toggle.click();
        await page
            .getByRole("button", { name: Passkeys.verify, exact: true })
            .click();
        await expect(toggle).toHaveAttribute("aria-checked", "true");
        await expect(strip.getByText(readOnly[language])).toHaveCount(0);
        await save.click();
        await expect.poll(() => saves).toEqual([403, 200]);
        await expect(
            page.locator("main").getByText(readOnly[language]),
        ).toHaveCount(0);
    });
}

test("a switch whose answer is lost shows the state the visit holds", async ({
    page,
}) => {
    const session = await visitPage(page);
    await page.route("**/api/session/support/editing/", async (route) => {
        session.setEditing(true);
        await route.abort("connectionreset");
    });
    await page.goto(workspace);
    const strip = page.getByRole("region", { name: "Support visit" });
    const toggle = strip.getByRole("switch", { name: "Editing" });
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-checked", "true");
    await expect(strip.getByRole("alert")).toHaveCount(0);
});

test("a switch sent after the passkey whose answer is lost shows the state the visit holds", async ({
    page,
}) => {
    const { session, strip, toggle } = await editingVisit(page, "en");
    await page.route("**/api/session/support/editing/", async (route) => {
        if (!session.switches.length) return route.fallback();
        session.setEditing(true);
        await route.abort("connectionreset");
    });
    await page.goto(workspace);
    await toggle.click();
    await page
        .getByRole("button", { name: enCore.Passkeys.verify, exact: true })
        .click();
    await expect(toggle).toHaveAttribute("aria-checked", "true");
    await expect(strip.getByRole("alert")).toHaveCount(0);
});

async function unsavedSettings(page: Page) {
    const session = await visitPage(page);
    await serveWorkspaceScreens(page);
    await page.goto(`${site}settings/`);
    const capacity = page.getByLabel(
        enWorkspace.PlantConfiguration.inverterCapacityLabel,
    );
    await capacity.fill("12");
    const strip = page.getByRole("region", { name: "Support visit" });
    const question = page.getByRole("region", {
        name: "Leave without saving?",
    });
    return {
        session,
        capacity,
        leave: strip.getByRole("button", { name: "Leave" }),
        question,
        confirm: question.getByRole("button", { name: "Leave" }),
        stay: question.getByRole("button", { name: "Stay" }),
    };
}

test("Leave with unsaved input asks first and keeps the input and the visit when the operator stays", async ({
    page,
}) => {
    const { session, capacity, leave, question, stay } =
        await unsavedSettings(page);
    await leave.click();
    await expect(stay).toBeFocused();
    expect(await accessibilityViolations(page)).toEqual([]);
    await stay.click();
    await expect(question).toHaveCount(0);
    await expect(leave).toBeFocused();
    await expect(capacity).toHaveValue("12");
    page.once("dialog", (dialog) => void dialog.accept());
    await page.reload();
    await expect(page.getByText(plantName, { exact: true })).toBeVisible();
    expect(session.requests.map(({ path }) => path)).not.toContain(leavePath);
});

test("Leave without saving opens the console only once the visit has ended", async ({
    page,
}) => {
    const { session, leave, confirm } = await unsavedSettings(page);
    let respond: () => void = () => {};
    const blocked = new Promise<void>((resolve) => {
        respond = resolve;
    });
    await page.route(`**${leavePath}`, async (route) => {
        await blocked;
        await route.fulfill({ status: 204 });
    });
    await leave.click();
    const ended = page.waitForRequest(`**${leavePath}`);
    await confirm.click();
    const end = await ended;
    expect(end.method()).toBe("POST");
    expect(end.headers()["x-support-visit"]).toBe(String(support.visit_id));
    expect(end.headers()["x-session-tag"]).toBe(session.headers);
    await expect(page).toHaveURL(`${site}settings/`);
    respond();
    await expect(page).toHaveURL(consoleWorkspace);
});

test("a failed end after Leave without saving shows its message and keeps Leave", async ({
    page,
}) => {
    const { leave, confirm } = await unsavedSettings(page);
    await page.route(`**${leavePath}`, (route) => route.abort("failed"));
    await leave.click();
    await confirm.click();
    await expect(
        page.getByText(enShell.Errors.network, { exact: true }),
    ).toBeVisible();
    await expect(leave).toBeEnabled();
    await expect(page).toHaveURL(`${site}settings/`);
});

test("a forecast email save while editing is off keeps the typed time", async ({
    page,
}) => {
    const { toggle } = await editingVisit(page, "en");
    await serveWorkspaceScreens(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route(
        (url) => url.pathname.includes(`/regions/${siteId}/reminders/`),
        (route) =>
            route.request().method() === "GET"
                ? route.fallback()
                : route.fulfill({
                      status: 403,
                      json: errorBody("support_read_only", readOnly.en),
                  }),
    );
    await page.goto(`${site}settings/?view=reminders`);
    await expect(page.getByText(longAddress).first()).toBeAttached();
    const time = page.locator('main input[name="times"]').first();
    await time.fill("11:30");
    await page
        .locator("main")
        .getByRole("button", {
            name: enWorkspace.Reminders.saveReminders,
            exact: true,
        })
        .click();
    await expect(page.locator("main").getByText(readOnly.en)).toBeVisible();
    await expect(toggle).toBeFocused();
    await expect(time).toHaveValue("11:30");
});
