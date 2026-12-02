import json
import os
import re
import subprocess
import sys
from html import unescape
from pathlib import Path

import pytest

from scripts import check
from scripts.pytest_shard import (
    durations_from_reports,
    finish_shard,
    parse_shard,
    read_manifest,
    run_identity,
    selected_nodes,
    validate_shards,
)


def test_coverage_xml_resolves_each_package_initializer_to_one_source(tmp_path: Path) -> None:
    configuration = Path(__file__).resolve().parents[1] / "pyproject.toml"
    files = ["src/pyracast/__init__.py", "deploy/__init__.py"]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text("ready = True\n", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os\nfrom coverage import Coverage\n"
            "measurement = Coverage(config_file=os.environ['PYRACAST_COVERAGE_CONFIG'], "
            "data_file=None)\n"
            "data = measurement.get_data()\n"
            "try:\n"
            "    data.add_lines({'src/pyracast/__init__.py': {1}, 'deploy/__init__.py': {1}})\n"
            "    measurement.xml_report(outfile='coverage.xml')\n"
            "finally:\n"
            "    data.close(force=True)\n",
        ],
        cwd=tmp_path,
        env=os.environ | {"PYRACAST_COVERAGE_CONFIG": str(configuration)},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    xml = (tmp_path / "coverage.xml").read_text(encoding="utf-8")
    filenames = re.findall(r'filename="([^"]+)"', xml)
    roots = [tmp_path / unescape(source) for source in re.findall(r"<source>([^<]+)</source>", xml)]
    resolved = [
        {(root / name).resolve() for root in roots if (root / name).is_file()} for name in filenames
    ]
    assert len(filenames) == len(files)
    assert all(len(paths) == 1 for paths in resolved)
    assert set.union(*resolved) == {(tmp_path / name).resolve() for name in files}


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/1", "one/two", "1/2/3"])
def test_invalid_shard_configuration_is_rejected(value: str) -> None:
    with pytest.raises(ValueError, match=r"shard|literal|unpack"):
        parse_shard(value)


def test_partition_is_complete_deterministic_and_keeps_modules_together() -> None:
    nodes = [f"tests/{file}.py::test_{index}" for file in "abcd" for index in range(3)]
    first = selected_nodes(nodes, 1, 2)
    second = selected_nodes(list(reversed(nodes)), 2, 2)
    assert not set(first) & set(second)
    assert sorted(first + second) == sorted(nodes)
    assert first == selected_nodes(list(reversed(nodes)), 1, 2)
    assert len(first) == len(second)
    for file in "abcd":
        assert (
            sum(
                any(node.startswith(f"tests/{file}.py::") for node in shard)
                for shard in (first, second)
            )
            == 1
        )


