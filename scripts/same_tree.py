import json
import sys
from pathlib import Path


def duplicate(path: Path) -> tuple[int, int] | None:
    facts = json.loads(path.read_text(encoding="utf-8"))
    if "error" in facts:
        raise ValueError("GitHub could not provide the run facts")
    current = facts["current"]
    if type(current["number"]) is not int or type(current["run_id"]) is not int:
        raise ValueError("Current pull request or run is missing")
    base_ref = current.get("base_ref")
    if not isinstance(base_ref, str) or not base_ref.strip():
        raise ValueError("Current pull request has no base ref")
    for run in sorted(facts["runs"], key=lambda run: run["id"]):
        if type(run["id"]) is not int or not isinstance(run["status"], str):
            raise ValueError("Earlier run identity or status is missing")
        if run["id"] >= current["run_id"]:
            continue
        if run["status"] not in {"queued", "in_progress"} and not (
            run["status"] == "completed" and run["conclusion"] == "success"
        ):
            continue
        pulls = run["pulls"]
        if not isinstance(pulls, list) or len(pulls) != 1 or type(pulls[0]) is not int:
            raise ValueError(f"Run {run['id']} has no unique pull request")
        earlier_base = run.get("base_ref")
        if not isinstance(earlier_base, str) or not earlier_base.strip():
            raise ValueError(f"Run {run['id']} has no pull request base ref")
        if pulls[0] != current["number"] and earlier_base == base_ref:
            return pulls[0], run["id"]
    return None


def main(path: Path) -> int:
    try:
        match = duplicate(path)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"::warning::Could not check earlier runs of this tree: {error}")
        return 0
    if match is None:
        return 0
    pull, run = match
    print(f"Pull request #{pull} already checks this tree in CI run {run}.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
