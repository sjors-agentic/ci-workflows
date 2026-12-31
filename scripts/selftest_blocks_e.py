"""Assertions for self-test-blocks-e.yml: `python3 scripts/selftest_blocks_e.py` with NEEDS=toJSON(needs).

Checks every case job's result, the test.yml `failed` output, the gate verdicts, the live plan's
outputs for this event, and the JUnit artifacts of the sharded cases: together the shards of a
case must run every test exactly once, and each shard must run at least one.

LANES (toJSON(needs.changes.outputs)), MACOS_LANES (toJSON(needs.macos-select.outputs)) and LANE_OF
(case job -> lane) select the cases (docs/README.md#self-test-selection): a lane that did not run must
have every case skipped, and its checks are left out. The SELECTORS jobs must succeed, and every lane
must be reported as 'true' or 'false'.

The REPORT_ONLY cases run on hosted macOS. Neither their result nor their lane fails the gate; one that ran
and did not succeed is a warning (docs/README.md#self-test-path-filters).
"""

from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

PASS = [
    "gate-action-pass",
    "gate-action-fail",
    "t-rust",
    "t-python",
    "t-vitest",
    "t-bun",
    "t-go",
    "e-cli-wheel",
    "e-cli-archive",
    "e-web",
    "e-web-firefox",
    "plan-live",
    "plan-consumer",
    "plan-action",
    "plan-events",
    "since-live",
    "since-missing",
    "since-event",
    "tr-fixture",
    "tr-report",
]
# Red cases run with dry-run: the job succeeds and its `failed` output must be true.
RED = [
    "t-rust-fail",
    "t-python-fail",
    "t-python-empty",
    "t-vitest-fail",
    "t-bun-fail",
    "t-go-fail",
    "e-cli-wheel-bad",
    "e-web-bad",
    "e-web-pool-os",
    "e-web-unlisted-os",
    "e-desktop-macos",
    "e-service",
]
# Hosted macOS cases, report-only.
REPORT_ONLY = ("e-desktop-macos",)
# The jobs that select the cases; they are no case themselves.
SELECTORS = ("macos-since", "macos-select", "changes")
# Real failures for the gate, on workflow_dispatch only. GitHub ends a job that passes
# timeout-minutes as cancelled or failure; either must fail the gate.
DISPATCH_ONLY = {
    "g-rust-fail": ("failure",),
    "g-timeout": ("failure", "cancelled"),
    "g-fail-fast": ("failure",),
    "assert-fail-fast": ("success",),
}
GATES = {
    "gate-rust": "pass",
    "gate-skipped": "fail",
    "gate-action-pass": "pass",
    "gate-action-fail": "fail",
    # ci-gate.yml's folded checks (docs/ci-gate.md#folded-checks).
    "gate-title-pass": "pass",
    "gate-title-fail": "fail",
    "gate-heavy-pass": "pass",
    "gate-heavy-missing": "fail",
}
# Gates whose verdict depends on the event: gate-heavy-release is a release PR on pull_request only.
PR_GATES = {"gate-heavy-release": ("fail", "pass")}
DISPATCH_GATES = {"gate-rust-fail": "fail", "gate-timeout": "fail"}
# Stages (docs/test-tiers.md#stages): job -> result on every event, and the gate verdicts.
STAGE_RESULTS = {"st-fast": "success", "st-slow": "success", "st-fast-red": "skipped", "st-slow-red": "skipped"}
STAGE_GATES = {"stage-gate-green": "pass", "stage-required-green": "pass", "stage-gate-red": "fail", "stage-required-red": "fail"}
# On workflow_dispatch: the fast job and the fast gate fail for real, the slow job is skipped.
DISPATCH_STAGE_RESULTS = {"g-stage-fast": "failure", "g-stage-gate": "failure", "g-stage-slow": "skipped"}
LIVE_STAGES = {"lint": "fast", "build": "fast", "never": "slow"}
# case -> (shards, tests in total)
SHARDED = {"st-rust": (3, 13), "st-python": (3, 21), "st-vitest": (3, 10), "st-bun": (3, 10), "st-go": (3, 4)}
LIVE_LANES = {
    "pull_request": {"lint": True, "build": True, "never": False},
    "schedule": {"lint": True, "build": True, "never": True},
    "workflow_dispatch": {"lint": True, "build": True, "never": True},
}


