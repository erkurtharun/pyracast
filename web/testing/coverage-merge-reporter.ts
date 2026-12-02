import {
    copyFile,
    mkdir,
    readdir,
    readFile,
    writeFile,
} from "node:fs/promises";
import path from "node:path";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
    TestCase,
} from "@playwright/test/reporter";
import {
    finalizeCoverage,
    mergeEvidence,
    requireTestInventory,
    runIdentity,
    type CoveragePart,
} from "./merge-coverage";

const inventory = "coverage/inventory.json";
const evidence = "coverage/parts.json";
const blobs = "coverage/blobs";

async function selectParts(root: string): Promise<CoveragePart[]> {
    const latest = new Map<number, { attempt: number; directory: string }>();
    for (const entry of await readdir(root, { withFileTypes: true })) {
        const match = /^web-part-([1-9][0-9]*)-([1-9][0-9]*)$/.exec(entry.name);
        if (!entry.isDirectory() || !match)
            throw new Error(`Invalid web part artifact: ${entry.name}`);
        const index = Number(match[1]);
        const attempt = Number(match[2]);
        if (attempt > (latest.get(index)?.attempt ?? 0))
            latest.set(index, {
                attempt,
                directory: path.join(root, entry.name),
            });
    }
    await mkdir(blobs, { recursive: true });
    const parts = [];
    for (const [index, { directory }] of latest) {
        const part = JSON.parse(
            await readFile(path.join(directory, "part.json"), "utf8"),
        ) as CoveragePart;
        if (part.identity.index !== index)
            throw new Error(`Unexpected identity in web part ${index}`);
        const reports = (await readdir(path.join(directory, "blob"))).filter(
            (file) => file.endsWith(".zip"),
        );
        if (reports.length !== 1)
            throw new Error(`Web part ${index} must provide one blob report`);
        await copyFile(
            path.join(directory, "blob", reports[0]!),
            path.join(blobs, `part-${index}.zip`),
        );
        parts.push(part);
    }
    return parts;
}

export default class CoverageMergeReporter implements Reporter {
    private tests: TestCase[] = [];

    onBegin(_config: FullConfig, suite: Suite): void {
        this.tests = suite.allTests();
    }

    async onEnd(result: FullResult): Promise<void> {
        if (result.status !== "passed")
            throw new Error(
                `Cannot verify web coverage after ${result.status}`,
            );
        const root = process.env.PLAYWRIGHT_COVERAGE_ARTIFACTS;
        if (root) {
            const parts = await selectParts(root);
            const sides = mergeEvidence(parts, runIdentity());
            await writeFile(evidence, JSON.stringify(sides));
            await writeFile(
                inventory,
                JSON.stringify(this.tests.map(({ id }) => id)),
            );
            return;
        }
        const expected = JSON.parse(
            await readFile(inventory, "utf8"),
        ) as string[];
        requireTestInventory(
            expected,
            this.tests.map((test) => {
                const outcome = test.outcome();
                const status = test.results[0]?.status;
                return {
                    id: test.id,
                    outcome:
                        test.results.length === 1 &&
                        (status === "passed" || status === "skipped")
                            ? outcome
                            : "unexpected",
                };
            }),
        );
        await finalizeCoverage(
            JSON.parse(await readFile(evidence, "utf8")) as Parameters<
                typeof finalizeCoverage
            >[0],
        );
        await writeFile("coverage/verified.json", JSON.stringify(expected));
    }
}
