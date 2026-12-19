import os

NAME = "golf"


def test_golf_one():
    assert len(NAME) > 0


def test_golf_two():
    assert NAME.upper().lower() == NAME


def test_golf_fails_when_asked():
    # The self-test's red case sets CIWF_FIXTURE_FAIL=1; only test_alpha then fails.
    assert os.environ.get("CIWF_FIXTURE_FAIL") != "1" or NAME != "alpha"
