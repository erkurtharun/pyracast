import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync, rmSync } from "node:fs";
import path from "node:path";
import {
    coverageLockPort,
    coverageRunVariable,
} from "../tests/support/server.ts";
import { holdCoverageLock } from "./coverage-lock.mjs";

const webDir = path.resolve(import.meta.dirname, "..");
const outputDir = path.join(webDir, "coverage");
if (path.dirname(outputDir) !== webDir)
    throw new Error("Invalid coverage directory");
const args = process.argv.slice(2);
const playwright = "node_modules/@playwright/test/cli.js";

function run(script, scriptArgs, env) {
    return new Promise((resolve, reject) => {
        spawn(process.execPath, [script, ...scriptArgs], {
            cwd: webDir,
            stdio: "inherit",
            env,
        })
            .on("error", reject)
            .on("exit", (code) => resolve(code ?? 1));
    });
}

async function merge(artifacts) {
    if (!artifacts)
        throw new Error("Supply the directory of downloaded web parts");
    rmSync(outputDir, { recursive: true, force: true });
    const env = { ...process.env, NEXT_DIST_DIR: ".next-coverage" };
    delete env.PLAYWRIGHT_COVERAGE;
    delete env.PLAYWRIGHT_COVERAGE_ARTIFACTS;
    const reporter = "--reporter=./testing/coverage-merge-reporter.ts";
    const listed = await run(playwright, ["test", "--list", reporter], {
        ...env,
        PLAYWRIGHT_COVERAGE_ARTIFACTS: path.resolve(artifacts),
    });
    if (listed) return listed;
    const merged = await run(
        playwright,
        ["merge-reports", reporter, "coverage/blobs"],
        env,
    );
    return (
        merged || (existsSync(path.join(outputDir, "verified.json")) ? 0 : 1)
    );
}

const [mode, ...modeArgs] = args;
const buildOnly = mode === "--build-only";
const prebuilt = mode === "--prebuilt";
const testArgs = prebuilt ? modeArgs : args;
const shardArg = testArgs.findIndex((arg) => /^--shard($|=)/.test(arg));
const shard =
    shardArg < 0
        ? undefined
        : testArgs[shardArg].includes("=")
          ? testArgs[shardArg].split("=")[1]
          : testArgs[shardArg + 1];
if (mode === "--merge") {
    process.exitCode = await merge(...modeArgs);
} else if (args.some((arg) => /^--ui($|=|-)/.test(arg))) {
    console.error(
        "The coverage run refuses Playwright UI mode: it collects the server's coverage and reports once, after the whole run.",
    );
    process.exitCode = 2;
} else if (
    prebuilt !== shardArg >= 0 ||
    (prebuilt && !/^[1-9]\d*\/[1-9]\d*$/.test(shard ?? ""))
) {
    console.error("Coverage parts require --prebuilt and --shard i/N");
    process.exitCode = 2;
} else if (!(await holdCoverageLock(coverageLockPort))) {
    console.error(
        `Port ${coverageLockPort} on 127.0.0.1 is taken: another coverage run on this machine holds it, and the coverage server's ports are shared by all of them.`,
    );
    process.exitCode = 2;
} else {
    const env = {
        ...process.env,
        PLAYWRIGHT_COVERAGE: "1",
        NEXT_DIST_DIR: ".next-coverage",
        [coverageRunVariable]: randomUUID(),
    };
    delete env.NODE_V8_COVERAGE;
    delete env.PLAYWRIGHT_COVERAGE_PART;
    if (shard) env.PLAYWRIGHT_COVERAGE_PART = shard;
    rmSync(outputDir, { recursive: true, force: true });
    const built = prebuilt
        ? 0
        : await run("node_modules/next/dist/bin/next", ["build"], env);
    process.exitCode =
        built ||
        (buildOnly ? 0 : await run(playwright, ["test", ...testArgs], env));
}
