import { expect, test } from "@playwright/test";
import type { ScriptRecords } from "../testing/coverage-combine";
import CoverageMergeReporter from "../testing/coverage-merge-reporter";

const run = { sha: "a".repeat(40), runId: "614", buildId: "91" };
const source = "web/src/lib/sample.ts";
const script = "generated.js";

function records(hits: number): ScriptRecords {
    const start = { line: 1, column: 0 };
    const end = { line: 1, column: 18 };
    return {
        [source]: {
            [script]: {
                path: source,
                statementMap: { 0: { start, end } },
                fnMap: {},
                branchMap: {},
                s: { 0: hits },
                f: {},
                b: {},
            },
        },
    };
}

function part(index: number, hits: number) {
    return {
        identity: { ...run, index, count: 3 },
        browser: records(hits),
        server: records(hits),
        uncountedScripts: [],
    };
}

test("the union of coverage parts agrees with the records of one run", async () => {
    const { mergeEvidence } = await import("../testing/merge-coverage");

    const merged = mergeEvidence([part(1, 1), part(2, 0), part(3, 2)], run);

    expect(merged).toEqual({ browser: records(3), server: records(3) });
});

test("the coverage union requires each part once from the same run and build", async () => {
    const { mergeEvidence } = await import("../testing/merge-coverage");
    const first = part(1, 1);
    const second = part(2, 2);
    const third = part(3, 3);

    expect(() => mergeEvidence([first, second], run)).toThrow(/part 3/i);
    expect(() => mergeEvidence([first, second, third, third], run)).toThrow(
        /part 3/i,
    );
    for (const change of [
        { sha: "b".repeat(40) },
        { runId: "615" },
        { buildId: "92" },
        { count: 4 },
    ]) {
        const foreign = {
            ...third,
            identity: { ...third.identity, ...change },
        };
        expect(() => mergeEvidence([first, second, foreign], run)).toThrow(
            /part 3/i,
        );
    }
});

test("every listed web test appears once and passes or skips in the reports", async () => {
    const { requireTestInventory } = await import("../testing/merge-coverage");
    const expected = ["one", "two"];
    const passed = { id: "one", outcome: "expected" } as const;
    const skipped = { id: "two", outcome: "skipped" } as const;

    expect(() =>
        requireTestInventory(expected, [passed, skipped]),
    ).not.toThrow();
    expect(() => requireTestInventory(expected, [passed])).toThrow(/two/);
    expect(() =>
        requireTestInventory(expected, [passed, skipped, passed]),
    ).toThrow(/one/);
    expect(() =>
        requireTestInventory(expected, [
            passed,
            { ...skipped, outcome: "unexpected" },
        ]),
    ).toThrow(/two/);
});

test("the merged reporter refuses an unsuccessful test run", async () => {
    await expect(
        new CoverageMergeReporter().onEnd({
            status: "failed",
            startTime: new Date(0),
            duration: 0,
        }),
    ).rejects.toThrow("Cannot verify web coverage after failed");
});
