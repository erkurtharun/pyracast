import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { expect, test, type Page } from "./support/test";

const endpoint = "/admin/plants/7/retrospective/";
const selection = "?request=17&page=2&failed=1";
const progressUrl = `${endpoint}progress/${selection}`;
const reloadText = "Reload this page";
const refreshError = "İlerleme yenilenmiyor.";

type State = "idle" | "open" | "finished";
type ProgressAnswer =
    "open" | "finished" | "403" | "redirect" | "missing" | "network";

const htmlEntities: Record<string, string> = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
};

function escapeHtmlAttribute(value: string): string {
    return value.replace(
        /[&<>"']/g,
        (character) => htmlEntities[character] ?? character,
    );
}

function fragment(state: State, summary: string, query: string, poll = 0) {
    return `<section data-retrospective-progress data-state="${state}"
        data-poll="${poll}"
        data-snapshot-time="11:30 UTC"
        data-run-heading="${state === "finished" ? "Finished" : "Calculating"}"
        data-completion-announcement="Finished · Calculated 3 · Not calculated 0"
        data-progress-url="${escapeHtmlAttribute(`${endpoint}progress/${query}`)}">
        <p data-progress-summary>${summary}</p>
        <p data-retrospective-activity>Now: 16 Sep 2026 · 09:50</p>
        <p data-retrospective-estimate>About 45 minutes left</p>
        <button type="button" hidden data-retrospective-pause data-pause-label="Pause updates" data-resume-label="Resume updates">Pause updates</button>
        <a href="${endpoint}?request=17&amp;page=1&amp;failed=1">Previous</a>
        </section>`;
}

async function withCalculationPage(
    page: Page,
    state: State,
    answer: ProgressAnswer,
    run: (requests: string[], visits: string[]) => Promise<void>,
    query = selection,
) {
    const script = await readFile(
        path.resolve(
            "../src/pyracast/regions/static/pyracast/admin-retrospective.js",
        ),
    );
    const requests: string[] = [];
    const visits: string[] = [];
    const server = createServer((request, response) => {
        const url = new URL(request.url ?? "/", "http://127.0.0.1");
        response.setHeader("Content-Type", "text/html; charset=utf-8");
        if (url.pathname === "/admin-retrospective.js") {
            response.setHeader("Content-Type", "application/javascript");
            response.end(script);
        } else if (url.pathname === `${endpoint}progress/`) {
            requests.push(url.pathname + url.search);
            if (answer === "redirect") {
                response.writeHead(302, { Location: "/admin/login/" });
                response.end();
            } else if (answer === "403" || answer === "missing") {
                response.writeHead(answer === "403" ? 403 : 200);
                response.end("<h1>Confirm with your authenticator</h1>");
            } else {
                response.end(
                    fragment(
                        answer === "finished" ? "finished" : "open",
                        answer === "finished" ? "Calculated 3" : "Calculated 2",
                        url.search,
                        requests.length,
                    ),
                );
            }
        } else if (url.pathname === `${endpoint}preview/`) {
            requests.push(url.pathname + url.search);
            const day = url.searchParams.get("first_day");
            if (day === "2026-11-27") {
                response.writeHead(503);
                response.end();
            } else if (day === "2026-11-28") {
                response.end(
                    '<p id="calculation-size" data-retrospective-size data-selection-state="saved">All selected results are already saved.</p>',
                );
            } else {
                response.end(
                    '<p id="calculation-size" data-retrospective-size data-selection-state="work">To calculate: 3 · about 2 minutes; live work can extend this.</p>',
                );
            }
        } else if (url.pathname === endpoint) {
            visits.push(url.pathname + url.search);
            const pageAddress = escapeHtmlAttribute(url.pathname + url.search);
            const current =
                requests.length && answer === "finished" ? "finished" : state;
            const progressQuery = query || "?request=17&page=1";
            response.end(`<!doctype html><html lang="en"><title>Past-day calculation</title>
                <form class="language-switcher" action="/admin/language/" method="post" aria-label="Language">
                  <input type="hidden" name="next" data-console-language-next value="${pageAddress}">
                </form>
                <a href="/admin/confirm/?next=${encodeURIComponent(url.pathname + url.search)}" data-console-confirm>Confirm with your authenticator</a>
                <p class="visually-hidden" role="status" data-retrospective-announcement></p>
                <p class="notice notice--warning" hidden data-retrospective-refresh-error data-announcement="${refreshError}">${refreshError}
                  <a href="${pageAddress}" data-retrospective-reload>${reloadText}</a>
                </p>
                <p hidden data-retrospective-reconnecting data-message="Last updated {time}. Reconnecting."></p>
                <p hidden data-retrospective-stopped>Progress is not refreshing. <button type="button" data-retrospective-refresh>Refresh</button></p>
                <p hidden data-retrospective-proof>Confirm your identity to see progress.
                  <a href="/admin/confirm/?next=${encodeURIComponent(url.pathname + url.search)}">Confirm identity</a>
                </p>
                <p hidden data-retrospective-session>Your session has ended.
                  <a href="/admin/login/?next=${encodeURIComponent(url.pathname + url.search)}">Sign in</a>
                </p>
                <main data-retrospective-content>
                ${fragment(current, "Calculated 1", progressQuery)}
                ${
                    current === "open"
                        ? ""
                        : `<form method="post" data-retrospective-form data-preview-url="${endpoint}preview/" data-max-units="1000">
                  <label>First forecast day <input type="date" name="first_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <label>Last forecast day <input type="date" name="last_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <a href="?first_day=2026-04-04&amp;last_day=2026-11-30" data-retrospective-whole-period>Whole period (2026-04-04 – 2026-11-30)</a>
                  <label><input type="checkbox" name="times" value="08:50">08:50</label>
                  <label><input type="checkbox" name="times" value="09:50" checked>09:50</label>
                  <p id="calculation-size" data-retrospective-size data-selection-state="work">To calculate: 1</p>
                  <button type="submit" aria-describedby="calculation-size">Calculate and save</button>
                </form>`
                }
                </main><script src="/admin-retrospective.js" defer></script></html>`);
        } else {
            response.end("<h1>Sign in</h1>");
        }
    });
    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string")
        throw new Error("Missing local HTTP test address");
    try {
        if (answer === "network") {
            await page.route(
                (url) => url.pathname === `${endpoint}progress/`,
                async (route) => {
                    const url = new URL(route.request().url());
                    requests.push(url.pathname + url.search);
                    await route.abort("failed");
                },
            );
        }
        await page.goto(`http://127.0.0.1:${address.port}${endpoint}${query}`);
        await run(requests, visits);
    } finally {
        await new Promise<void>((resolve, reject) =>
            server.close((error) => (error ? reject(error) : resolve())),
        );
    }
}

test("open progress refreshes in place and keeps focus on the same result link", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        await page.evaluate(() =>
            Reflect.set(window, "calculationMarker", true),
        );
        const previous = page.getByRole("link", { name: "Previous" });
        await previous.focus();
        await page.clock.runFor(10_000);
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 2",
        );
        await expect(page.getByRole("status")).toHaveText("Calculated 2");
        await expect(previous).toBeFocused();
        expect(
            await page.evaluate(() => Reflect.get(window, "calculationMarker")),
        ).toBe(true);
        expect(requests).toEqual([progressUrl]);
    });
});

