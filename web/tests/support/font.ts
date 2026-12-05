import type { Page } from "@playwright/test";

// A constructed stylesheet is not an inline style element, so the page's nonce-only style policy allows it.
export async function setFont(page: Page, font: string | null) {
    await page.evaluate((family) => {
        const sheets: CSSStyleSheet[] = [];
        if (family) {
            const sheet = new CSSStyleSheet();
            sheet.replaceSync(`* { font-family: ${family} !important; }`);
            sheets.push(sheet);
        }
        document.adoptedStyleSheets = sheets;
    }, font);
}
