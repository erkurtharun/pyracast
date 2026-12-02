import { existsSync } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import type { Reporter } from "@playwright/test/reporter";
import {
    CoverageReport,
    type CoverageReportOptions,
} from "monocart-coverage-reports";
import {
    combineCoverage,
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
    uncountedScripts,
} from "./coverage-maps";
import {
    authoredSource,
    authoredText,
    baselineCoverage,
    browserCoverage,
    browserEntry,
    combinedCoverage,
    consoleDirectory,
    scriptRecordKey,
    serverCoverage,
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

function checkBrowserScripts(): void {
    const build = {
        description: "that is not this build's output",
        urls: new Set<string>(),
    };
    const repository = {
        description: "that is not the repository's console script",
        urls: new Set<string>(),
    };
    for (const script of uncountedScripts()) {
        const group = browserEntry(script.url) ? build : repository;
        const kind =
            script.observed === null
                ? "whose text the browser did not give"
                : group.description;
        console.log(
            `Browser script ${kind}, not counted: ${JSON.stringify(script)}`,
        );
        if (script.observed !== null && script.executed)
            group.urls.add(script.url);
    }
    const errors = [build, repository]
        .filter(({ urls }) => urls.size)
        .map(
            ({ description, urls }) =>
                `Code ${description} ran in the browser: ${[...urls].join(", ")}`,
        );
    if (errors.length) throw new Error(errors.join("; "));
}

export default class CoverageReporter implements Reporter {
    async onEnd() {
        checkBrowserScripts();
        const browser = await scriptRecords(browserCoverage());
        const server = await scriptRecords(serverCoverage());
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
            throw new Error(
                "LCOV must contain every measured source exactly once",
            );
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
}
