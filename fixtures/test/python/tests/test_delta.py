import os

NAME = "delta"


def test_delta_one():
    assert len(NAME) > 0


def test_delta_two():
    assert NAME.upper().lower() == NAME


def test_delta_fails_when_asked():
    # The self-test's red case sets CIWF_FIXTURE_FAIL=1; only test_alpha then fails.
    assert os.environ.get("CIWF_FIXTURE_FAIL") != "1" or NAME != "alpha"