def test_shard_inventory_excludes_browser_modules(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[1]
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = browser\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        '        if item.path.stem == "test_browser":\n'
        '            item.add_marker("browser")\n',
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "browser"):
        (tmp_path / f"test_{name}.py").write_text("def test_example(): pass\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.pytest_shard",
            "-m",
            "not browser",
            "-q",
        ],
        cwd=tmp_path,
        env=os.environ
        | {
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTHONPATH": str(project),
            "PYRACAST_TEST_SHARD": "1/2",
            "PYRACAST_TEST_SHARD_OUTPUT": str(tmp_path),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    finish_shard(tmp_path)
    assert read_manifest(tmp_path / "manifest.json")["collected"] == [
        "test_alpha.py::test_example",
        "test_beta.py::test_example",
    ]


def test_partition_balances_file_durations_and_estimates_unmeasured_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests").mkdir()
    durations = {"tests/a.py": 90, "tests/b.py": 55, "tests/c.py": 35, "tests/d.py": 20}
    (tmp_path / "tests/durations.json").write_text(json.dumps(durations), encoding="utf-8")
    nodes = [f"tests/{file}.py::test_{index}" for file in "abcde" for index in range(2)]

    parts = [selected_nodes(nodes, index, 2) for index in (1, 2)]

    assert sorted(parts[0] + parts[1]) == nodes
    assert parts == [selected_nodes(nodes[::-1], index, 2) for index in (1, 2)]
    files = [{node.split("::", 1)[0] for node in part} for part in parts]
    assert files == [{"tests/a.py", "tests/c.py"}, {"tests/b.py", "tests/d.py", "tests/e.py"}]
    estimate = sum(durations.values()) / len(durations)
    assert max(sum(durations.get(file, estimate) for file in part) for part in files) <= (
        (sum(durations.values()) + estimate) / len(parts) + max(durations.values())
    )


def write_shard(root: Path, index: int, nodes: list[str]) -> Path:
    output = root / str(index)
    output.mkdir()
    manifest = {
        "index": index,
        "count": 2,
        "identity": run_identity(),
        "collected": nodes,
        "selected": selected_nodes(nodes, index, 2),
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (output / "results.json").write_text(
        json.dumps(
            {
                node: {"outcome": "passed", "reason": None}
                for node in selected_nodes(nodes, index, 2)
            }
        ),
        encoding="utf-8",
    )
    (output / "coverage.dat").write_bytes(b"coverage")
    return output


def test_combining_checks_each_executed_test_against_its_selection(tmp_path: Path) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None}
    skipped = {"outcome": "skipped", "reason": "environment unavailable"}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    second = outputs[1] / "results.json"
    second.write_text(json.dumps({nodes[1]: skipped}), encoding="utf-8")

    assert validate_shards(outputs) == [output / "coverage.dat" for output in outputs]


@pytest.mark.parametrize("defect", ["missing", "duplicate", "failed", "errored"])
def test_combining_rejects_an_incomplete_or_unsuccessful_execution(
    tmp_path: Path, defect: str
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    results = {
        "missing": {},
        "duplicate": {nodes[0]: passed, nodes[1]: passed},
        "failed": {nodes[1]: {"outcome": "failed", "reason": None}},
        "errored": {nodes[1]: {"outcome": "error", "reason": None}},
    }
    (outputs[1] / "results.json").write_text(json.dumps(results[defect]), encoding="utf-8")

    with pytest.raises(ValueError, match=r"test (results|execution)"):
        validate_shards(outputs)


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "overlap", "inventory", "identity", "run", "coverage"]
)
def test_aggregate_rejects_incomplete_or_unrelated_shards(tmp_path: Path, defect: str) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    manifest = read_manifest(outputs[1] / "manifest.json")
    if defect == "missing":
        outputs.pop()
    elif defect == "duplicate":
        outputs[1] = outputs[0]
    elif defect == "overlap":
        manifest["selected"] = nodes
    elif defect == "inventory":
        manifest["collected"] = ["tests/c.py::test_unexpected"]
    elif defect == "identity":
        manifest["identity"] = {**run_identity(), "sha": "another-commit"}
    elif defect == "run":
        manifest["identity"] = {**run_identity(), "run_id": "another-run"}
    else:
        (outputs[1] / "coverage.dat").unlink()
    if defect not in {"missing", "duplicate"}:
        (outputs[1] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=r"shard|inventory"):
        validate_shards(outputs)


def test_shards_from_different_attempts_of_one_run_combine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_RUN_ID", "7001")
    outputs = []
    for index, attempt in ((1, "1"), (2, "2")):
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", attempt)
        outputs.append(write_shard(tmp_path, index, nodes))

    assert validate_shards(outputs) == [output / "coverage.dat" for output in outputs]


@pytest.mark.parametrize(
    "defect", ["missing part", "missing coverage", "different inventory", None]
)
def test_downloaded_shards_use_the_latest_attempt_and_require_complete_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    defect: str | None,
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    earlier = write_shard(tmp_path, 1, nodes).rename(tmp_path / "python-part-1-1")
    newest = write_shard(tmp_path, 1, nodes).rename(tmp_path / "python-part-1-2")
    second = write_shard(tmp_path, 2, nodes).rename(tmp_path / "python-part-2-1")
    (earlier / "coverage.dat").unlink()
    for output, node in ((earlier, nodes[0]), (newest, nodes[0]), (second, nodes[1])):
        (output / "results.json").write_text(
            json.dumps({node: {"outcome": "passed", "reason": None}}), encoding="utf-8"
        )
    inventory = tmp_path / "inventory.json"
    expected = [*nodes, "tests/c.py::test_third"] if defect == "different inventory" else nodes
    inventory.write_text(json.dumps(expected), encoding="utf-8")
    if defect == "missing part":
        second.rename(tmp_path / "undelivered")
    elif defect == "missing coverage":
        (second / "coverage.dat").unlink()
    commands: list[list[str]] = []

    def record(stages: list[check.Stage], root: Path, environment: dict[str, str]) -> int:
        commands.extend(command for _, command in stages)
        return 0

    monkeypatch.setattr(check, "run_stages", record)

    code = check.main(["--combine-shards", str(tmp_path), "--collection", str(inventory)])

    if defect is None:
        assert code == 0
        assert commands[0][-2:] == [str(newest / "coverage.dat"), str(second / "coverage.dat")]
    else:
        assert code == 2
        assert commands == []
        expected_message = {
            "missing part": "part 2",
            "missing coverage": "no coverage data",
            "different inventory": "static collection",
        }[defect]
        assert expected_message in capsys.readouterr().err


