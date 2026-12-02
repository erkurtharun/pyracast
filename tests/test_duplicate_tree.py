from datetime import UTC, datetime, timedelta

import pytest

from scripts.duplicate_tree import Claim, Run, find_duplicate

BASE = "a" * 40
TREE = "b" * 40
OTHER = "c" * 40
NOW = datetime(2026, 12, 3, 15, tzinfo=UTC)
VOTE: Claim = {"number": 52, "base": BASE, "tree": TREE, "run_id": 9002}


@pytest.mark.parametrize(
    (
        "status",
        "conclusion",
        "prefix",
        "run_id",
        "number",
        "base",
        "tree",
        "open_pull",
        "duplicate",
    ),
    [
        ("completed", "success", "tested", 9004, 51, BASE, TREE, True, True),
        ("queued", None, "tree", 9001, 51, BASE, TREE, True, True),
        ("in_progress", None, "tree", 9001, 51, BASE, TREE, True, True),
        ("in_progress", None, "tree", 9003, 51, BASE, TREE, True, False),
        ("in_progress", None, "tree", 9001, 52, BASE, TREE, True, False),
        ("in_progress", None, "tree", 9001, 51, OTHER, TREE, True, False),
        ("in_progress", None, "tree", 9001, 51, BASE, OTHER, True, False),
        ("in_progress", None, "tree", 9001, 51, BASE, TREE, False, False),
        ("completed", "failure", "tree", 9001, 51, BASE, TREE, True, False),
        ("completed", "cancelled", "tree", 9001, 51, BASE, TREE, True, False),
        ("completed", "success", "tested", 9004, 51, BASE, TREE, False, False),
    ],
)
def test_only_an_open_pull_requests_matching_result_or_earlier_active_claim_blocks(
    status: str,
    conclusion: str | None,
    prefix: str,
    run_id: int,
    number: int,
    base: str,
    tree: str,
    open_pull: bool,
    duplicate: bool,
) -> None:
    other: Run = {
        "id": run_id,
        "status": status,
        "conclusion": conclusion,
        "run_attempt": 2,
        "updated_at": (NOW - timedelta(minutes=15)).isoformat(),
        "artifacts": [
            {"name": f"pr-{prefix}-{number}-{base}-{tree}-2", "expired": False},
        ],
    }

    assert find_duplicate(VOTE, [other], {number, 52} if open_pull else {52}, NOW) == (
        (number, run_id) if duplicate else None
    )


def test_a_passing_run_needs_a_recent_record_of_its_latest_attempt() -> None:
    other: Run = {
        "id": 9001,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 2,
        "updated_at": (NOW - timedelta(hours=24, seconds=1)).isoformat(),
        "artifacts": [
            {"name": f"pr-tested-51-{BASE}-{TREE}-2", "expired": False},
        ],
    }

    assert find_duplicate(VOTE, [other], {51, 52}, NOW) is None
    other["updated_at"] = (NOW - timedelta(minutes=1)).isoformat()
    other["run_attempt"] = 3
    assert find_duplicate(VOTE, [other], {51, 52}, NOW) is None


def test_an_active_run_keeps_its_claim_when_only_later_jobs_rerun() -> None:
    other: Run = {
        "id": 9001,
        "status": "in_progress",
        "conclusion": None,
        "run_attempt": 2,
        "updated_at": NOW.isoformat(),
        "artifacts": [
            {"name": f"pr-tree-51-{BASE}-{TREE}-1", "expired": False},
        ],
    }

    assert find_duplicate(VOTE, [other], {51, 52}, NOW) == (51, 9001)
    other["artifacts"][0]["expired"] = True
    assert find_duplicate(VOTE, [other], {51, 52}, NOW) is None
