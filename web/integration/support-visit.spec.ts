import { expect, test } from "@playwright/test";
import { signInToConsole } from "./support/console";

test("the console opens one visit and leave returns to the workspace", async ({
    page,
    context,
}) => {
    const first = `/admin/workspaces/${process.env.BROWSER_SUPPORT_TENANT}/`;
    const second = `/admin/workspaces/${process.env.BROWSER_SUPPORT_OTHER}/`;
    const codes = process.env.BROWSER_CONSOLE_RECOVERY_CODES!;
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        codes,
    );

    await page.goto(first);
    await page.getByLabel("Reason", { exact: true }).fill("Check the forecast");
    await page
        .getByLabel("Authenticator or recovery code")
        .fill(codes.split(",")[1]);
    await page.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    await page.getByRole("link", { name: "Site", exact: true }).click();
    await expect(page).toHaveURL(/\/forecast\//);

    const other = await context.newPage();
    await other.goto(second);
    await other
        .getByLabel("Reason", { exact: true })
        .fill("Review another workspace");
    await other.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        other.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();

    await page.bringToFront();
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByText("Support visit ended.", { exact: true }),
    ).toBeVisible();
    await other.getByRole("button", { name: "Leave" }).click();
    await expect(other).toHaveURL(second);
});