def junit_cases(path: Path) -> list[str]:
    root = ET.parse(path).getroot()
    return [f"{c.get('classname', '')}::{c.get('name', '')}" for c in root.iter("testcase")]


def check_shards(artifacts: Path) -> list[str]:
    problems = []
    for case, (shards, total) in SHARDED.items():
        dirs = sorted(artifacts.glob(f"junit-{case}-linux-*"))
        if len(dirs) != shards:
            problems.append(f"{case}: {len(dirs)} JUnit artifacts, expected {shards} (one per shard)")
            continue
        seen: list[str] = []
        for d in dirs:
            names = [n for f in sorted(d.rglob("*.xml")) for n in junit_cases(f)]
            if not names:
                problems.append(f"{d.name}: the shard ran no tests")
            seen += names
        if len(seen) != total or len(set(seen)) != total:
            problems.append(f"{case}: shards ran {len(seen)} tests ({len(set(seen))} distinct), expected {total} once each")
        else:
            print(f"pass {case}: {total} tests over {shards} shards, each once")
    covs = sorted(artifacts.glob("coverage-st-python-linux-*"))
    if len(covs) != 3:
        problems.append(f"st-python: {len(covs)} coverage artifacts, expected 3")
    return problems


def check_lanes(needs: dict, lanes: dict, lane_of: dict) -> tuple[set[str], list[str]]:
    """The lanes that ran, and the problems with the selection itself."""
    problems = []
    for job in SELECTORS:
        if needs.get(job, {}).get("result") != "success":
            problems.append(f"{job}: result {needs.get(job, {}).get('result', 'missing')}, expected success")
    for lane in sorted(set(lane_of.values())):
        if lanes.get(lane) not in ("true", "false"):
            problems.append(f"lane {lane}: {lanes.get(lane)!r} from changes, expected 'true' or 'false'")
    on = {lane for lane in lane_of.values() if lanes.get(lane) == "true"}
    for job in sorted(set(needs) - set(SELECTORS) - set(lane_of)):
        problems.append(f"{job}: in needs but in no lane")
    for job, lane in sorted(lane_of.items()):
        got = needs.get(job, {}).get("result", "missing")
        if lane not in on and got != "skipped" and job not in REPORT_ONLY:
            problems.append(f"{job}: result {got}, expected skipped (lane {lane} did not run)")
    return on, problems


def main() -> int:
    try:
        needs = json.loads(os.environ["NEEDS"])
        lanes = json.loads(os.environ["LANES"]) | json.loads(os.environ["MACOS_LANES"])
        lane_of = json.loads(os.environ["LANE_OF"])
    except (KeyError, json.JSONDecodeError) as e:
        print(f"::error::selftest_blocks_e: bad input: {e}")
        return 1
    event = os.environ.get("EVENT", "pull_request")
    warn_report_only(needs)
    on, problems = check_lanes(needs, lanes, lane_of)
    problems += check_cases(needs, event, {job for job, lane in lane_of.items() if lane in on}, on)
    for p in problems:
        print(f"::error::{p}")
    print(f"{'FAIL' if problems else 'pass'}: {len(problems)} problems (lanes run: {', '.join(sorted(on)) or 'none'})")
    return 1 if problems else 0


def warn_report_only(needs: dict) -> None:
    """A warning and a step-summary line for each report-only case that ran and did not end as its dry run should."""
    for job in REPORT_ONLY:
        got = needs.get(job, {})
        result, failed = got.get("result"), got.get("outputs", {}).get("failed")
        if result in (None, "skipped") or (result, failed) == ("success", "true"):
            continue
        ended = f"{result} with failed {failed!r}" if result == "success" else result
        line = f"hosted macOS job {job}: {ended} (report-only, does not fail this verdict)"
        print(f"::warning::{line}")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"- {line}\n")


