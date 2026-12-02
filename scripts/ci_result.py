import json
import os
from collections.abc import Mapping
from typing import Any

# Sonar is skipped when its condition is false or a job it needs did not run; such a job is judged
# on its own.
SKIPPABLE = frozenset({"sonar"})
PROOF_JOB = "merge_proof"
PROVEN_JOBS = frozenset(
    {
        "python_part",
        "python_coverage",
        "web_part",
        "web_coverage",
        "scientific",
    }
)
REQUIRED_JOBS = (
    PROVEN_JOBS | SKIPPABLE | {PROOF_JOB, "deployment", "web_production", "audit", "same_tree"}
)


def proven(needs: Mapping[str, Mapping[str, Any]]) -> bool:
    proof = needs.get(PROOF_JOB, {})
    outputs = proof.get("outputs")
    return (
        proof.get("result") == "success"
        and isinstance(outputs, Mapping)
        and outputs.get("proven") == "true"
    )


def skippable(needs: Mapping[str, Mapping[str, Any]], event: str) -> frozenset[str]:
    base = SKIPPABLE
    if event in {"push", "workflow_dispatch"}:
        base |= {"same_tree"}
    if event != "push":
        return base | {PROOF_JOB}
    return base | PROVEN_JOBS if proven(needs) else base


def failures(needs: Mapping[str, Mapping[str, Any]], event: str) -> list[str]:
    allowed = skippable(needs, event)
    return sorted(
        name
        for name, need in needs.items()
        if need["result"] != "success" and not (need["result"] == "skipped" and name in allowed)
    )


def read_needs(value: str) -> dict[str, dict[str, Any]]:
    try:
        needs = json.loads(value)
    except ValueError:
        raise ValueError("The CI needs are not JSON.") from None
    if (
        not isinstance(needs, dict)
        or not needs
        or not all(
            isinstance(need, dict) and isinstance(need.get("result"), str)
            for need in needs.values()
        )
    ):
        raise ValueError("The CI needs name no job results.")
    return needs


def main(environ: Mapping[str, str] = os.environ) -> int:
    needs = read_needs(environ["NEEDS"])
    # A skipped job reports success to a required check, so a draft's run must fail here.
    if environ.get("PULL_REQUEST_DRAFT") == "true":
        print("A draft pull request is not verified; mark it ready for review to run CI.")
        return 1
    if set(needs) != REQUIRED_JOBS:
        missing = ", ".join(sorted(REQUIRED_JOBS - needs.keys()))
        extra = ", ".join(sorted(needs.keys() - REQUIRED_JOBS))
        print(f"Unexpected CI job list. Missing: {missing or 'none'}. Extra: {extra or 'none'}.")
        return 1
    print(f"Judging CI jobs: {', '.join(sorted(needs))}.")
    event = environ.get("GITHUB_EVENT_NAME", "")
    failed = failures(needs, event)
    if failed:
        print(f"These CI jobs did not pass: {', '.join(failed)}.")
        return 1
    if any(needs.get(name, {}).get("result") == "skipped" for name in PROVEN_JOBS):
        print(f"All {len(needs)} CI jobs passed or were passed on this tree by the pull request.")
        return 0
    print(f"All {len(needs)} CI jobs passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
