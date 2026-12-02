import argparse
import json
import os
import platform
import pyexpat
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean
from typing import TypedDict

import pytest

DURATIONS = Path("tests/durations.json")
ARTIFACT = re.compile(r"python-part-([1-9][0-9]*)-([1-9][0-9]*)")


def parse_shard(value: str) -> tuple[int, int]:
    index, count = (int(part) for part in value.split("/"))
    if not 1 <= index <= count or count < 2:
        raise ValueError("A shard must be INDEX/COUNT with 1 <= INDEX <= COUNT and COUNT >= 2")
    return index, count


def selected_nodes(
    nodes: list[str], index: int, count: int, *, durations: Path = DURATIONS
) -> list[str]:
    groups: dict[str, list[str]] = defaultdict(list)
    for node in sorted(nodes):
        groups[node.split("::", 1)[0]].append(node)
    timings: dict[str, float] = (
        json.loads(durations.read_text(encoding="utf-8")) if durations.is_file() else {}
    )
    fallback = mean(timings.values()) if timings else 1
    weights = {name: timings.get(name, fallback) for name in groups}
    shards: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for name in sorted(groups, key=lambda name: (-weights[name], name)):
        target = min(range(count), key=lambda slot: (totals[slot], len(shards[slot]), slot))
        shards[target].extend(groups[name])
        totals[target] += weights[name]
    return sorted(shards[index - 1])


def run_identity() -> dict[str, str]:
    # Shards of different attempts of one run combine: a partial re-run repeats only failed shards.
    return {
        "sha": os.environ.get("GITHUB_SHA", "local"),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "platform": platform.system(),
        "python": platform.python_version(),
    }


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    value = os.environ.get("PYRACAST_TEST_SHARD")
    if value is None:
        return
    index, count = parse_shard(value)
    nodes = sorted(item.nodeid for item in items)
    selected = selected_nodes(nodes, index, count, durations=config.rootpath / DURATIONS)
    if not selected:
        raise pytest.UsageError("The test shard is empty")
    selected_set = set(selected)
    deselected = [item for item in items if item.nodeid not in selected_set]
    items[:] = [item for item in items if item.nodeid in selected_set]
    config.hook.pytest_deselected(items=deselected)
    manifest = {
        "index": index,
        "count": count,
        "collected": nodes,
        "selected": selected,
        "identity": run_identity(),
    }
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    output = Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])
    (output / f"collection-{worker}.json").write_text(json.dumps(manifest), encoding="utf-8")


class TestOutcome(TypedDict):
    outcome: str
    reason: str | None


class ShardResults:
    def __init__(self, output: Path) -> None:
        self.output = output
        self.started: set[str] = set()
        self.results: dict[str, TestOutcome] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        node = report.nodeid
        if report.when == "setup":
            if node in self.started:
                self.results[node] = {"outcome": "duplicate", "reason": None}
            self.started.add(node)
        previous = self.results.get(node)
        if previous is not None and previous["outcome"] == "duplicate":
            return
        if report.failed:
            self.results[node] = {
                "outcome": "failed" if report.when == "call" else "error",
                "reason": None,
            }
        elif report.skipped and (
            report.when != "teardown" or (previous is not None and previous["outcome"] == "passed")
        ):
            reason = report.longrepr
            self.results[node] = {
                "outcome": "skipped",
                "reason": str(reason[2]) if isinstance(reason, tuple) else str(reason),
            }
        elif report.when == "call":
            self.results[node] = {"outcome": "passed", "reason": None}

    def pytest_sessionfinish(self) -> None:
        (self.output / "results.json").write_text(json.dumps(self.results), encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    if "PYRACAST_TEST_SHARD" in os.environ and "PYTEST_XDIST_WORKER" not in os.environ:
        config.pluginmanager.register(ShardResults(Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])))


