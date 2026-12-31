"""The verdict of a self-test shard gate (docs/README.md#self-test-selection).

`python3 scripts/selftest_gate.py` runs as the last step of each required shard's gate job, after the
assertion steps. It reads:

- NEEDS: toJSON(needs) of the gate job, the `changes` job and every case job of the shard;
- LANES: toJSON(needs.changes.outputs), one 'true' or 'false' per lane;
- LANE_OF: JSON object, case job -> its lane. A job with no lane runs on every event;
- ONLY_ON: JSON object, case job -> the events it runs on, for a case that its own `if` limits;
- UPSTREAM_ONLY: JSON list of case jobs whose `if` skips them in a fork (a block that refuses forks);
- REPORT_ONLY: JSON list of hosted macOS case jobs: no result of theirs fails the gate, and one that ran
  and did not succeed is a warning (docs/README.md#self-test-path-filters);
- EXPECT_FAIL: JSON list of case jobs that, when selected, must end `failure`: an enforced fault the case
  plants on purpose, so the gate proves the called job fails instead of reading its outputs;
- FORK: github.event.repository.fork, 'true' or 'false';
- EVENT: github.event_name.

A case job the lane and the event select must succeed (or fail, when EXPECT_FAIL lists it); one they
do not select must be skipped. So a
selected case that skipped fails the gate, and so does an unselected one that ran. `changes` must succeed
and report every lane as 'true' or 'false': a missing or empty lane is a broken selection, never a skip.
"""

from __future__ import annotations

import json
import os
import sys


def verdict(
    needs: dict,
    lanes: dict,
    lane_of: dict,
    only_on: dict,
    event: str,
    upstream_only: frozenset[str] = frozenset(),
    fork: bool = False,
    expect_fail: frozenset[str] = frozenset(),
    report_only: frozenset[str] = frozenset(),
) -> list[str]:
    errs: list[str] = []
    changes = needs.get("changes")
    if changes is None:
        return ["changes: not in needs"]
    if changes.get("result") != "success":
        errs.append(f"changes: {changes.get('result')}, so no case selection is known")
    for lane in sorted(set(lane_of.values())):
        if lanes.get(lane) not in ("true", "false"):
            errs.append(f"lane {lane}: {lanes.get(lane)!r} from changes, expected 'true' or 'false'")
    for job in sorted(set(lane_of) | set(only_on) | upstream_only | expect_fail):
        if job not in needs:
            errs.append(f"{job}: listed for the gate but not in needs")
    for job, need in sorted(needs.items()):
        if job == "changes" or job in report_only:
            continue
        lane = lane_of.get(job)
        selected = (
            (lane is None or lanes.get(lane) == "true")
            and (job not in only_on or event in only_on[job])
            and not (fork and job in upstream_only)
        )
        result = need.get("result")
        want = ("failure" if job in expect_fail else "success") if selected else "skipped"
        if result != want:
            why = f"lane {lane} {lanes.get(lane)}" if lane else "no lane"
            if job in only_on:
                why += f", runs on {', '.join(only_on[job])}"
            if job in upstream_only:
                why += f", upstream only (fork {str(fork).lower()})"
            if job in expect_fail:
                why += ", an expected failure"
            errs.append(f"{job}: {result}, expected {want} ({why}, event {event})")
    return errs


def warn_report_only(needs: dict, report_only: frozenset[str]) -> None:
    """A warning and a step-summary line for each report-only job that ran and did not succeed."""
    for job in sorted(report_only):
        result = needs.get(job, {}).get("result")
        if result in (None, "success", "skipped"):
            continue
        line = f"hosted macOS job {job}: {result} (report-only, does not fail this verdict)"
        print(f"::warning::{line}")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"- {line}\n")


def main() -> int:
    try:
        needs = json.loads(os.environ["NEEDS"])
        lanes = json.loads(os.environ.get("LANES") or "{}")
        lane_of = json.loads(os.environ.get("LANE_OF") or "{}")
        only_on = json.loads(os.environ.get("ONLY_ON") or "{}")
        upstream_only = frozenset(json.loads(os.environ.get("UPSTREAM_ONLY") or "[]"))
        fork = os.environ.get("FORK") == "true"
        expect_fail = frozenset(json.loads(os.environ.get("EXPECT_FAIL") or "[]"))
        report_only = frozenset(json.loads(os.environ.get("REPORT_ONLY") or "[]"))
        event = os.environ["EVENT"]
    except (KeyError, json.JSONDecodeError) as e:
        print(f"::error::selftest_gate: bad input: {e}")
        return 1
    warn_report_only(needs, report_only)
    errs = verdict(needs, lanes, lane_of, only_on, event, upstream_only, fork, expect_fail, report_only)
    for e in errs:
        print(f"::error::{e}")
    if errs:
        return 1
    print("every selected case passed and every other case was skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
