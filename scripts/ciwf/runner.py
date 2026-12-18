"""select-runner.yml: the pool labels for a job class, and the fallback when the pool cannot take the job.

One call selects one class. `light` maps to the pool-x86 runners (2 CPU / 4 GB) and `heavy` to
pool-x86-large (4 CPU / 6 GB). A non-empty `fallback` input wins. Otherwise the fallback is
Blacksmith only when the caller enabled it, the repository belongs to an organization (Blacksmith
works only for org-owned repositories) and the run number is odd, so hosted and Blacksmith minutes
are spent about evenly; in every other case it is ubuntu-latest.
"""

from __future__ import annotations

import json

from ciwf import gha
from ciwf.gha import CiwfError

CLASSES = {"light": "pool-x86", "heavy": "pool-x86-large"}
BLACKSMITH = {"light": "blacksmith-2vcpu-ubuntu-2404", "heavy": "blacksmith-4vcpu-ubuntu-2404"}
HOSTED = "ubuntu-latest"


def check_class(cls: str) -> str:
    if cls not in CLASSES:
        raise CiwfError(f"class must be one of {', '.join(CLASSES)}, not '{cls}'")
    return cls


def pool_labels(cls: str) -> str:
    return f"self-hosted, linux, x64, {CLASSES[check_class(cls)]}"


def fallback_label(*, cls: str, override: str, blacksmith: bool, owner_type: str, run_number: int) -> tuple[str, str]:
    """Return (label, why)."""
    check_class(cls)
    if override.strip():
        return override.strip(), "fallback input"
    if not blacksmith:
        return HOSTED, "blacksmith disabled"
    if owner_type != "Organization":
        return HOSTED, f"blacksmith needs an organization owner, not '{owner_type or 'unknown'}'"
    if run_number % 2 == 0:
        return HOSTED, "even run number"
    return BLACKSMITH[cls], "odd run number"


def main() -> int:
    try:
        run_number = int(gha.env("CIWF_RUN_NUMBER", "0"))
    except ValueError as exc:
        raise CiwfError("run number is not an integer") from exc
    blacksmith = gha.env("CIWF_BLACKSMITH", "false")
    if blacksmith not in ("true", "false"):
        raise CiwfError(f"blacksmith must be 'true' or 'false', not '{blacksmith}'")
    cls = gha.env("CIWF_CLASS", "light") or "light"
    label, why = fallback_label(
        cls=cls,
        override=gha.env("CIWF_FALLBACK", ""),
        blacksmith=blacksmith == "true",
        owner_type=gha.env("CIWF_OWNER_TYPE", ""),
        run_number=run_number,
    )
    gha.write_outputs({"labels": pool_labels(cls), "fallback": label, "fallback-json": json.dumps(label), "fallback-reason": why})
    print(f"class {cls}: pool '{pool_labels(cls)}', fallback {label} ({why})")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
