import { expect, test } from "@playwright/test";
import { sentUpdate } from "../src/features/plant/email-update";
import cases from "./support/email-update-cases.json";

for (const { send, updates, day, clock } of cases) {
    test(`send at ${send} with updates ${updates.join(", ") || "off"} uses ${day} ${clock ?? ""}`, () => {
        expect(sentUpdate(send, updates)).toEqual(
            clock === null ? { day } : { day, clock },
        );
    });
}
