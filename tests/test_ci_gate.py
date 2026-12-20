"""ci-gate.yml's gate step, run with bash and jq on synthetic `needs` (docs/ci-gate.md).

The self-test workflows call the gate on real job results; these cases cover every branch of the
step, including the stages (docs/test-tiers.md#stages), without a runner.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

GATE = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-gate.yml"
SCRIPT = yaml.safe_load(GATE.read_text(encoding="utf-8"))["jobs"]["verdict"]["steps"][0]["run"]

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the gate step runs jq")


def gate(tmp_path: Path, needs: dict[str, str], **inputs: str) -> tuple[str, list[str]]:
    """The verdict and the ::error:: lines for `needs` (job id to result) and the gate inputs."""
    out = tmp_path / "out"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "DRAFT": inputs.pop("draft", "false"),
        "NEEDS": json.dumps({k: {"result": v} for k, v in needs.items()}),
        "PLAN": inputs.pop("plan", ""),
        "PLANNER": inputs.pop("planner", "plan"),
        "ADAPTER": inputs.pop("adapter", "booleans"),
        "ADVISORY": inputs.pop("advisory", ""),
        "STAGE": inputs.pop("stage", ""),
        "STAGES": inputs.pop("stages", ""),
        "STAGE_GATE": inputs.pop("stage_gate", ""),
        "DRY_RUN": "false",
    }
    assert not inputs, f"unknown inputs {inputs}"
    proc = subprocess.run(["bash", "-c", SCRIPT], env=env, capture_output=True, text=True, check=False)
    verdict = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())["verdict"]
    assert (proc.returncode == 0) == (verdict == "pass"), proc.stdout + proc.stderr
    errors = [line.removeprefix("::error::") for line in proc.stdout.splitlines() if line.startswith("::error::")]
    return verdict, errors


PLAN = json.dumps({"lint": True, "unit": True, "integration": True, "e2e": False})
STAGES = json.dumps({"lint": "fast", "unit": "fast", "integration": "slow", "e2e": "slow"})
FAST_OK = {"plan": "success", "lint": "success", "unit": "success"}


# --- behavior without stages, as before


def test_selected_jobs_pass_and_unselected_jobs_skip(tmp_path):
    needs = {**FAST_OK, "integration": "success", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN) == ("pass", [])


@pytest.mark.parametrize(
    ("needs", "error"),
    [
        ({**FAST_OK, "integration": "skipped", "e2e": "skipped"}, "integration: selected, result skipped"),
        ({**FAST_OK, "integration": "success", "e2e": "success"}, "e2e: not selected, result success"),
        (
            {**FAST_OK, "integration": "success"},
            "plan keys e2e,integration,lint,unit differ from the gated jobs integration,lint,unit",
        ),
        ({**FAST_OK, "plan": "failure", "integration": "success", "e2e": "skipped"}, "plan: failure"),
    ],
)
def test_a_mismatch_fails(tmp_path, needs, error):
    assert gate(tmp_path, needs, plan=PLAN) == ("fail", [error])


# The four synthetic cases that self-test.yml ran as workflow calls, with their inputs unchanged.
@pytest.mark.parametrize(
    ("needs", "plan", "verdict"),
    [
        ({"changes": "success", "lint": "success", "rust": "skipped"}, '{"lint":true,"rust":false}', "pass"),
        ({"changes": "success", "lint": "skipped", "rust": "skipped"}, '{"lint":true,"rust":false}', "fail"),
        ({"changes": "success", "lint": "success"}, '{"lint":true,"rust":false}', "fail"),
        ({"changes": "failure", "lint": "skipped"}, "", "fail"),
    ],
    ids=["gate-pass", "gate-unexpected-skip", "gate-extra-key", "gate-no-plan"],
)
def test_the_former_self_test_gate_cases(tmp_path, needs, plan, verdict):
    assert gate(tmp_path, needs, plan=plan, planner="changes")[0] == verdict


def test_a_draft_fails_the_required_gate(tmp_path):
    verdict, errors = gate(tmp_path, {**FAST_OK, "integration": "success", "e2e": "skipped"}, plan=PLAN, draft="true")
    assert verdict == "fail"
    assert "Mark the PR ready for review" in errors[0]


def test_none_needs_every_job_green(tmp_path):
    assert gate(tmp_path, {"lint": "success", "unit": "failure"}, adapter="none") == ("fail", ["unit: result failure"])


# --- the fast gate


def test_the_fast_gate_judges_only_fast_lanes(tmp_path):
    assert gate(tmp_path, FAST_OK, plan=PLAN, stage="fast", stages=STAGES) == ("pass", [])


def test_the_fast_gate_fails_on_a_failed_fast_job(tmp_path):
    needs = {**FAST_OK, "lint": "failure"}
    assert gate(tmp_path, needs, plan=PLAN, stage="fast", stages=STAGES) == ("fail", ["lint: selected, result failure"])


def test_the_fast_gate_ignores_the_draft_state_but_not_a_failure(tmp_path):
    assert gate(tmp_path, FAST_OK, plan=PLAN, stage="fast", stages=STAGES, draft="true") == ("pass", [])
    verdict, _ = gate(tmp_path, {**FAST_OK, "unit": "failure"}, plan=PLAN, stage="fast", stages=STAGES, draft="true")
    assert verdict == "fail"


def test_the_fast_gate_passes_when_no_fast_job_is_selected(tmp_path):
    plan = json.dumps({"lint": False, "unit": False, "integration": True, "e2e": False})
    needs = {"plan": "success", "lint": "skipped", "unit": "skipped"}
    assert gate(tmp_path, needs, plan=plan, stage="fast", stages=STAGES) == ("pass", [])


@pytest.mark.parametrize(
    ("needs", "stages", "error"),
    [
        (FAST_OK, "", "stage fast needs stages"),
        (FAST_OK, "{not json", "stages is not a JSON object"),
        (
            FAST_OK,
            json.dumps({"lint": "fast", "unit": "fast", "integration": "later", "e2e": "slow"}),
            "stages values must be fast or slow",
        ),
        (
            FAST_OK,
            json.dumps({"lint": "fast", "unit": "fast"}),
            "stages keys lint,unit differ from the plan keys e2e,integration,lint,unit",
        ),
        ({**FAST_OK, "integration": "success"}, STAGES, "slow jobs integration in the fast gate"),
        ({"plan": "success", "lint": "success"}, STAGES, "plan keys lint,unit differ from the gated jobs lint"),
    ],
)
def test_a_bad_stage_setup_fails_the_fast_gate(tmp_path, needs, stages, error):
    verdict, errors = gate(tmp_path, needs, plan=PLAN, stage="fast", stages=stages)
    assert verdict == "fail"
    assert len(errors) == 1
    assert errors[0].startswith(error)


def test_a_slow_job_marked_advisory_is_still_refused_in_the_fast_gate(tmp_path):
    needs = {**FAST_OK, "integration": "success"}
    verdict, errors = gate(tmp_path, needs, plan=PLAN, stage="fast", stages=STAGES, advisory="integration")
    assert verdict == "fail"
    assert errors == ["slow jobs integration in the fast gate"]


@pytest.mark.parametrize(
    ("inputs", "error"),
    [
        (
            {"stage": "fast", "stages": STAGES, "stage_gate": "fast-gate"},
            "pass stage fast (fast gate) or stage-gate (required gate), not both",
        ),
        ({"adapter": "none", "stage": "fast"}, "stage and stages need plan-adapter booleans or matrix"),
        ({"adapter": "none", "stages": STAGES}, "stage and stages need plan-adapter booleans or matrix"),
    ],
)
def test_conflicting_stage_inputs_fail(tmp_path, inputs, error):
    verdict, errors = gate(tmp_path, FAST_OK, plan=PLAN, **inputs)
    assert verdict == "fail"
    assert errors == [error]


def test_an_unknown_stage_fails(tmp_path):
    assert gate(tmp_path, FAST_OK, plan=PLAN, stage="slow", stages=STAGES) == (
        "fail",
        ["stage must be empty or fast, not 'slow'"],
    )


def test_the_fast_gate_works_with_a_matrix_plan(tmp_path):
    plan = json.dumps({"lint": True, "unit": ["a"], "integration": [], "e2e": False})
    needs = {**FAST_OK}
    assert gate(tmp_path, needs, plan=plan, adapter="matrix", stage="fast", stages=STAGES) == ("pass", [])


# --- the required gate of a staged caller


def test_the_required_gate_passes_a_green_staged_run(tmp_path):
    needs = {**FAST_OK, "fast-gate": "success", "integration": "success", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate", stages=STAGES) == ("pass", [])


def test_the_required_gate_names_the_slow_jobs_a_failed_fast_stage_skipped(tmp_path):
    needs = {**FAST_OK, "lint": "failure", "fast-gate": "failure", "integration": "skipped", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate", stages=STAGES) == (
        "fail",
        [
            "fast-gate: the fast stage failed (result failure)",
            "lint: selected, result failure",
            "integration: selected, skipped because the fast stage failed",
        ],
    )


def test_a_skipped_fast_job_keeps_its_own_diagnostic_in_the_required_gate(tmp_path):
    needs = {**FAST_OK, "unit": "skipped", "fast-gate": "failure", "integration": "skipped", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate", stages=STAGES) == (
        "fail",
        [
            "fast-gate: the fast stage failed (result failure)",
            "unit: selected, result skipped",
            "integration: selected, skipped because the fast stage failed",
        ],
    )


def test_without_stages_the_required_gate_reports_a_plain_skip(tmp_path):
    needs = {**FAST_OK, "lint": "failure", "fast-gate": "failure", "integration": "skipped", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate") == (
        "fail",
        [
            "fast-gate: the fast stage failed (result failure)",
            "lint: selected, result failure",
            "integration: selected, result skipped",
        ],
    )


@pytest.mark.parametrize("stages", ["null", "[]", '"fast"'])
def test_stages_that_is_no_object_fails_the_required_gate(tmp_path, stages):
    needs = {**FAST_OK, "fast-gate": "success", "integration": "success", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate", stages=stages) == ("fail", ["stages is not a JSON object"])


def test_the_required_gate_fails_when_the_named_fast_gate_is_absent(tmp_path):
    needs = {**FAST_OK, "integration": "success", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stage_gate="fast-gate") == (
        "fail",
        ["fast-gate: the fast stage failed (result missing)"],
    )


def test_a_stage_gate_that_is_a_lane_fails(tmp_path):
    needs = {**FAST_OK, "integration": "success", "e2e": "skipped"}
    verdict, errors = gate(tmp_path, needs, plan=PLAN, stage_gate="lint")
    assert verdict == "fail"
    assert "stage-gate lint is a plan key" in errors


def test_without_stage_gate_a_job_named_fast_gate_stays_a_gated_job(tmp_path):
    needs = {**FAST_OK, "fast-gate": "success", "integration": "success", "e2e": "skipped"}
    verdict, errors = gate(tmp_path, needs, plan=PLAN)
    assert verdict == "fail"
    assert errors == ["plan keys e2e,integration,lint,unit differ from the gated jobs e2e,fast-gate,integration,lint,unit"]


def test_none_takes_a_stage_gate(tmp_path):
    needs = {"lint": "failure", "fast-gate": "failure", "integration": "skipped"}
    assert gate(tmp_path, needs, adapter="none", stage_gate="fast-gate") == (
        "fail",
        [
            "fast-gate: the fast stage failed (result failure)",
            "lint: result failure",
            "integration: result skipped",
        ],
    )
    green = {"lint": "success", "fast-gate": "success", "integration": "success"}
    assert gate(tmp_path, green, adapter="none", stage_gate="fast-gate") == ("pass", [])
