"""The immutability probes of scripts/selftest_release.py assert-rc: only GitHub's immutable-release
refusal counts, never a success or an unrelated error."""

import pytest
import selftest_release as sr
from ciwf.ghapi import ApiError


def fails_with(status: int, message: str):
    def write():
        raise ApiError("POST", "/x", status, message)

    return write


@pytest.mark.parametrize(
    ("expected", "status", "message"),
    [
        (sr.UPLOAD_REFUSAL, 422, "Cannot upload assets to an immutable release."),
        (sr.TAG_REFUSAL, 422, "Repository rule violations found\n\nCannot update this protected ref."),
    ],
)
def test_the_immutable_refusal_counts(expected, status, message):
    ok, why = sr.refused(fails_with(status, message), expected)
    assert ok and why.startswith("422 ")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (403, "API rate limit exceeded for installation"),
        (403, "Resource not accessible by integration"),
        (422, "Validation Failed: name already_exists"),
        (422, "Reference does not exist"),
        (404, "Not Found"),
        (0, "timed out"),
    ],
)
def test_other_errors_are_not_proof(status, message):
    assert sr.refused(fails_with(status, message), sr.UPLOAD_REFUSAL)[0] is False
    assert sr.refused(fails_with(status, message), sr.TAG_REFUSAL)[0] is False


def test_an_accepted_write_is_not_proof():
    assert sr.refused(lambda: {"id": 1}, sr.UPLOAD_REFUSAL) == (False, "accepted")
