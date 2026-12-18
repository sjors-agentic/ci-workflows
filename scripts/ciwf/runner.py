"""select-runner.yml fallback: the label a job gets when the pool selector cannot answer.

Public repositories get the caller's `fallback`. Private repositories alternate between GitHub's
hosted runner and Blacksmith by run number, so hosted minutes and Blacksmith minutes are spent
about evenly.
"""

from __future__ import annotations

import json

from ciwf import gha
from ciwf.gha import CiwfError

POOL_LABELS = ("pool-x86", "pool-x86-large")
BLACKSMITH = {False: "blacksmith-2vcpu-ubuntu-2404", True: "blacksmith-4vcpu-ubuntu-2404"}


def fallback_label(*, private: bool, run_number: int, heavy: bool, fallback: str) -> str:
    if not private:
        return fallback
    return "ubuntu-latest" if run_number % 2 == 0 else BLACKSMITH[heavy]


def pool_labels(label: str) -> str:
    if label not in POOL_LABELS:
        raise CiwfError(f"labels must be one of {', '.join(POOL_LABELS)}, not '{label}'")
    return f"self-hosted, linux, x64, {label}"


def main() -> int:
    try:
        run_number = int(gha.env("CIWF_RUN_NUMBER", "0"))
    except ValueError as exc:
        raise CiwfError("run number is not an integer") from exc
    label = fallback_label(
        private=gha.env("CIWF_PRIVATE") == "true",
        run_number=run_number,
        heavy=gha.env_bool("CIWF_HEAVY"),
        fallback=gha.env("CIWF_FALLBACK", "ubuntu-latest") or "ubuntu-latest",
    )
    gha.write_outputs(
        {"labels": pool_labels(gha.env("CIWF_LABELS", "pool-x86")), "fallback": label, "fallback-json": json.dumps(label)}
    )
    print(f"fallback: {label}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