def check_cases(needs: dict, event: str, selected: set[str], on: set[str]) -> list[str]:
    """The checks of the cases that ran."""
    problems: list[str] = []

    def result(job: str) -> str:
        return needs.get(job, {}).get("result", "missing")

    def failed(job: str) -> str | None:
        return needs.get(job, {}).get("outputs", {}).get("failed")

    for job in (j for j in PASS if j in selected):
        if result(job) != "success":
            problems.append(f"{job}: result {result(job)}, expected success")
        elif job.startswith(("t-", "e-")) and failed(job) != "false":
            problems.append(f"{job}: output failed is {failed(job)!r}, expected 'false'")
    for job in (j for j in RED if j in selected and j not in REPORT_ONLY):
        if result(job) != "success" or failed(job) != "true":
            problems.append(f"{job}: result {result(job)}, failed {failed(job)!r}; expected success with failed 'true' (dry-run)")
    if "test" in on:
        problems += check_test_lane(needs, event, result)
    if "plan" in on:
        problems += check_plan(needs, event)
    if "since" in on:
        problems += check_since(needs, event)
    if "test-report" in on:
        problems += check_test_report(needs)
    return problems


def check_test_lane(needs: dict, event: str, result) -> list[str]:
    """test.yml and ci-gate.yml: the skipped case, the dispatch-only failures, the gate verdicts, the stages
    and the sharded JUnit artifacts."""
    problems: list[str] = []
    if result("t-skipped") != "skipped":
        problems.append(f"t-skipped: result {result('t-skipped')}, expected skipped")
    dispatch = event == "workflow_dispatch"
    for job, allowed in DISPATCH_ONLY.items():
        want = allowed if dispatch else ("skipped",)
        if result(job) not in want:
            problems.append(f"{job}: result {result(job)}, expected {' or '.join(want)}")
        print(f"{job} ended {result(job)}")
    pr_gates = {job: on_pr if event == "pull_request" else off_pr for job, (on_pr, off_pr) in PR_GATES.items()}
    for job, verdict in {**GATES, **pr_gates, **(DISPATCH_GATES if dispatch else {})}.items():
        got = needs.get(job, {}).get("outputs", {}).get("verdict")
        if got != verdict:
            problems.append(f"{job}: verdict {got!r}, expected {verdict!r}")
    if not dispatch:
        for job in DISPATCH_GATES:
            if result(job) != "skipped":
                problems.append(f"{job}: result {result(job)}, expected skipped outside workflow_dispatch")

    problems += check_stages(needs, dispatch)
    problems += check_shards(Path(os.environ.get("ARTIFACTS", ".")))
    return problems


def check_plan(needs: dict, event: str) -> list[str]:
    """plan.yml on the live lane file, and actions/plan with the same outputs."""
    problems: list[str] = []
    out = needs.get("plan-live", {}).get("outputs", {})
    if json.loads(out.get("stages") or "{}") != LIVE_STAGES or out.get("staged") != "true":
        problems.append(f"plan-live: stages {out.get('stages')!r}, staged {out.get('staged')!r}; expected {LIVE_STAGES}, 'true'")
    want_lanes = LIVE_LANES.get(event)
    if want_lanes is not None:
        got = json.loads(out.get("lanes") or "{}")
        if got != want_lanes:
            problems.append(f"plan-live: lanes {got}, expected {want_lanes} on {event}")
    problems += check_plan_action(needs)
    # v2 removed routing: plan-live must not write any of the old routing outputs.
    removed = (
        "route-light",
        "route-heavy",
        "route-reason",
        "runs-on-light",
        "runs-on-heavy",
        "trusted",
        "n-light",
        "n-heavy",
        "blacksmith",
    )
    for key in removed:
        if key in out:
            problems.append(f"plan-live: wrote the removed output {key}")
    # A PR with the ci:heavy label runs the heavy tier; the assert job passes HEAVY_LABEL.
    labelled = os.environ.get("HEAVY_LABEL") == "true"
    want_heavy = {"pull_request": str(labelled).lower(), "schedule": "true", "workflow_dispatch": "true"}.get(event)
    if want_heavy and out.get("heavy") != want_heavy:
        problems.append(
            f"plan-live: heavy is {out.get('heavy')!r}, expected {want_heavy!r} on {event} ({out.get('heavy-reason')})"
        )
    return problems