def read_manifest(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Invalid shard manifest: {path}")
    return value


def finish_shard(output: Path) -> None:
    manifests = [read_manifest(path) for path in sorted(output.glob("collection-*.json"))]
    if not manifests or any(manifest != manifests[0] for manifest in manifests):
        raise ValueError("Test workers did not collect the same shard")
    (output / "manifest.json").write_text(json.dumps(manifests[0]), encoding="utf-8")


def newest_shards(root: Path) -> list[Path]:
    found: dict[int, tuple[int, Path]] = {}
    for output in root.glob("python-part-*"):
        match = ARTIFACT.fullmatch(output.name)
        if not match or not output.is_dir():
            raise ValueError(f"Invalid test part artifact: {output.name}")
        index, attempt = map(int, match.groups())
        if index not in found or attempt > found[index][0]:
            found[index] = (attempt, output)
    if not found:
        raise ValueError("No Python part artifacts")
    _, first = found[min(found)]
    count = read_manifest(first / "manifest.json").get("count")
    if type(count) is not int or count < 2:
        raise ValueError(f"Invalid part count in {first.name}")
    for index in range(1, count + 1):
        if index not in found:
            raise ValueError(f"Missing Python part {index}")
        output = found[index][1]
        if read_manifest(output / "manifest.json").get("index") != index:
            raise ValueError(f"Unexpected identity in Python part {index}")
    if len(found) != count:
        raise ValueError("Unexpected Python part artifact")
    return [found[index][1] for index in range(1, count + 1)]


def validate_execution(output: Path, selected: list[str]) -> None:
    results = read_manifest(output / "results.json")
    if sorted(results) != selected:
        raise ValueError(f"{output.name} test results do not match its selection")
    for node, result in results.items():
        if not isinstance(result, dict) or not (
            (result.get("outcome") == "passed" and result.get("reason") is None)
            or (result.get("outcome") == "skipped" and isinstance(result.get("reason"), str))
        ):
            raise ValueError(f"{output.name} has unsuccessful test execution: {node}")


def validate_shards(outputs: list[Path], *, durations: Path = DURATIONS) -> list[Path]:
    manifests = [read_manifest(output / "manifest.json") for output in outputs]
    count = len(outputs)
    if count < 2 or {manifest.get("index") for manifest in manifests} != set(range(1, count + 1)):
        raise ValueError("A complete, unique set of test shards is required")
    collected = manifests[0].get("collected")
    if (
        not isinstance(collected, list)
        or not collected
        or not all(isinstance(node, str) for node in collected)
        or collected != sorted(set(collected))
    ):
        raise ValueError("Invalid collected test inventory")
    coverage_files = []
    execution: list[str] = []
    for output, manifest in zip(outputs, manifests, strict=True):
        index = manifest["index"]
        if (
            type(index) is not int
            or manifest.get("count") != count
            or manifest.get("identity") != run_identity()
            or manifest.get("collected") != collected
        ):
            raise ValueError("Test shard provenance or partition does not match")
        selected = selected_nodes(collected, index, count, durations=durations)
        if manifest.get("selected") != selected:
            raise ValueError("Test shard provenance or partition does not match")
        coverage_file = output / "coverage.dat"
        if not coverage_file.is_file() or not coverage_file.stat().st_size:
            raise ValueError(f"{output.name} test shard has no coverage data")
        validate_execution(output, selected)
        execution.extend(selected)
        coverage_files.append(coverage_file)
    if sorted(execution) != collected:
        raise ValueError("Executed test results do not match the collected test inventory")
    return coverage_files


def durations_from_reports(reports: list[Path], tests: Path) -> dict[str, float]:
    files = {
        ".".join(file.relative_to(tests.parent).with_suffix("").parts): file.as_posix()
        for file in tests.rglob("test_*.py")
    }
    totals: dict[str, float] = defaultdict(float)

    def record(tag: str, attrs: dict[str, str]) -> None:
        if tag != "testcase":
            return
        classname = attrs["classname"]
        while classname not in files and "." in classname:
            classname = classname.rsplit(".", 1)[0]
        filename = attrs.get("file") or files.get(classname)
        if filename is not None:
            totals[filename] += float(attrs["time"])

    def refuse_doctype(*args: object) -> None:
        raise ValueError("JUnit reports must not declare a document type")

    for report in reports:
        parser = pyexpat.ParserCreate()
        parser.StartDoctypeDeclHandler = refuse_doctype
        parser.StartElementHandler = record
        with report.open("rb") as stream:
            parser.ParseFile(stream)
    if not totals:
        raise ValueError("No per-file timings found in the JUnit reports")
    return {name: round(seconds, 3) for name, seconds in sorted(totals.items())}


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh test file durations from JUnit reports.")
    parser.add_argument("reports", type=Path, nargs="+")
    durations = durations_from_reports(parser.parse_args().reports, DURATIONS.parent)
    DURATIONS.write_text(json.dumps(durations, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
