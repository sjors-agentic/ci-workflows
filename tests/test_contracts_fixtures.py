"""Guards on the contracts fixtures that a block self-test would only catch on a release PR."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
# `tsp format --check` wraps at 80 columns; a longer line in the passing fixture fails its
# format gate (the repoint to sjors-agentic/ci-workflows did, 2026-12-20).
TSP_WIDTH = 80
OK_TSP = sorted((REPO / "fixtures/contracts/typespec/ok").glob("*.tsp"))


@pytest.mark.parametrize("path", OK_TSP, ids=lambda p: p.name)
def test_passing_typespec_fixture_fits_format_width(path: Path) -> None:
    long = [
        f"{path.name}:{n}: {len(line)}"
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if len(line) > TSP_WIDTH
    ]
    assert not long, f"lines past {TSP_WIDTH} columns fail `tsp format --check`: {long}"