def check_plan_action(needs: dict) -> list[str]:
    """actions/plan is the code path of plan.yml: same event, same lane file, so the same outputs."""
    got = needs.get("plan-action", {}).get("result", "missing")
    if got != "success":
        return [f"plan-action: result {got}, expected success"]
    out = needs.get("plan-live", {}).get("outputs", {})
    action_out = needs.get("plan-action", {}).get("outputs", {})
    # A job drops an output whose value is empty (`run` without `lane`); a workflow_call output keeps it as "".
    differing = sorted(k for k in {*out, *action_out} if out.get(k, "") != action_out.get(k, ""))
    if not out or differing:
        return [f"plan-action: outputs differ from plan-live in {differing or 'everything (plan-live has none)'}"]
    return []


def check_stages(needs: dict, dispatch: bool) -> list[str]:
    """The staged pipelines: a slow job runs only after a passing fast gate, and the required gate
    fails once the fast stage fails."""
    problems = []

    def result(job: str) -> str:
        return needs.get(job, {}).get("result", "missing")

    def verdict(job: str) -> str | None:
        return needs.get(job, {}).get("outputs", {}).get("verdict")

    for job, want in STAGE_RESULTS.items():
        if result(job) != want:
            problems.append(f"{job}: result {result(job)}, expected {want}")
    for job, want in STAGE_GATES.items():
        if verdict(job) != want:
            problems.append(f"{job}: verdict {verdict(job)!r}, expected {want!r}")
    for job, want in DISPATCH_STAGE_RESULTS.items():
        want = want if dispatch else "skipped"
        if result(job) != want:
            problems.append(f"{job}: result {result(job)}, expected {want}")
    want = "fail" if dispatch else None
    if verdict("g-stage-required") != want:
        problems.append(f"g-stage-required: verdict {verdict('g-stage-required')!r}, expected {want!r}")
    if not problems:
        print("pass stages: the slow jobs ran after a green fast stage and were skipped after a red one")
    return problems


def check_since(needs: dict, event: str) -> list[str]:
    """nightly-since.yml: the live read is well formed, a missing workflow fails closed to run,
    and a non-schedule event runs without a read. On a schedule the event case reads too."""
    problems = []
    live = needs.get("since-live", {}).get("outputs", {})
    if live.get("changed") not in ("true", "false") or not live.get("reason"):
        problems.append(f"since-live: outputs {live}")
    elif live.get("changed") == "false" and live.get("since-sha") != live.get("head-sha"):
        problems.append(f"since-live: changed false, but {live.get('since-sha')} differs from {live.get('head-sha')}")
    elif live.get("since-sha") and live.get("range") != f"{live.get('since-sha')}..{live.get('head-sha')}":
        problems.append(f"since-live: range {live.get('range')!r} does not match since-sha and head-sha")
    missing = needs.get("since-missing", {}).get("outputs", {})
    if missing.get("changed") != "true" or "does-not-exist.yml" not in (missing.get("reason") or ""):
        problems.append(f"since-missing: expected changed true naming the workflow, got {missing}")
    ev = needs.get("since-event", {}).get("outputs", {})
    if event == "schedule":
        if ev.get("changed") not in ("true", "false") or not ev.get("reason"):
            problems.append(f"since-event: outputs {ev}")
    elif ev.get("changed") != "true" or f"{event} is not a schedule" not in (ev.get("reason") or ""):
        problems.append(f"since-event: expected changed true on {event} without a read, got {ev}")
    return problems


def check_test_report(needs: dict) -> list[str]:
    """test-report.yml over fixtures/test-report/{nextest,vitest}.xml: 8 tests, one flaky, two quarantined,
    two failed, nothing gated, and no covered line in the diff."""
    out = needs.get("tr-report", {}).get("outputs", {})
    problems = []
    want = {"tests": "8", "flaky": "1", "quarantined": "2", "verdict": "pass", "diff-coverage": ""}
    for key, value in want.items():
        if out.get(key) != value:
            problems.append(f"tr-report: output {key} is {out.get(key)!r}, expected {value!r}")
    if (out.get("delta-pct") == "") != (out.get("new-tests") == ""):
        problems.append(f"tr-report: delta-pct {out.get('delta-pct')!r} and new-tests {out.get('new-tests')!r} disagree")
    results = json.loads(out.get("results") or "{}")
    if len(results.get("failed", [])) != 2:
        problems.append(f"tr-report: failed tests {results.get('failed')}, expected 2")
    return problems


if __name__ == "__main__":
    sys.exit(main())
