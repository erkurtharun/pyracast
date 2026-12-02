import { existsSync } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import {
    CoverageReport,
    type CoverageReportOptions,
} from "monocart-coverage-reports";
import {
    combineCoverage,
    mergeScriptRecords,
    executed,
    withoutFallback,
    type CoverageMap,
    type ScriptRecords,
} from "./coverage-combine";
import {
    coverageFigures,
    coverageShortfalls,
    frontendSourcePrefix,
    lcovUnder,
    type Floor,
} from "./coverage-floor";
import {
    baselineEntries,
    convertedText,
    measuredSources,
} from "./coverage-maps";
import {
    authoredSource,
    authoredText,
    baselineCoverage,
    combinedCoverage,
    consoleDirectory,
    scriptRecordKey,
} from "./coverage-options";

export async function scriptRecords(
    options: CoverageReportOptions,
): Promise<ScriptRecords> {
    await new CoverageReport(options).generate();
    const file = path.join(options.outputDir!, "coverage-final.json");
    const converted = existsSync(file)
        ? (JSON.parse(await readFile(file, "utf8")) as CoverageMap)
        : {};
    const records: ScriptRecords = {};
    for (const [key, coverage] of Object.entries(converted)) {
        const [source, script] = scriptRecordKey(key)!;
        (records[source] ??= {})[script] = authoredSource(source)
            ? withoutFallback(coverage, convertedText(authoredText(source)!))
            : coverage;
    }
    return records;
}

function ran(records: ScriptRecords): boolean {
    return Object.entries(records).some(
        ([source, scripts]) =>
            authoredSource(source) && Object.values(scripts).some(executed),
    );
}

async function baselineRecords(sources: string[]): Promise<ScriptRecords> {
    const options = baselineCoverage();
    const entries = baselineEntries(sources);
    if (entries.length) await new CoverageReport(options).add(entries);
    return scriptRecords(options);
}

type CoverageSides = { browser: ScriptRecords; server: ScriptRecords };

export type CoverageRunIdentity = {
    sha: string;
    runId: string;
    buildId: string;
};

export type CoveragePartIdentity = CoverageRunIdentity & {
    index: number;
    count: number;
};
export type CoveragePart = CoverageSides & {
    identity: CoveragePartIdentity;
    uncountedScripts: string[];
};

export function runIdentity(): CoverageRunIdentity {
    const {
        GITHUB_SHA: sha,
        GITHUB_RUN_ID: runId,
        COVERAGE_BUILD_ARTIFACT: buildId,
    } = process.env;
    if (!sha || !runId || !buildId)
        throw new Error(
            "Coverage parts require a commit, run and build artifact",
        );
    return { sha, runId, buildId };
}

export function partIdentity(shard: string): CoveragePartIdentity {
    const [index, count] = shard.split("/").map(Number);
    if (!index || !count || count < 2 || index > count)
        throw new Error("Invalid coverage part");
    return { ...runIdentity(), index, count };
}

export function mergeEvidence(
    parts: CoveragePart[],
    expected: CoverageRunIdentity,
): CoverageSides {
    const count = parts[0]?.identity.count;
    if (!count || !Number.isSafeInteger(count) || count < 2)
        throw new Error("Missing a valid web part count");
    const found = new Set<number>();
    for (const { identity, uncountedScripts } of parts) {
        const { index } = identity;
        if (
            !Number.isSafeInteger(index) ||
            index < 1 ||
            index > count ||
            found.has(index)
        )
            throw new Error(`Unexpected or repeated web part ${index}`);
        if (
            identity.count !== count ||
            identity.sha !== expected.sha ||
            identity.runId !== expected.runId ||
            identity.buildId !== expected.buildId
        )
            throw new Error(
                `Web part ${index} belongs to a different run, build or partition`,
            );
        if (uncountedScripts.length)
            throw new Error(uncountedScripts.join("; "));
        found.add(index);
    }
    for (let index = 1; index <= count; index += 1) {
        if (!found.has(index)) throw new Error(`Missing web part ${index}`);
    }
    return {
        browser: mergeScriptRecords(parts.map((part) => part.browser)),
        server: mergeScriptRecords(parts.map((part) => part.server)),
    };
}

type Result = { id: string; outcome: string };

export function requireTestInventory(
    expected: string[],
    results: Result[],
): void {
    const missing = new Set(expected);
    if (!missing.size || missing.size !== expected.length)
        throw new Error("The web test list is empty or contains repeats");
    for (const { id, outcome } of results) {
        if (!missing.delete(id))
            throw new Error(`Unexpected or repeated web test: ${id}`);
        if (outcome !== "expected" && outcome !== "skipped")
            throw new Error(`Unsuccessful web test: ${id}`);
    }
    if (missing.size)
        throw new Error(`Missing web tests: ${[...missing].join(", ")}`);
}

export async function finalizeCoverage({
    browser,
    server,
}: CoverageSides): Promise<void> {
    const idle = Object.entries({ browser, "Next server": server })
        .filter(([, records]) => !ran(records))
        .map(([side]) => side);
    if (idle.length)
        throw new Error(
            `No mapped execution of an authored source in the coverage of: ${idle.join(", ")}`,
        );
    const sources = measuredSources();
    const baseline = await baselineRecords(sources);
    const { coverage, statistics } = combineCoverage({
        sources,
        browser,
        server,
        baseline,
    });
    const report = new CoverageReport(combinedCoverage());
    await report.add(coverage);
    await report.generate();
    const lcov = (await readFile("coverage/lcov.info", "utf8")).replace(
        /^SF:(.+)$/gm,
        (_, file: string) => `SF:${file.trim().replaceAll("\\", "/")}`,
    );
    await writeFile("coverage/lcov.info", lcov);
    const measured = lcov
        .split("\n")
        .filter((line) => line.startsWith("SF:"))
        .map((line) => line.slice(3).trim());
    const unique = new Set(measured);
    if (
        measured.length !== unique.size ||
        measured.length !== sources.length ||
        sources.some((file) => !unique.has(file))
    ) {
        throw new Error("LCOV must contain every measured source exactly once");
    }
    console.log(
        `Measured frontend coverage: ${JSON.stringify(coverageFigures(lcovUnder(lcov, frontendSourcePrefix)))}`,
    );
    console.log(
        `Measured console script coverage: ${JSON.stringify(coverageFigures(lcovUnder(lcov, `${consoleDirectory}/`)))}`,
    );
    console.log(`Coverage union statistics: ${JSON.stringify(statistics)}`);
    const floor = JSON.parse(
        await readFile("coverage-floor.json", "utf8"),
    ) as Floor;
    const shortfalls = coverageShortfalls(lcov, floor);
    if (shortfalls.length)
        throw new Error(`Frontend coverage fell: ${shortfalls.join("; ")}`);
}
