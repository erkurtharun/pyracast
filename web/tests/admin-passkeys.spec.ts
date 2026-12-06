import type { Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import { readFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import path from "node:path";

const feedback = `<p role="alert" data-passkey-feedback hidden></p>
  <span hidden data-passkey-dismissed>No passkey was used. Try again.</span>
  <span hidden data-passkey-refused>The passkey could not be confirmed. Try again.</span>
  <span hidden data-passkey-unsupported>This browser cannot use passkeys. Use another supported browser.</span>
  <span hidden data-passkey-existing>This device already has a passkey for this account. Add it on another device.</span>`;

const settings = `<h1>Settings</h1>
  <form method="post" action="/admin/settings/"><button type="submit">Save limit</button></form>`;

const confirmation = `<h1>Confirm with your passkey</h1>
  <form method="post" action="/admin/confirm/" data-passkey-action="confirm"
        data-passkey-confirm="/passkey-confirmation/" data-passkey-return="/admin/settings/">
    <input type="hidden" name="csrfmiddlewaretoken" value="token">
    ${feedback}
    <button type="submit">Use passkey</button>
  </form>`;

const creationOptions = JSON.stringify({
    publicKey: {
        challenge: "AAAAAAAAAAAAAAAAAAAAAA",
        rp: { name: "Pyracast" },
        user: { id: "AAAA", name: "operator", displayName: "operator" },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
    },
}).replaceAll('"', "&quot;");

const enrollment = `<h1>Add a passkey</h1>
  <form method="post" action="/admin/passkeys/new/" data-passkey-action="enroll"
        data-passkey-options="${creationOptions}" data-passkey-verify="/admin/passkeys/new/verify/"
        data-passkey-done="/admin/passkeys/" data-passkey-return="/admin/passkeys/new/">
    <input type="hidden" name="csrfmiddlewaretoken" value="token">
    ${feedback}
    <label data-passkey-name>Name (optional) <input name="name"></label>
    <p data-passkey-finish hidden>Use the new passkey once to finish.</p>
    <button type="submit" data-passkey-create>Create passkey</button>
    <button type="submit" data-passkey-use hidden>Use passkey</button>
  </form>`;

const requestOptions = {
    publicKey: { challenge: "AAAAAAAAAAAAAAAAAAAAAA" },
};

const pages: Record<string, string> = {
    "/admin/settings/": settings,
    "/admin/passkeys/new/": enrollment,
    "/admin/passkeys/": "<h1>Passkeys</h1>",
};

function document(body: string) {
    return `<!doctype html><html lang="en"><title>Console</title>${body}<script src="/admin-passkeys.js" defer></script></html>`;
}

async function serveConsole() {
    const script = await readFile(
        path.resolve(
            "../src/pyracast/regions/static/pyracast/admin-passkeys.js",
        ),
    );
    const requests: string[] = [];
    const server = createServer((request, response) => {
        if (request.url === "/admin-passkeys.js") {
            response.setHeader("Content-Type", "application/javascript");
            response.end(script);
            return;
        }
        requests.push(`${request.method} ${request.url}`);
        response.setHeader("Content-Type", "text/html");
        const page =
            request.url === "/admin/settings/" && request.method === "POST"
                ? confirmation
                : pages[request.url ?? ""];
        response.end(document(page ?? ""));
    });
    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("No port");
    return { server, requests, origin: `http://127.0.0.1:${address.port}` };
}

function close(server: Server) {
    return new Promise((resolve) => server.close(resolve));
}

async function answerPasskeys(page: Page) {
    await page.addInitScript(() => {
        const credential = {
            toJSON: () => ({ id: "key", type: "public-key" }),
        };
        for (const ceremony of ["create", "get"]) {
            Object.defineProperty(navigator.credentials, ceremony, {
                value: () => Promise.resolve(credential),
            });
        }
    });
}

// The server receives and commits the answer; only its response is lost on the way back.
async function loseResponse(route: Route) {
    await route.fetch();
    await route.abort();
}

test("a confirmation whose answer is lost after the server took it reads the page and sends no change again", async ({
    page,
}) => {
    const { server, requests, origin } = await serveConsole();
    try {
        await answerPasskeys(page);
        await page.route("**/passkey-confirmation/", (route) =>
            route.request().method() === "GET"
                ? route.fulfill({
                      json: { data: { request_options: requestOptions } },
                  })
                : loseResponse(route),
        );
        await page.goto(`${origin}/admin/settings/`);
        await page.getByRole("button", { name: "Save limit" }).click();
        await page.getByRole("button", { name: "Use passkey" }).click();
        await expect(
            page.getByRole("heading", { name: "Settings" }),
        ).toBeVisible();
        expect(requests).toEqual([
            "GET /admin/settings/",
            "POST /admin/settings/",
            "POST /passkey-confirmation/",
            "GET /admin/settings/",
        ]);
    } finally {
        await close(server);
    }
});

test("a lost staging answer returns to Add, a lost activation answer to the list that shows whether the passkey was added", async ({
    page,
}) => {
    const { server, requests, origin } = await serveConsole();
    try {
        await answerPasskeys(page);
        let staged = false;
        await page.route("**/admin/passkeys/new/", (route) => {
            if (route.request().method() === "GET") return route.continue();
            if (!staged) return loseResponse(route);
            return route.fulfill({ json: { options: requestOptions } });
        });
        await page.route("**/admin/passkeys/new/verify/", loseResponse);
        await page.goto(`${origin}/admin/passkeys/new/`);
        await page.getByRole("button", { name: "Create passkey" }).click();
        await expect
            .poll(() => requests)
            .toEqual([
                "GET /admin/passkeys/new/",
                "POST /admin/passkeys/new/",
                "GET /admin/passkeys/new/",
            ]);

        staged = true;
        await page.getByRole("button", { name: "Create passkey" }).click();
        await page.getByRole("button", { name: "Use passkey" }).click();
        await expect(
            page.getByRole("heading", { name: "Passkeys" }),
        ).toBeVisible();
        expect(requests.slice(3)).toEqual([
            "POST /admin/passkeys/new/verify/",
            "GET /admin/passkeys/",
        ]);
    } finally {
        await close(server);
    }
});

test("a browser without passkeys is told so before any press", async ({
    page,
}) => {
    const { server, origin } = await serveConsole();
    try {
        await page.addInitScript(() => {
            Reflect.deleteProperty(window, "PublicKeyCredential");
        });
        await page.goto(`${origin}/admin/passkeys/new/`);
        await expect(page.getByRole("alert")).toHaveText(
            "This browser cannot use passkeys. Use another supported browser.",
        );
    } finally {
        await close(server);
    }
});

test("a device that already holds a passkey for the account is named as the reason", async ({
    page,
}) => {
    const { server, requests, origin } = await serveConsole();
    try {
        await page.addInitScript(() => {
            Object.defineProperty(navigator.credentials, "create", {
                value: () =>
                    Promise.reject(
                        new DOMException("Excluded", "InvalidStateError"),
                    ),
            });
        });
        await page.goto(`${origin}/admin/passkeys/new/`);
        const create = page.getByRole("button", { name: "Create passkey" });
        await create.click();
        await expect(page.getByRole("alert")).toHaveText(
            "This device already has a passkey for this account. Add it on another device.",
        );
        await expect(create).toBeFocused();
        expect(requests).toEqual(["GET /admin/passkeys/new/"]);
    } finally {
        await close(server);
    }
});