test("finished progress reloads the same results once", async ({ page }) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async (requests, visits) => {
            const url = page.url();
            const navigation = page.waitForEvent("framenavigated");
            await page.clock.runFor(10_000);
            expect((await navigation).url()).toBe(url);
            await expect(
                page.locator("[data-retrospective-progress]"),
            ).toHaveAttribute("data-state", "finished");
            await page.clock.runFor(30_000);
            expect(requests).toEqual([progressUrl]);
            expect(visits).toEqual([
                endpoint + selection,
                endpoint + selection,
            ]);
        },
    );
});

test("an open calculation pins its request to the bare address and reloads it when finished", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async (requests, visits) => {
            const pinned = `${endpoint}?request=17`;
            await expect(page).toHaveURL(
                new RegExp(`${endpoint}\\?request=17$`),
            );
            await expect(page.locator("[data-retrospective-form]")).toHaveCount(
                0,
            );
            const navigation = page.waitForEvent("framenavigated");
            await page.clock.runFor(10_000);
            const reloaded = new URL((await navigation).url());
            expect(reloaded.pathname + reloaded.search).toBe(pinned);
            await expect(
                page.locator("[data-retrospective-progress]"),
            ).toHaveAttribute("data-state", "finished");
            expect(requests).toEqual([
                `${endpoint}progress/?request=17&page=1`,
            ]);
            expect(visits).toEqual([endpoint, pinned]);
        },
        "",
    );
});

test("pinning an open request updates both return addresses", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "open",
        async () => {
            const pinned = `${endpoint}?request=17`;
            await expect(
                page.locator("[data-console-language-next]"),
            ).toHaveValue(pinned);
            const confirmation = page.locator("[data-console-confirm]");
            await expect(confirmation).toHaveJSProperty(
                "href",
                new URL(
                    `/admin/confirm/?next=${encodeURIComponent(pinned)}`,
                    page.url(),
                ).href,
            );
        },
        "",
    );
});

