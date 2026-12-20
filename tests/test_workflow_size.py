"""Each self-test workflow ends in startup_failure ("workflow file issue") once its composed workflows grow too big.

GitHub does not document the limit. Measured as a workflow plus every `uses: ./.github/workflows/x.yml`
it reaches, each counted once per call, the runs that started were at most 5,476,409 bytes and the first
startup_failure from size was at 5,482,848 (PRs #81 and its neighbours, when self-test.yml was one file).

The self-test is now one workflow per area (self-test.yml, self-test-lint.yml, self-test-supply.yml,
self-test-cache.yml and the block self-tests), each its own run with its own size. Every `self-test*.yml`
must stay under BUDGET, far below the limit. A shard that outgrows it fails here, naming the shard and its
size, before it fails on GitHub: move cases into a new `self-test-<area>.yml` instead of raising BUDGET.
"""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
LAST_STARTED = 5_476_409
BUDGET = 4_000_000  # per self-test workflow; the largest shard sits near 2.4 MB
CALL = re.compile(r"^\s*uses:\s*\./\.github/workflows/([\w.-]+\.yml)", re.MULTILINE)
SHARDS = sorted(p.name for p in WORKFLOWS.glob("self-test*.yml"))


def composed_size(name: str) -> int:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return len(text.encode()) + sum(composed_size(callee) for callee in CALL.findall(text))


def test_the_self_test_is_sharded() -> None:
    """The unsharded self-test composed more than 5 MB; a single file again would defeat the budget."""
    assert {"self-test.yml", "self-test-lint.yml", "self-test-supply.yml", "self-test-cache.yml"} <= set(SHARDS)


@pytest.mark.parametrize("shard", SHARDS)
def test_self_test_shard_stays_under_the_composed_workflow_size_budget(shard: str) -> None:
    size = composed_size(shard)
    assert size <= BUDGET, (
        f"{shard} composes {size} bytes; budget {BUDGET}, last size known to start {LAST_STARTED}. "
        f"Split its cases into a new self-test-<area>.yml shard."
    )
