import json
from pathlib import Path

import pytest

from scripts.same_tree import main


@pytest.mark.parametrize(
    ("run_id", "pull", "status", "conclusion", "base_ref", "expected"),
    [
        (99, 8, "queued", None, "main", 1),
        (99, 8, "in_progress", None, "main", 1),
        (99, 8, "completed", "success", "main", 1),
        (99, 8, "completed", "success", "pr/A", 0),
        (99, 8, "completed", "failure", "main", 0),
        (99, 8, "completed", "cancelled", "main", 0),
        (99, 7, "completed", "success", "main", 0),
        (101, 8, "completed", "success", "main", 0),
    ],
)
def test_only_earlier_active_or_passed_runs_of_another_pull_request_block(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    run_id: int,
    pull: int,
    status: str,
    conclusion: str | None,
    base_ref: str,
    expected: int,
) -> None:
    facts = tmp_path / "facts.json"
    facts.write_text(
        json.dumps(
            {
                "current": {"number": 7, "run_id": 100, "base_ref": "main"},
                "runs": [
                    {
                        "id": run_id,
                        "pulls": [pull],
                        "status": status,
                        "conclusion": conclusion,
                        "base_ref": base_ref,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert main(facts) == expected
    assert capsys.readouterr().out == (
        f"Pull request #{pull} already checks this tree in CI run {run_id}.\n" if expected else ""
    )


@pytest.mark.parametrize(
    "facts",
    [
        None,
        "not JSON",
        '{"error":"API unavailable"}',
        '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
        '"runs":[{"id":99,"status":"queued","pulls":[]}]}',
    ],
)
def test_unreadable_tree_facts_warn_and_allow_ci(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], facts: str | None
) -> None:
    path = tmp_path / "facts.json"
    if facts is not None:
        path.write_text(facts, encoding="utf-8")
    assert main(path) == 0
    assert "::warning::Could not check earlier runs of this tree" in capsys.readouterr().out


@pytest.mark.parametrize("missing_base", ["current", "earlier"])
def test_missing_pull_request_base_ref_warns_and_allows_ci(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing_base: str
) -> None:
    current = {"number": 7, "run_id": 100, "base_ref": "main"}
    earlier = {
        "id": 99,
        "pulls": [8],
        "status": "completed",
        "conclusion": "success",
        "base_ref": "main",
    }
    (current if missing_base == "current" else earlier).pop("base_ref")
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"current": current, "runs": [earlier]}), encoding="utf-8")

    assert main(facts) == 0
    assert "::warning::Could not check earlier runs of this tree" in capsys.readouterr().out
