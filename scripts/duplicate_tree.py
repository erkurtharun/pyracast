import json
import re
import sys
from collections.abc import Sequence, Set
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict


class Claim(TypedDict):
    number: int
    base: str
    tree: str
    run_id: int


class Artifact(TypedDict):
    name: str
    expired: bool


class Run(TypedDict):
    id: int
    status: str
    conclusion: str | None
    run_attempt: int
    updated_at: str
    artifacts: list[Artifact]


def find_duplicate(
    current: Claim, candidates: Sequence[Run], open_pulls: Set[int], now: datetime
) -> tuple[int, int] | None:
    matching = re.compile(
        rf"pr-(tested|tree)-([1-9][0-9]*)-{re.escape(current['base'])}-"
        rf"{re.escape(current['tree'])}-([1-9][0-9]*)"
    )
    for run in sorted(candidates, key=lambda candidate: candidate["id"]):
        run_id = run["id"]
        active_claim = run["status"] in {"queued", "in_progress"} and run_id < current["run_id"]
        recent_pass = (
            run["status"] == "completed"
            and run["conclusion"] == "success"
            and datetime.fromisoformat(run["updated_at"]) >= now - timedelta(days=1)
        )
        if not (active_claim or recent_pass):
            continue
        for artifact in run["artifacts"]:
            match = matching.fullmatch(artifact["name"])
            if artifact["expired"] or not match:
                continue
            kind, pull, attempt = match.groups()
            number = int(pull)
            if number == current["number"] or number not in open_pulls:
                continue
            if (kind == "tested" and recent_pass and int(attempt) == run["run_attempt"]) or (
                kind == "tree" and active_claim and int(attempt) <= run["run_attempt"]
            ):
                return number, run_id
    return None


def main(facts_path: Path) -> int:
    facts = json.loads(facts_path.read_text(encoding="utf-8"))
    match = find_duplicate(
        facts["current"], facts["runs"], set(facts["open_pulls"]), datetime.now(UTC)
    )
    if match:
        number, run = match
        print(f"Pull request #{number} already checks this base and tree in CI run {run}.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
