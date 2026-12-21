"""Which walltime (macro runner) legs a codspeed.yml run starts; docs/codspeed.md, "Walltime on macro runners".

The decision lives here and not in a workflow expression so a test can walk every trigger. Gen 1 is the
automatic leg: the nightly cron named by `macro-schedule`, a release candidate and the `bench:macro`
label start it, and only when `macro` asks for it. Gen 2 runs on a manual dispatch with `macro-test`.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field

from . import gha
from .gha import CiwfError

LABEL = "bench:macro"
GENS = {"none": [], "gen1": ["gen1"], "gen2": ["gen2"], "both": ["gen1", "gen2"]}


@dataclass(frozen=True)
class Trigger:
    macro: str
    event: str
    macro_schedule: str = ""
    macro_test: bool = False
    release: bool = False
    schedule: str = ""
    action: str = ""
    label: str = ""
    labels: tuple[str, ...] = field(default=())
    same_repo: bool = True


def macro_gens(t: Trigger) -> list[str]:
    if t.macro not in GENS:
        raise CiwfError(f"macro must be none, gen1, gen2 or both, not '{t.macro}'")
    if t.event == "merge_group":
        return []
    # A fork cannot reach the runner, and another label does not requeue the paid jobs.
    if t.event == "pull_request" and (not t.same_repo or (t.action == "labeled" and t.label != LABEL)):
        return []
    if t.event == "workflow_dispatch" and t.macro_test:
        return GENS[t.macro]
    automatic = (
        (t.event == "schedule" and t.macro_schedule != "" and t.schedule == t.macro_schedule)
        or t.release
        or (t.event == "pull_request" and LABEL in t.labels)
    )
    return [g for g in GENS[t.macro] if g == "gen1"] if automatic else []


def main() -> int:
    if sys.argv[1:] != ["plan"]:
        raise CiwfError("usage: python -m ciwf.codspeed plan")
    gens = macro_gens(
        Trigger(
            macro=gha.env("CIWF_MACRO", "none"),
            event=gha.env("CIWF_EVENT"),
            macro_schedule=gha.env("CIWF_MACRO_SCHEDULE"),
            macro_test=gha.env_bool("CIWF_MACRO_TEST"),
            release=gha.env_bool("CIWF_RELEASE"),
            schedule=gha.env("CIWF_SCHEDULE"),
            action=gha.env("CIWF_ACTION"),
            label=gha.env("CIWF_LABEL"),
            labels=tuple(json.loads(gha.env("CIWF_LABELS", "[]")) or []),
            same_repo=gha.env_bool("CIWF_SAME_REPO", True),
        )
    )
    gha.write_outputs({"macro": json.dumps(gens, separators=(",", ":"))})
    print(f"codspeed macro legs: {gens or 'none'}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
