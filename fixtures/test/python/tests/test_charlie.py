import os

NAME = "charlie"


def test_charlie_one():
    assert len(NAME) > 0


def test_charlie_two():
    assert NAME.upper().lower() == NAME


def test_charlie_fails_when_asked():
    # The self-test's red case sets CIWF_FIXTURE_FAIL=1; only test_alpha then fails.
    assert os.environ.get("CIWF_FIXTURE_FAIL") != "1" or NAME != "alpha"
