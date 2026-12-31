"""scripts/selftest_blocks_e.py: the lane selection and the plan-action check (docs/README.md#self-test-selection)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import selftest_blocks_e

OUTPUTS = {"lanes": '{"lint":true}', "heavy": "false"}
LANE_OF = {"t-rust": "test", "plan-live": "plan", "plan-action": "plan", "tr-report": "test-report"}


def plan_needs(action_result: str, action_outputs: dict | None = None) -> dict:
    return {
        "plan-live": {"result": "success", "outputs": OUTPUTS},
        "plan-action": {"result": action_result, "outputs": action_outputs or {}},
    }


def test_plan_action_must_run_and_match_plan_live():
    assert selftest_blocks_e.check_plan_action(plan_needs("success", OUTPUTS)) == []
    assert "differ" in selftest_blocks_e.check_plan_action(plan_needs("success", {**OUTPUTS, "heavy": "true"}))[0]
    assert "expected success" in selftest_blocks_e.check_plan_action(plan_needs("skipped"))[0]


def test_a_release_pr_needs_the_pr_head_on_both_sides():
    pr_head, merge_commit = "3c2fd5c65915f6cb169f95590e6ed5d1b00434c8", "9" * 40
    live = {**OUTPUTS, "head-sha": pr_head, "release-pr": "true"}
    needs = plan_needs("success", live)
    needs["plan-live"]["outputs"] = live
    assert selftest_blocks_e.check_plan_action(needs) == []
    needs["plan-action"]["outputs"] = {**live, "head-sha": merge_commit}
    assert selftest_blocks_e.check_plan_action(needs) == ["plan-action: outputs differ from plan-live in ['head-sha']"]


def results(**by_job: str) -> dict:
    return {"changes": {"result": "success"}, **{job.replace("_", "-"): {"result": r} for job, r in by_job.items()}}


def test_a_lane_that_did_not_run_must_skip_its_cases():
    lanes = {"test": "true", "plan": "false", "test-report": "false"}
    needs = results(t_rust="success", plan_live="skipped", plan_action="skipped", tr_report="skipped")
    on, problems = selftest_blocks_e.check_lanes(needs, lanes, LANE_OF)
    assert (on, problems) == ({"test"}, [])
    _, problems = selftest_blocks_e.check_lanes({**needs, "plan-live": {"result": "success"}}, lanes, LANE_OF)
    assert problems == ["plan-live: result success, expected skipped (lane plan did not run)"]


def test_a_broken_selection_fails():
    needs = results(t_rust="success", plan_live="success", plan_action="success", tr_report="success")
    lanes = {"test": "true", "plan": "true", "test-report": "true"}
    assert selftest_blocks_e.check_lanes(needs, lanes, LANE_OF)[1] == []
    assert selftest_blocks_e.check_lanes(needs, {**lanes, "plan": ""}, LANE_OF)[1]
    assert selftest_blocks_e.check_lanes({**needs, "changes": {"result": "failure"}}, lanes, LANE_OF)[1]
    assert selftest_blocks_e.check_lanes({**needs, "stray": {"result": "success"}}, lanes, LANE_OF)[1]


def test_only_the_lanes_that_ran_are_checked():
    """A selected case that skipped fails; an unselected lane's checks do not run."""
    needs = results(tr_report="skipped")
    problems = selftest_blocks_e.check_cases(needs, "pull_request", {"tr-report"}, {"test-report"})
    assert "tr-report: result skipped, expected success" in problems
    assert not [p for p in problems if p.startswith(("t-", "plan-", "since-"))]


def test_a_hosted_macos_case_must_skip_on_a_pull_request_and_run_elsewhere():
    selected, on = {"e-desktop-macos"}, {"e2e-macos"}

    def problems(event: str, result: str) -> list[str]:
        needs = {"e-desktop-macos": {"result": result, "outputs": {"failed": "true"}}}
        return selftest_blocks_e.check_cases(needs, event, selected, on)

    assert problems("pull_request", "skipped") == []
    assert problems("pull_request", "success") == ["e-desktop-macos: result success, expected skipped on pull_request"]
    for event in ("schedule", "workflow_dispatch"):
        assert problems(event, "success") == []
        assert problems(event, "skipped")


def test_the_since_event_case_reads_on_a_schedule_only():
    def problems(event: str, changed: str, reason: str) -> list[str]:
        live = {"changed": "true", "reason": "r", "head-sha": "a", "since-sha": "", "range": ""}
        needs = {
            "since-live": {"outputs": live},
            "since-missing": {"outputs": {"changed": "true", "reason": "does-not-exist.yml"}},
            "since-event": {"outputs": {"changed": changed, "reason": reason}},
        }
        return selftest_blocks_e.check_since(needs, event)

    assert problems("schedule", "false", "tested at this head") == []
    assert problems("schedule", "", "")
    assert problems("workflow_dispatch", "true", "workflow_dispatch is not a schedule; the heavy tier runs") == []
    assert problems("workflow_dispatch", "false", "tested at this head")
