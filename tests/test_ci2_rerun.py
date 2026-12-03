import os


def test_passes_only_after_the_first_attempt() -> None:
    assert os.environ.get("GITHUB_RUN_ATTEMPT") != "1"
