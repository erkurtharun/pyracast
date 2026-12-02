import { writeFile } from "node:fs/promises";
import type { Reporter } from "@playwright/test/reporter";
import { uncountedScripts } from "./coverage-maps";
import {
    browserCoverage,
    browserEntry,
    serverCoverage,
} from "./coverage-options";
import {
    finalizeCoverage,
    scriptRecords,
    type CoveragePartIdentity,
} from "./merge-coverage";

function browserScriptErrors(): string[] {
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
    return errors;
}

export default class CoverageReporter implements Reporter {
    constructor(
        private readonly options: { part?: CoveragePartIdentity } = {},
    ) {}

    async onEnd(): Promise<void> {
        const uncountedScripts = browserScriptErrors();
        if (uncountedScripts.length)
            throw new Error(uncountedScripts.join("; "));
        const browser = await scriptRecords(browserCoverage());
        const server = await scriptRecords(serverCoverage());
        if (this.options.part) {
            await writeFile(
                "coverage/part.json",
                JSON.stringify({
                    identity: this.options.part,
                    browser,
                    server,
                    uncountedScripts,
                }),
            );
            return;
        }
        await finalizeCoverage({ browser, server });
    }
}