test("an unchanged progress summary is announced only once", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        const announcement = page.getByRole("status");
        await announcement.evaluate((region: HTMLElement) => {
            let writes = 0;
            const observer = new MutationObserver((records) => {
                writes += records.length;
                region.dataset.writes = String(writes);
            });
            observer.observe(region, {
                childList: true,
                characterData: true,
                subtree: true,
            });
        });
        const panel = page.locator("[data-retrospective-progress]");
        await page.clock.runFor(10_000);
        await expect(panel).toHaveAttribute("data-poll", "1");
        await expect(announcement).toHaveText("Calculated 2");
        await expect(announcement).toHaveAttribute("data-writes", "1");
        await page.clock.runFor(10_000);
        await expect(panel).toHaveAttribute("data-poll", "2");
        expect(await announcement.getAttribute("data-writes")).toBe("1");
        expect(requests).toEqual([progressUrl, progressUrl]);
    });
});

for (const answer of ["403", "redirect", "missing", "network"] as const) {
    test(`an unavailable progress response keeps the last results and offers a reload (${answer})`, async ({
        page,
    }) => {
        await withCalculationPage(page, "open", answer, async (requests) => {
            await page.clock.runFor(10_000);
            const notice = page.locator("[data-retrospective-refresh-error]");
            await expect(notice).toBeVisible();
            await expect(notice).toContainText(refreshError);
            await expect(page.getByRole("status")).toHaveText(refreshError);
            await expect(
                page.getByRole("link", { name: reloadText }),
            ).toBeVisible();
            const reload = page.getByRole("link", { name: reloadText });
            expect(
                await reload.evaluate((link: HTMLAnchorElement) => link.href),
            ).toBe(page.url());
            await expect(page.locator("[data-progress-summary]")).toHaveText(
                "Calculated 1",
            );
            await page.clock.runFor(30_000);
            expect(requests).toEqual([progressUrl]);
        });
    });
}

for (const state of ["idle", "finished"] as const) {
    test(`${state} results send no progress requests`, async ({ page }) => {
        await withCalculationPage(page, state, "open", async (requests) => {
            await page.clock.runFor(30_000);
            expect(requests).toEqual([]);
        });
    });
}

test("choosing dates and times updates the address and the whole period link", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async () => {
        await page.getByLabel("First forecast day").fill("2026-11-23");
        const afterDateChange = new URL(page.url());
        await expect(page.locator("[data-console-language-next]")).toHaveValue(
            afterDateChange.pathname + afterDateChange.search,
        );
        await page.getByLabel("Last forecast day").fill("2026-11-29");
        await page.getByLabel("08:50").check();
        await page.getByLabel("09:50").uncheck();
        const currentAddress = new URL(page.url());
        await expect(page.locator("[data-console-language-next]")).toHaveValue(
            currentAddress.pathname + currentAddress.search,
        );
        const current = new URL(page.url()).searchParams;
        expect([...current.entries()].sort()).toEqual([
            ["failed", "1"],
            ["first_day", "2026-11-23"],
            ["last_day", "2026-11-29"],
            ["page", "2"],
            ["request", "17"],
            ["times", "08:50"],
        ]);
        const whole = page.getByRole("link", { name: "Whole period" });
        const link = new URL(
            await whole.evaluate((anchor: HTMLAnchorElement) => anchor.href),
        );
        expect(link.searchParams.get("first_day")).toBe("2026-04-04");
        expect(link.searchParams.get("last_day")).toBe("2026-11-30");
        expect(link.searchParams.getAll("times")).toEqual(["08:50"]);
        const confirmation = page.getByRole("link", {
            name: "Confirm with your authenticator",
        });
        const confirmUrl = new URL(
            await confirmation.evaluate(
                (anchor: HTMLAnchorElement) => anchor.href,
            ),
        );
        expect(confirmUrl.searchParams.get("next")).toBe(
            endpoint + new URL(page.url()).search,
        );
    });
});

test("the start button disables as soon as the form is submitted", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async () => {
        await page.locator("[data-retrospective-form]").evaluate((form) => {
            form.addEventListener("submit", (event) => event.preventDefault(), {
                once: true,
            });
        });
        const submit = page.getByRole("button", { name: "Calculate and save" });
        await submit.click();
        await expect(submit).toBeDisabled();
    });
});

test("completion replaces the results and form in the current document", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async (requests, visits) => {
            await page.evaluate(() =>
                Reflect.set(window, "calculationMarker", true),
            );
            const previous = page.getByRole("link", { name: "Previous" });
            await previous.focus();
            await page.clock.runFor(10_000);
            await expect(
                page.locator("[data-retrospective-form]"),
            ).toBeVisible();
            expect(
                await page.evaluate(() =>
                    Reflect.get(window, "calculationMarker"),
                ),
            ).toBe(true);
            await expect(previous).toBeFocused();
            await expect(page.getByRole("status")).toHaveText(
                "Finished · Calculated 3 · Not calculated 0",
            );
            await page.clock.runFor(30_000);
            expect(requests).toEqual([progressUrl]);
            expect(visits).toEqual([
                endpoint + selection,
                endpoint + selection,
            ]);
        },
    );
});

