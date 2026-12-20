"""self-test.yml ends in startup_failure ("workflow file issue") once its composed workflows grow too big.

GitHub does not document the limit. Measured as self-test.yml plus every `uses: ./.github/workflows/x.yml`
it reaches, each counted once per call, the runs that started were at most 5,476,409 bytes and the first
startup_failure from size was at 5,482,848 (PRs #81 and its neighbours). The budget leaves a margin so a
change fails here, with its size, before it fails on GitHub.
"""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
LAST_STARTED = 5_476_409
BUDGET = 5_400_000
CALL = re.compile(r"^\s*uses:\s*\./\.github/workflows/([\w.-]+\.yml)", re.MULTILINE)


def composed_size(name: str) -> int:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return len(text.encode()) + sum(composed_size(callee) for callee in CALL.findall(text))


def test_self_test_stays_under_the_composed_workflow_size_budget():
    size = composed_size("self-test.yml")
    assert size <= BUDGET, f"self-test composes {size} bytes; budget {BUDGET}, last size known to start {LAST_STARTED}"
