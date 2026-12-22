"""Which walltime (macro runner) legs a codspeed.yml run starts; docs/codspeed.md, "Walltime on macro runners".

The decision lives here and not in a workflow expression so a test can walk every trigger. Gen 1 is the
automatic leg: the nightly cron named by `macro-schedule` and a release candidate start it, and only when
`macro` asks for it. Gen 2 runs on a manual dispatch with `macro-test`. A pull request runs walltime only
when it carries the opt-in `macro-label` and comes from the same repository (a fork must not spend credits);
otherwise walltime costs credits and minutes that the five-minute PR budget does not have. The merge queue and
`pull_request_target` never run it.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

from . import gha
from .gha import CiwfError

GENS = {"none": [], "gen1": ["gen1"], "gen2": ["gen2"], "both": ["gen1", "gen2"]}


@dataclass(frozen=True)
class Trigger:
    macro: str
    event: str
    macro_schedule: str = ""
    macro_test: bool = False
    release: bool = False
    schedule: str = ""
    macro_label: str = ""
    pr_labels: tuple[str, ...] = ()
    same_repo: bool = False
    action: str = ""
    label_name: str = ""
    paths_match: bool = True


def macro_gens(t: Trigger) -> list[str]:
    if t.macro not in GENS:
        raise CiwfError(f"macro must be none, gen1, gen2 or both, not '{t.macro}'")
    # A pull request whose changed files miss `paths` starts no benchmark job, a paid one included.
    if not t.paths_match:
        return []
    # pull_request_target runs with a write token on a fork's behalf, and the queue has no room for walltime.
    if t.event in ("pull_request_target", "merge_group"):
        return []
    if t.event == "pull_request":
        # Opt-in by label, same repository only. A `labeled` event for another label changes nothing.
        labelled = t.macro_label != "" and t.macro_label in t.pr_labels
        other_label_added = t.action == "labeled" and t.label_name != t.macro_label
        return GENS[t.macro] if labelled and t.same_repo and not other_label_added else []
    if t.event == "workflow_dispatch" and t.macro_test:
        return GENS[t.macro]
    automatic = (t.event == "schedule" and t.macro_schedule != "" and t.schedule == t.macro_schedule) or t.release
    return [g for g in GENS[t.macro] if g == "gen1"] if automatic else []


def pr_labels(raw: str) -> tuple[str, ...]:
    """The label names from toJSON(github.event.pull_request.labels.*.name); `null` or empty outside a PR."""
    try:
        names = json.loads(raw) if raw else []
    except json.JSONDecodeError as exc:
        raise CiwfError(f"CIWF_PR_LABELS must be a JSON list of label names, not '{raw}'") from exc
    if names is None:
        return ()
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise CiwfError(f"CIWF_PR_LABELS must be a JSON list of label names, not '{raw}'")
    return tuple(names)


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
            macro_label=gha.env_raw("CIWF_MACRO_LABEL"),
            pr_labels=pr_labels(gha.env("CIWF_PR_LABELS")),
            same_repo=gha.env_bool("CIWF_SAME_REPO"),
            action=gha.env("CIWF_ACTION"),
            label_name=gha.env_raw("CIWF_LABEL_NAME"),
            paths_match=gha.env_bool("CIWF_PATHS_MATCH", default=True),
        )
    )
    gha.write_outputs({"macro": json.dumps(gens, separators=(",", ":"))})
    print(f"codspeed macro legs: {gens or 'none'}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
