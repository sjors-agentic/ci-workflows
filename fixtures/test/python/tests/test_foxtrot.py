import os

NAME = "foxtrot"


def test_foxtrot_one():
    assert len(NAME) > 0


def test_foxtrot_two():
    assert NAME.upper().lower() == NAME


def test_foxtrot_fails_when_asked():
    # The self-test's red case sets CIWF_FIXTURE_FAIL=1; only test_alpha then fails.
    assert os.environ.get("CIWF_FIXTURE_FAIL") != "1" or NAME != "alpha"
