import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, realpathSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { coverageLockPort } from "../tests/support/server.ts";
import { holdCoverageLock } from "./coverage-lock.mjs";

async function combine(artifacts) {
    if (!artifacts)
        throw new Error("Supply the directory of downloaded web parts");
    const webRoot = path.resolve(import.meta.dirname, "..");
    if (
        realpathSync(".") === realpathSync(webRoot) &&
        !(await holdCoverageLock(coverageLockPort))
    )
        throw new Error(
            `Another coverage process holds port ${coverageLockPort}`,
        );

    const root = path.resolve(artifacts);
    rmSync("coverage", { recursive: true, force: true });
    mkdirSync("coverage");
    const env = { ...process.env, COVERAGE_PARTS: root };
    delete env.PLAYWRIGHT_COVERAGE;
    delete env.NODE_V8_COVERAGE;
    const reporter = fileURLToPath(
        new URL("./coverage-inventory-reporter.ts", import.meta.url),
    );
    const playwright = path.resolve(
        import.meta.dirname,
        "../node_modules/@playwright/test/cli.js",
    );
    const listed = spawnSync(
        process.execPath,
        [playwright, "test", "--list", `--reporter=${reporter}`],
        { env, stdio: "inherit" },
    );
    if (listed.error) throw listed.error;
    if (listed.status !== 0)
        throw new Error("Could not collect the web test list");
    if (!existsSync("coverage/verified"))
        throw new Error("Web coverage evidence was not verified");
}

try {
    await combine(process.argv[2]);
} catch (error) {
    console.error(error);
    process.exitCode = 1;
}
