import json
from typing import Any

import pytest

from scripts import ci_result

PASSED: dict[str, object] = {"result": "success", "outputs": {}}
SUITES = (
    "python_part",
    "python_coverage",
    "web_part",
    "web_coverage",
    "scientific",
)


def part_job_results() -> dict[str, dict[str, object]]:
    return {
        name: dict(PASSED)
        for name in (
            "merge_proof",
            "deployment",
            "same_tree",
            "python_part",
            "python_coverage",
            "web_part",
            "web_coverage",
            "web_production",
            "scientific",
            "audit",
            "sonar",
        )
    }


def needs(**results: str) -> dict[str, dict[str, object]]:
    value = part_job_results()
    for name, result in results.items():
        value[name] = {"result": result, "outputs": {}}
    return value


def push_needs(proof: str = "success", proven: object = "true", **results: str) -> dict[str, Any]:
    value: dict[str, Any] = part_job_results()
    value.update(
        merge_proof={"result": proof, "outputs": {"proven": proven}},
        **{name: {"result": "skipped", "outputs": {}} for name in (*SUITES, "sonar", "same_tree")},
    )
    for name, result in results.items():
        value[name] = {"result": result, "outputs": {}}
    return value


def test_every_passing_job_passes_the_aggregate() -> None:
    assert ci_result.failures(needs(), "pull_request") == []


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_a_job_that_did_not_pass_fails_the_aggregate(result: str) -> None:
    assert ci_result.failures(needs(python_part=result, deployment="success"), "push") == [
        "python_part"
    ]


def test_sonar_may_be_skipped_because_its_needs_are_judged_on_their_own() -> None:
    assert ci_result.failures(needs(sonar="skipped"), "push") == []
    assert ci_result.failures(needs(sonar="skipped", python_part="failure"), "push") == [
        "python_part"
    ]


@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_sonar_run_that_did_not_pass_fails_the_aggregate(result: str) -> None:
    assert ci_result.failures(needs(sonar=result), "push") == ["sonar"]


def test_every_failing_job_is_named_in_order() -> None:
    assert ci_result.failures(
        needs(python_part="failure", deployment="cancelled"), "pull_request"
    ) == ["deployment", "python_part"]


def test_a_push_proven_by_its_first_job_may_skip_the_suites_it_proved() -> None:
    assert ci_result.failures(push_needs(), "push") == []


@pytest.mark.parametrize(
    ("value", "event"),
    [
        (push_needs(proven="false"), "push"),
        (push_needs(proven=""), "push"),
        (push_needs(proven=True), "push"),
        (push_needs(proof="failure"), "push"),
        (push_needs(proof="skipped"), "push"),
        (push_needs(), "pull_request"),
        (push_needs(), "workflow_dispatch"),
        (push_needs(), ""),
    ],
    ids=[
        "not proven",
        "no answer",
        "an answer that is no string",
        "failed first job",
        "skipped first job",
        "pull request",
        "dispatch",
        "unknown event",
    ],
)
def test_skipped_suites_fail_without_a_proof_of_this_push(
    value: dict[str, Any], event: str
) -> None:
    assert set(SUITES) <= set(ci_result.failures(value, event))


def test_a_proven_push_still_needs_every_job_bound_to_its_commit() -> None:
    for name in ("deployment", "web_production", "audit"):
        assert ci_result.failures(push_needs(**{name: "skipped"}), "push") == [name]


def test_a_push_whose_first_job_did_not_pass_fails_even_when_every_suite_ran() -> None:
    ran = {name: "success" for name in SUITES}

    assert ci_result.failures(push_needs(proof="failure", **ran), "push") == ["merge_proof"]
    assert ci_result.failures(push_needs(proof="skipped", **ran), "push") == ["merge_proof"]
    assert ci_result.failures(push_needs(proven="false", **ran), "push") == []


