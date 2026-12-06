import { expect, test, type Page } from "@playwright/test";
import { recordCspViolations, signInToConsole } from "./support/console";

const name = "Phone".repeat(20);
const passkeys = "/admin/passkeys/";
const addPage = "/admin/passkeys/new/";

async function addPasskey(page: Page, label: string) {
    await page.getByRole("link", { name: "Add a passkey" }).first().click();
    await expect(page).toHaveURL(addPage);
    await page.getByLabel("Name (optional)").fill(label);
    await page.getByRole("button", { name: "Create passkey" }).click();
    await expect(
        page.getByText("Use the new passkey once to finish."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(page).toHaveURL(passkeys);
    await expect(
        page.getByText("Passkey added.", { exact: true }),
    ).toBeVisible();
}

async function signInWithPasskey(page: Page) {
    await page.goto(passkeys);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await page.getByRole("button", { name: "Sign in with a passkey" }).click();
    await expect(page).toHaveURL("/admin/");
}

async function checkConsole(page: Page, language: string) {
    await expect(page.locator("html")).toHaveAttribute("lang", language);
    await expect(page.locator("script:not([src])")).toHaveCount(0);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(
        await page.evaluate(
            () =>
                (window as Window & { cspViolations?: string[] })
                    .cspViolations ?? [],
        ),
    ).toEqual([]);
}

test("the operator adds, confirms with and removes passkeys under the console policy", async ({
    page,
    context,
    baseURL,
}) => {
    const violations = await recordCspViolations(page);
    const cdp = await context.newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    const addAuthenticator = async () =>
        (
            await cdp.send("WebAuthn.addVirtualAuthenticator", {
                options: {
                    protocol: "ctap2",
                    transport: "internal",
                    hasResidentKey: true,
                    hasUserVerification: true,
                    isUserVerified: true,
                    automaticPresenceSimulation: true,
                },
            })
        ).authenticatorId;
    const phone = await addAuthenticator();
    await page.addInitScript(() => {
        Object.defineProperty(
            PublicKeyCredential,
            "isConditionalMediationAvailable",
            {
                value: () => Promise.resolve(false),
            },
        );
        const original = navigator.credentials.get.bind(navigator.credentials);
        Object.defineProperty(navigator.credentials, "get", {
            value: (options: CredentialRequestOptions) =>
                document.body.hasAttribute("data-dismiss-passkey")
                    ? Promise.reject(
                          new DOMException("Dismissed", "NotAllowedError"),
                      )
                    : original(options),
        });
    });

    await signInToConsole(
        page,
        process.env.BROWSER_OPERATOR_EMAIL!,
        process.env.BROWSER_OPERATOR_PASSWORD!,
        process.env.BROWSER_OPERATOR_CODES!,
    );
    await expect(
        page.getByRole("link", { name: "Add a passkey" }),
    ).toBeVisible();
    await addPasskey(page, name);
    await signInWithPasskey(page);

    const workspace =
        "/admin/workspaces/" + process.env.BROWSER_OPERATOR_TENANT + "/";
    const reason = "Check the forecast";
    const entryRequests: string[] = [];
    page.on("request", (request) => {
        if (new URL(request.url()).pathname === workspace + "open/")
            entryRequests.push(request.method());
    });
    await page.goto(workspace);
    await page.getByLabel(/^Reason/).fill(reason);
    await page.evaluate(() =>
        document.body.setAttribute("data-dismiss-passkey", ""),
    );
    const start = page.getByRole("button", { name: "Start support visit" });
    await start.click();
    const feedback = page.locator("[data-passkey-feedback]");
    await expect(feedback).toBeVisible();
    await expect(feedback).toHaveText("No passkey was used. Try again.");
    await expect(start).toBeFocused();
    await expect(page.getByLabel(/^Reason/)).toHaveValue(reason);
    expect(entryRequests).toEqual([]);
    await page.evaluate(() =>
        document.body.removeAttribute("data-dismiss-passkey"),
    );
    await start.click();
    await expect(page).toHaveURL(
        "/app/w/" + process.env.BROWSER_OPERATOR_TENANT + "/",
    );
    expect(entryRequests).toEqual(["POST"]);

    await signInWithPasskey(page);
    await page.goto("/admin/settings/");
    const limit = page.locator('[name="max_recipients"]');
    await limit.fill("6");
    const save = page.getByRole("button", { name: "Save limit" });
    await save.click();
    await expect(page.getByText(/Nothing was saved/)).toBeVisible();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(page).toHaveURL("/admin/settings/");
    await expect(limit).toHaveValue("5");
    await limit.fill("6");
    await save.click();
    await expect(limit).toHaveValue("6");

    // The phone is lost: the computer adds its own passkey and alone signs in, confirms and
    // removes the phone's.
    await cdp.send("WebAuthn.removeVirtualAuthenticator", {
        authenticatorId: phone,
    });
    await addAuthenticator();
    await page.goto(passkeys);
    await addPasskey(page, "Computer");
    const removal = await page
        .getByRole("link", { name: "Remove " + name, exact: true })
        .getAttribute("href");
    expect(removal).toBeTruthy();
    await page.setViewportSize({ width: 320, height: 812 });
    for (const language of ["en", "tr"]) {
        await context.addCookies([
            { name: "pyracast_language", value: language, url: baseURL! },
        ]);
        const list = await page.goto(passkeys);
        expect(list?.headers()["content-security-policy"]).toContain(
            "script-src",
        );
        await checkConsole(page, language);
        const remove = language === "en" ? "Remove " : "Kaldır ";
        await expect(
            page.getByRole("link", { name: remove + name, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("link", { name: remove + "Computer", exact: true }),
        ).toBeVisible();
        await page.goto(addPage);
        await expect(
            page.getByRole("heading", {
                name:
                    language === "en" ? "Add a passkey" : "Geçiş anahtarı ekle",
            }),
        ).toBeVisible();
        await checkConsole(page, language);
        await page.goto("/admin/confirm/?next=/admin/passkeys/");
        await expect(
            page.getByRole("button", {
                name:
                    language === "en"
                        ? "Use passkey"
                        : "Geçiş anahtarını kullan",
            }),
        ).toBeVisible();
        await checkConsole(page, language);
        await page.goto(removal!);
        await expect(
            page.getByRole("heading", { name: new RegExp(name) }),
        ).toBeVisible();
        await checkConsole(page, language);
    }
    await context.addCookies([
        { name: "pyracast_language", value: "en", url: baseURL! },
    ]);
    await page.setViewportSize({ width: 1280, height: 812 });
    await signInWithPasskey(page);
    await context.addCookies([
        { name: "pyracast_language", value: "tr", url: baseURL! },
    ]);
    await page.setViewportSize({ width: 320, height: 812 });
    await page.goto(removal!);
    await page.getByRole("button", { name: "Geçiş anahtarını kaldır" }).click();
    await expect(page).toHaveURL(passkeys);
    await expect(
        page.getByText("Geçiş anahtarı kaldırıldı.", { exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: /^Kaldır/ })).toHaveCount(0);
    await checkConsole(page, "tr");
    expect(violations).toEqual([]);
});
