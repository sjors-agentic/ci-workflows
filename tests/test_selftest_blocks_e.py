import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import selftest_blocks_e

OUTPUTS = {"lanes": '{"lint":true}', "heavy": "false"}


def needs(planner: str, action_result: str, action_outputs: dict | None = None) -> dict:
    return {
        "plan-scope": {"result": "success", "outputs": {"planner": planner}},
        "plan-live": {"result": "success", "outputs": OUTPUTS},
        "plan-action": {"result": action_result, "outputs": action_outputs or {}},
    }


def test_plan_action_must_run_and_match_when_a_planner_file_changed():
    assert selftest_blocks_e.check_plan_action(needs("true", "success", OUTPUTS)) == []
    assert "differ" in selftest_blocks_e.check_plan_action(needs("true", "success", {**OUTPUTS, "heavy": "true"}))[0]
    assert "expected success" in selftest_blocks_e.check_plan_action(needs("true", "skipped"))[0]


def test_plan_action_must_be_skipped_when_no_planner_file_changed():
    assert selftest_blocks_e.check_plan_action(needs("false", "skipped")) == []
    assert "expected skipped" in selftest_blocks_e.check_plan_action(needs("false", "success", OUTPUTS))[0]


def test_plan_scope_must_report_a_boolean():
    assert "planner output" in selftest_blocks_e.check_plan_action({"plan-live": {"outputs": OUTPUTS}})[0]