def test_workers_with_different_collections_cannot_publish_a_manifest(tmp_path: Path) -> None:
    (tmp_path / "collection-gw0.json").write_text('{"selected": ["a"]}', encoding="utf-8")
    (tmp_path / "collection-gw1.json").write_text('{"selected": ["b"]}', encoding="utf-8")
    with pytest.raises(ValueError, match="same shard"):
        finish_shard(tmp_path)
    assert not (tmp_path / "manifest.json").exists()


def test_file_durations_add_cases_from_old_and_current_junit_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    tests = Path("tests")
    tests.mkdir()
    (tests / "test_first.py").touch()
    first = tmp_path / "first.xml"
    second = tmp_path / "second.xml"
    first.write_text(
        '<testsuite><testcase classname="tests.test_first.Sample" time="1.75"/></testsuite>',
        encoding="utf-8",
    )
    second.write_text(
        '<testsuite><testcase file="tests/test_first.py" classname="tests.test_first" time="2.25"/>'
        '<testcase file="tests/test_second.py" classname="tests.test_second" time="0.4"/>'
        "</testsuite>",
        encoding="utf-8",
    )

    assert durations_from_reports([first, second], tests) == {
        "tests/test_first.py": 4.0,
        "tests/test_second.py": 0.4,
    }
    first.write_text("<!DOCTYPE testsuite><testsuite/>", encoding="utf-8")
    with pytest.raises(ValueError, match="document type"):
        durations_from_reports([first], tests)
    first.write_text("<testsuite/>", encoding="utf-8")
    with pytest.raises(ValueError, match="No per-file timings"):
        durations_from_reports([first], tests)


def test_check_script_keeps_its_direct_entrypoint() -> None:
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "scripts/check.py", "--help"],
        cwd=project,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--combine-shards" in result.stdout


def test_real_xdist_shards_merge_at_the_unchanged_project_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = Path(__file__).resolve().parents[1]
    outer_data = tmp_path / "outer.dat"
    outer_data.write_bytes(b"outer coverage must be preserved")
    monkeypatch.setenv("COVERAGE_FILE", str(outer_data))
    (tmp_path / "scripts").mkdir()
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts" / "check.py"))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.coverage.run]\nbranch = true\nrelative_files = true\nsource = ["sample"]\n'
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    (tmp_path / "sample.py").write_text(
        "def choose(value):\n    if value:\n        return 1\n    return 2\n",
        encoding="utf-8",
    )
    for name, value, expected in (("a", True, 1), ("b", False, 2)):
        (tmp_path / f"test_{name}.py").write_text(
            "from sample import choose\ndef test_choice():\n"
            f"    assert choose({value}) == {expected}\n",
            encoding="utf-8",
        )
    environment = os.environ.copy()
    environment.pop("PYTEST_ADDOPTS", None)
    for name in list(environment):
        if name.startswith(("COV_CORE_", "COVERAGE_")):
            environment.pop(name)
    environment.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONPATH=str(project))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    collection = tmp_path / "inventory.json"
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "scripts.pytest_inventory", "--collect-only"],
        cwd=tmp_path,
        env=environment | {"PYRACAST_TEST_INVENTORY": str(collection)},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert json.loads(collection.read_text(encoding="utf-8")) == [
        "test_a.py::test_choice",
        "test_b.py::test_choice",
    ]
    outputs = []
    for index in (1, 2):
        output = tmp_path / f"python-part-{index}-1"
        output.mkdir()
        environment.update(
            PYRACAST_TEST_SHARD=f"{index}/2",
            PYRACAST_TEST_SHARD_OUTPUT=str(output),
            COVERAGE_FILE=str(output / "coverage.dat"),
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "pytest_cov",
                "-p",
                "xdist.plugin",
                "-p",
                "scripts.pytest_shard",
                "-n",
                "2",
                "--cov=sample",
                "--cov-report=",
                "--cov-fail-under=0",
                "-q",
            ],
            cwd=tmp_path,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        finish_shard(output)
        outputs.append(output)
    assert len(validate_shards(outputs)) == 2
    # A valid inventory cannot conceal missing executed coverage from one shard.
    full_data = (outputs[1] / "coverage.dat").read_bytes()
    (outputs[1] / "coverage.dat").write_bytes((outputs[0] / "coverage.dat").read_bytes())
    arguments = ["--combine-shards", str(tmp_path), "--collection", str(collection)]
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / "combined.dat"))
    assert check.main(arguments) == 2
    assert not (tmp_path / "coverage.xml").exists()
    (outputs[1] / "coverage.dat").write_bytes(full_data)
    assert check.main(arguments) == 0
    assert (tmp_path / "coverage.xml").is_file()
    assert outer_data.read_bytes() == b"outer coverage must be preserved"
