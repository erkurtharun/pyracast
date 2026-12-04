import json
import os
import platform
import re
from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import TypedDict, cast

import pytest
from coverage import CoverageData, CoverageException

DURATIONS = Path("tests/support/test-durations.json")
ARTIFACT = re.compile(r"python-part-([1-9][0-9]*)")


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
    first_part_extra = timings.pop("first_part_extra", 0.0)
    known = groups.keys() & timings.keys()
    measured_count = sum(len(groups[name]) for name in known)
    seconds_per_test = (
        sum(timings[name] for name in sorted(known)) / measured_count if measured_count else 1.0
    )
    weights = {
        name: timings.get(name, len(group) * seconds_per_test) for name, group in groups.items()
    }
    shards: list[list[str]] = [[] for _ in range(count)]
    totals = [first_part_extra, *([0.0] * (count - 1))]
    for name in sorted(groups, key=lambda name: (-weights[name], name)):
        target = min(range(count), key=lambda slot: (totals[slot], slot))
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
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    output = Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])
    (output / f"collection-{worker}.json").write_text(json.dumps(manifest), encoding="utf-8")


class TestOutcome(TypedDict):
    outcome: str
    reason: str | None
    seconds: float


class ShardResults:
    def __init__(self, output: Path) -> None:
        self.output = output
        self.results: dict[str, TestOutcome] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        node = report.nodeid
        previous = self.results.get(node)
        if previous is None:
            previous = self.results[node] = {
                "outcome": "incomplete",
                "reason": None,
                "seconds": 0.0,
            }
        elif report.when == "setup":
            previous.update({"outcome": "duplicate", "reason": None})
        previous["seconds"] += report.duration
        if previous["outcome"] == "duplicate":
            return
        if report.failed:
            crash = getattr(report.longrepr, "reprcrash", None)
            message = getattr(crash, "message", None) or str(report.longrepr)
            brief = message.split("\n", 1)[0].replace("\r", " ")[:300]
            print(f"\nPython shard failed [{report.when}] {node}: {brief}", flush=True)
            previous.update(
                {"outcome": "failed" if report.when == "call" else "error", "reason": None}
            )
        elif report.skipped and previous["outcome"] in {"incomplete", "awaiting teardown"}:
            reason = report.longrepr
            previous.update(
                {
                    "outcome": "skipped",
                    "reason": str(reason[2]) if isinstance(reason, tuple) else str(reason),
                }
            )
        elif report.when == "call" and previous["outcome"] == "incomplete":
            previous["outcome"] = "awaiting teardown"
        elif report.when == "teardown" and previous["outcome"] == "awaiting teardown":
            previous["outcome"] = "passed"

    def pytest_sessionfinish(self) -> None:
        (self.output / "results.json").write_text(json.dumps(self.results), encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    if "PYRACAST_TEST_SHARD" in os.environ and not hasattr(config, "workerinput"):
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


def downloaded_shards(root: Path) -> list[Path]:
    found: dict[int, Path] = {}
    for output in sorted(root.iterdir()):
        match = ARTIFACT.fullmatch(output.name)
        if not match or not output.is_dir():
            raise ValueError(f"Invalid test part artifact: {output.name}")
        index = int(match[1])
        if read_manifest(output / "manifest.json").get("index") != index:
            raise ValueError(f"Unexpected identity in Python part {index}")
        found[index] = output
    if not found:
        raise ValueError("No Python part artifacts")
    first = found[min(found)]
    count = read_manifest(first / "manifest.json").get("count")
    if type(count) is not int or count < 2:
        raise ValueError(f"Invalid part count in {first.name}")
    if foreign := sorted(index for index in found if index > count):
        raise ValueError(f"Unexpected Python parts: {foreign}")
    for index in range(1, count + 1):
        if index not in found:
            raise ValueError(f"Missing Python part {index}")
    return [found[index] for index in range(1, count + 1)]


def validate_execution(
    output: Path, selected: list[str], execution: dict[str, TestOutcome]
) -> None:
    results = read_manifest(output / "results.json")
    missing = sorted(set(selected) - results.keys())
    foreign = sorted(results.keys() - set(selected))
    repeated = sorted(results.keys() & execution.keys())
    if missing or foreign or repeated:
        raise ValueError(
            f"{output.name} test results differ from its selection. "
            f"Not run: {missing}. Run twice: {repeated}. Unexpected: {foreign}."
        )
    for node, result in results.items():
        if not isinstance(result, dict) or not (
            (result.get("outcome") == "passed" and result.get("reason") is None)
            or (result.get("outcome") == "skipped" and isinstance(result.get("reason"), str))
        ):
            raise ValueError(f"{output.name} has unsuccessful test execution: {node}")
        seconds = result.get("seconds")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not isfinite(seconds)
            or seconds < 0
        ):
            raise ValueError(f"{output.name} has invalid elapsed seconds: {node}")
        execution[node] = cast("TestOutcome", result)


@dataclass(frozen=True)
class ShardEvidence:
    files: list[Path]
    results: dict[str, TestOutcome]

    def durations(self, first_part_extra: float) -> dict[str, float]:
        totals: dict[str, float] = defaultdict(float)
        for node, outcome in self.results.items():
            totals[node.split("::", 1)[0]] += outcome["seconds"]
        return {
            "first_part_extra": first_part_extra,
            **{name: round(seconds, 3) for name, seconds in sorted(totals.items())},
        }


def part_coverage(output: Path) -> Path:
    path = output / "coverage.dat"
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"{output.name} test shard has no coverage data")
    data = CoverageData(basename=str(path), read_only=True)
    try:
        data.read()
        files = data.measured_files()
        if not files or not data.has_arcs():
            raise ValueError(f"{output.name} test shard has no measured branch coverage data")
        for file in files:
            data.arcs(file)
    except CoverageException as error:
        raise ValueError(
            f"{output.name} test shard has unreadable coverage data: {error}"
        ) from error
    finally:
        data.close(force=True)
    return path


def validate_shards(
    outputs: list[Path], *, durations: Path = DURATIONS, inventory: list[str] | None = None
) -> ShardEvidence:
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
    if inventory is not None and collected != inventory:
        difference = sorted(set(collected) ^ set(inventory))
        raise ValueError(f"Shards differ from the independent collection: {difference}")
    coverage_files = []
    execution: dict[str, TestOutcome] = {}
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
        coverage_files.append(part_coverage(output))
        validate_execution(output, selected, execution)
    if sorted(execution) != collected:
        raise ValueError("Executed test results do not match the collected test inventory")
    return ShardEvidence(coverage_files, execution)