test("the administrator can pause updates and resume immediately", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        await expect(
            page.getByRole("button", { name: "Pause updates" }),
        ).toBeVisible();
        await page.getByRole("button", { name: "Pause updates" }).click();
        await page.clock.runFor(30_000);
        expect(requests).toEqual([]);
        const resume = page.getByRole("button", { name: "Resume updates" });
        await resume.click();
        await expect(
            page.locator("[data-retrospective-progress]"),
        ).toHaveAttribute("data-poll", "1");
        await expect(
            page.getByRole("button", { name: "Pause updates" }),
        ).toBeFocused();
        expect(requests).toEqual([progressUrl]);
    });
});

test("a network failure preserves the counts and retries at increasing intervals", async ({
    page,
}) => {
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
    await page.addInitScript(() => {
        let attempts = 0;
        const fetch = window.fetch;
        window.fetch = (...args) => {
            if (!String(args[0]).includes("/progress/")) return fetch(...args);
            document.documentElement.dataset.attempts = String(++attempts);
            return Promise.reject(new TypeError("Connection lost"));
        };
    });
    await withCalculationPage(page, "open", "open", async () => {
        const documentRoot = page.locator("html");
        await page.clock.runFor(10_000);
        await expect(
            page.getByText("Last updated 11:30 UTC. Reconnecting."),
        ).toBeVisible();
        await expect(page.getByText("Now: 16 Sep 2026 · 09:50")).toBeHidden();
        await expect(page.getByText("About 45 minutes left")).toBeHidden();
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 1",
        );
        for (const [index, delay] of [20_000, 40_000, 80_000].entries()) {
            await page.clock.runFor(delay - 1);
            await expect(documentRoot).toHaveAttribute(
                "data-attempts",
                String(index + 1),
            );
            await page.clock.runFor(1);
            await expect(documentRoot).toHaveAttribute(
                "data-attempts",
                String(index + 2),
            );
        }
        await expect(
            page.getByText("Progress is not refreshing."),
        ).toBeVisible();
        await page
            .getByRole("button", { name: "Refresh", exact: true })
            .click();
        await expect(documentRoot).toHaveAttribute("data-attempts", "5");
    });
});

for (const [answer, label, destination] of [
    ["403", "Confirm identity", "/admin/confirm/"],
    ["redirect", "Sign in", "/admin/login/"],
] as const) {
    test(`the access stop offers ${label} and preserves the return address`, async ({
        page,
    }) => {
        await withCalculationPage(page, "open", answer, async (requests) => {
            await page.clock.runFor(10_000);
            const link = page.getByRole("link", { name: label, exact: true });
            await expect(link).toBeVisible();
            const address = new URL(
                await link.evaluate((anchor: HTMLAnchorElement) => anchor.href),
            );
            expect(address.pathname).toBe(destination);
            expect(address.searchParams.get("next")).toBe(endpoint + selection);
            await page.evaluate(() =>
                window.dispatchEvent(new Event("online")),
            );
            await page.clock.runFor(160_000);
            expect(requests).toEqual([progressUrl]);
        });
    });
}

test("a hidden tab makes no requests and refreshes once when visible", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        const visibility = (hidden: boolean) =>
            page.evaluate((value) => {
                Reflect.defineProperty(document, "hidden", {
                    value,
                    configurable: true,
                });
                document.dispatchEvent(new Event("visibilitychange"));
            }, hidden);
        await visibility(true);
        await page.clock.runFor(10_000);
        const current = page.locator("[data-retrospective-progress]");
        await expect(current).toHaveAttribute("data-poll", "0");
        expect(requests).toEqual([]);
        await visibility(false);
        await expect(current).toHaveAttribute("data-poll", "1");
        expect(requests).toEqual([progressUrl]);
    });
});

test("the read-only preview updates the selection size and hides a start with no work", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async (requests) => {
        const first = page.getByLabel("First forecast day");
        const start = page.getByRole("button", { name: "Calculate and save" });
        const size = page.locator("[data-retrospective-size]");
        await first.fill("2026-11-28");
        await expect(size).toHaveText(
            "All selected results are already saved.",
        );
        await expect(start).toBeHidden();
        const preview = new URL(requests[0], page.url());
        expect(preview.pathname).toBe(`${endpoint}preview/`);
        expect(preview.searchParams.get("first_day")).toBe("2026-11-28");
        expect(preview.searchParams.getAll("times")).toEqual(["09:50"]);
        await first.fill("2026-11-27");
        await expect(size).toBeHidden();
        await expect(start).toBeVisible();
        await first.fill("2026-11-29");
        await expect(size).toContainText("To calculate: 3");
        await expect(start).toHaveAccessibleDescription(
            "To calculate: 3 · about 2 minutes; live work can extend this.",
        );
    });
});
