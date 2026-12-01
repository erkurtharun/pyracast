import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { expect, test, type Page } from "./support/test";

const endpoint = "/admin/plants/7/retrospective/";
const selection = "?request=17&page=2&failed=1";
const progressUrl = `${endpoint}progress/${selection}`;
const reloadText = "Reload this page";

type State = "idle" | "open" | "finished";
type ProgressAnswer =
    "open" | "finished" | "403" | "redirect" | "missing" | "network";

function fragment(state: State, summary: string) {
    return `<section data-retrospective-progress data-state="${state}"
        data-progress-url="${progressUrl.replaceAll("&", "&amp;")}">
        <p data-progress-summary>${summary}</p>
        <a href="${endpoint}?request=17&amp;page=1&amp;failed=1">Previous</a>
        </section>`;
}

async function withCalculationPage(
    page: Page,
    state: State,
    answer: ProgressAnswer,
    run: (requests: string[], visits: string[]) => Promise<void>,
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
                    ),
                );
            }
        } else if (url.pathname === endpoint) {
            visits.push(url.pathname + url.search);
            const current =
                requests.length && answer === "finished" ? "finished" : state;
            response.end(`<!doctype html><html lang="en"><title>Past-day calculation</title>
                ${fragment(current, "Calculated 1")}
                <p role="status" data-retrospective-announcement></p>
                <a href="/admin/confirm/" data-console-confirm>Confirm with your authenticator</a>
                <p hidden data-retrospective-refresh-error>Progress is no longer refreshing.
                  <a href="" data-retrospective-reload>${reloadText}</a>
                </p>
                <form method="post" data-retrospective-form>
                  <label>First forecast day <input type="date" name="first_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <label>Last forecast day <input type="date" name="last_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <a href="?first_day=2026-04-04&amp;last_day=2026-11-30" data-retrospective-whole-period>Whole period</a>
                  <label><input type="checkbox" name="times" value="08:50">08:50</label>
                  <label><input type="checkbox" name="times" value="09:50" checked>09:50</label>
                  <button type="submit">Calculate and save</button>
                </form>
                <script src="/admin-retrospective.js" defer></script></html>`);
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
        await page.goto(
            `http://127.0.0.1:${address.port}${endpoint}${selection}`,
        );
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

for (const answer of ["403", "redirect", "missing", "network"] as const) {
    test(`an unavailable progress response keeps the last results and offers a reload (${answer})`, async ({
        page,
    }) => {
        await withCalculationPage(page, "open", answer, async (requests) => {
            await page.clock.runFor(10_000);
            await expect(
                page.getByText("Progress is no longer refreshing."),
            ).toBeVisible();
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
        await page.getByLabel("Last forecast day").fill("2026-11-29");
        await page.getByLabel("08:50").check();
        await page.getByLabel("09:50").uncheck();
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