@pytest.mark.parametrize(
    ("event", "tree"), [("pull_request", "success"), ("workflow_dispatch", "skipped")]
)
def test_a_run_that_is_not_a_push_skips_the_first_job(event: str, tree: str) -> None:
    ran = {name: "success" for name in SUITES}

    assert ci_result.failures(push_needs(proof="skipped", same_tree=tree, **ran), event) == []


def test_main_reports_the_aggregate(capsys: pytest.CaptureFixture[str]) -> None:
    assert ci_result.main({"NEEDS": json.dumps(needs()), "GITHUB_EVENT_NAME": "push"}) == 0
    judged, passed = capsys.readouterr().out.splitlines()
    assert judged == f"Judging CI jobs: {', '.join(sorted(part_job_results()))}."
    assert passed == f"All {len(part_job_results())} CI jobs passed."
    assert ci_result.main({"NEEDS": json.dumps(needs(deployment="failure"))}) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "These CI jobs did not pass: deployment."


def test_main_names_the_suites_a_proven_push_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    assert ci_result.main({"NEEDS": json.dumps(push_needs()), "GITHUB_EVENT_NAME": "push"}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"All {len(part_job_results())} CI jobs passed or were passed "
        "on this tree by the pull request."
    )
    assert ci_result.main({"NEEDS": json.dumps(push_needs()), "GITHUB_EVENT_NAME": ""}) == 1
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"These CI jobs did not pass: {', '.join(sorted((*SUITES, 'same_tree')))}."
    )


def draft_needs() -> dict[str, dict[str, object]]:
    return {name: {"result": "skipped"} for name in needs()}


@pytest.mark.parametrize("run", [draft_needs(), needs()], ids=["jobs skipped", "jobs passed"])
def test_a_draft_pull_request_run_is_never_a_pass(
    run: dict[str, dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert ci_result.main({"PULL_REQUEST_DRAFT": "true", "NEEDS": json.dumps(run)}) == 1
    assert capsys.readouterr().out == (
        "A draft pull request is not verified; mark it ready for review to run CI.\n"
    )


@pytest.mark.parametrize("draft", ["false", ""])
def test_a_pull_request_that_is_not_a_draft_is_judged_by_its_jobs(draft: str) -> None:
    environ = {"PULL_REQUEST_DRAFT": draft, "GITHUB_EVENT_NAME": "pull_request"}

    assert ci_result.main({**environ, "NEEDS": json.dumps(needs())}) == 0
    assert ci_result.main({**environ, "NEEDS": json.dumps(draft_needs())}) == 1


@pytest.mark.parametrize("value", ["", "[]", "{}", '{"a": {}}', '{"a": []}'])
def test_main_refuses_needs_it_cannot_read(value: str) -> None:
    with pytest.raises(ValueError, match="needs"):
        ci_result.main({"NEEDS": value})


@pytest.mark.parametrize("unexpected", [False, True], ids=["missing", "extra"])
def test_the_aggregate_requires_the_exact_job_list(
    capsys: pytest.CaptureFixture[str], unexpected: bool
) -> None:
    jobs = part_job_results()
    if unexpected:
        name = "unrecognized"
        jobs[name] = dict(PASSED)
    else:
        name = "audit"
        del jobs[name]

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "pull_request"}) == 1
    assert name in capsys.readouterr().out


@pytest.mark.parametrize(
    ("job", "event", "proof", "expected"),
    [
        ("python_part", "pull_request", "true", 1),
        ("python_coverage", "pull_request", "true", 1),
        ("web_coverage", "pull_request", "true", 1),
        ("python_part", "push", "false", 1),
        ("python_part", "push", "true", 0),
        ("same_tree", "pull_request", "false", 1),
        ("same_tree", "push", "false", 0),
    ],
)
def test_only_the_event_and_proof_allow_a_required_job_to_skip(
    job: str, event: str, proof: str, expected: int
) -> None:
    jobs = part_job_results()
    jobs["merge_proof"]["outputs"] = {"proven": proof}
    jobs[job]["result"] = "skipped"

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": event}) == expected
