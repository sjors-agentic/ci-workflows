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
from gha_expr import condition, render

GATE = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-gate.yml"
STEPS = {s.get("id"): s for s in yaml.safe_load(GATE.read_text(encoding="utf-8"))["jobs"]["verdict"]["steps"]}
SCRIPT = STEPS["gate"]["run"]
SHARED = Path(__file__).resolve().parent.parent / "scripts" / "snippets" / "ci-gate.sh"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the gate step runs jq")


def gate(tmp_path: Path, needs: dict[str, str], outputs: dict | None = None, **inputs: str) -> tuple[str, list[str]]:
    """The verdict and the ::error:: lines for `needs` (job id to result), the jobs' outputs and the gate inputs."""
    out = tmp_path / "out"
    outs = outputs or {}
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "DRAFT": inputs.pop("draft", "false"),
        "NEEDS": inputs.pop("raw_needs", None)
        or json.dumps({k: {"result": v, **({"outputs": outs[k]} if k in outs else {})} for k, v in needs.items()}),
        "PLAN": inputs.pop("plan", ""),
        "PLANNER": inputs.pop("planner", "plan"),
        "ADAPTER": inputs.pop("adapter", "booleans"),
        "ADVISORY": inputs.pop("advisory", ""),
        "STAGE": inputs.pop("stage", ""),
        "STAGES": inputs.pop("stages", ""),
        "STAGE_GATE": inputs.pop("stage_gate", ""),
        "RETRIES": inputs.pop("retries", ""),
        "DRY_RUN": "false",
    }
    # ci-gate.yml's folded checks (pr-title, heavy-gate) pass their step results as these variables.
    env["DRY_RUN"] = inputs.pop("dry_run", "false")
    for name in ("PR_TITLE", "TITLE_VERDICT", "TITLE_OVERRIDE", "HEAVY_GATE", "HEAVY_JOB", "HEAVY_OUTCOME",
                 "HEAVY_VERDICT", "RELEASE_PR", "RELEASE_PR_NEEDS", "PR_MERGED", "PR_OPEN", "DRAFT_VERDICT"):  # fmt: skip
        if name.lower() in inputs:
            env[name] = inputs.pop(name.lower())
    assert not inputs, f"unknown inputs {inputs}"
    proc = subprocess.run(["bash", "-c", SCRIPT], env=env, capture_output=True, text=True, check=False)
    (tmp_path / "stdout").write_text(proc.stdout, encoding="utf-8")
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


# --- stages without a fast gate job: the slow jobs `needs` the fast jobs directly


def test_a_failed_fast_job_explains_the_skipped_slow_jobs_without_a_fast_gate(tmp_path):
    needs = {"plan": "success", "lint": "success", "unit": "failure", "integration": "skipped", "e2e": "skipped"}
    verdict, errors = gate(tmp_path, needs, plan=PLAN, stages=STAGES)
    assert verdict == "fail"
    assert "unit: selected, result failure" in errors
    assert "integration: selected, skipped because the fast stage failed" in errors
    assert not any(e.startswith("e2e") for e in errors)


def test_a_skipped_slow_job_is_still_an_error_when_no_fast_job_failed(tmp_path):
    needs = {**FAST_OK, "integration": "skipped", "e2e": "skipped"}
    verdict, errors = gate(tmp_path, needs, plan=PLAN, stages=STAGES)
    assert verdict == "fail"
    assert errors == ["integration: selected, result skipped"]


def test_every_selected_job_passing_with_stages_and_no_fast_gate_passes(tmp_path):
    needs = {**FAST_OK, "integration": "success", "e2e": "skipped"}
    assert gate(tmp_path, needs, plan=PLAN, stages=STAGES) == ("pass", [])


# --- retries: a job, its retry planner and its retry fold into one plan key

RETRY_PLAN = json.dumps({"lint": True, "tests": True, "wheels": False})
RETRIES = json.dumps({"tests": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"}})
RETRY_NEEDS = {"plan": "success", "lint": "success", "wheels": "skipped"}


def test_a_first_run_that_passes_needs_no_retry(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "success", "test-retry-plan": "success", "test-retry": "skipped"}
    outputs = {"test-retry-plan": {"retry": "false"}}
    assert gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES) == ("pass", [])


def test_an_infrastructure_failure_that_passes_its_retry_passes(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "failure", "test-retry-plan": "success", "test-retry": "success"}
    outputs = {"test-retry-plan": {"retry": "true"}}
    assert gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES) == ("pass", [])


def test_a_retry_that_fails_fails_the_gate_under_the_plan_key(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "failure", "test-retry-plan": "success", "test-retry": "failure"}
    outputs = {"test-retry-plan": {"retry": "true"}}
    assert gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES) == ("fail", ["tests: selected, result failure"])


def test_a_shard_failure_with_no_retry_planned_fails(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "failure", "test-retry-plan": "success", "test-retry": "skipped"}
    outputs = {"test-retry-plan": {"retry": "false"}}
    assert gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES)[0] == "fail"


def test_a_passing_retry_does_not_rescue_a_plan_that_never_asked_for_it(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "failure", "test-retry-plan": "success", "test-retry": "success"}
    assert gate(tmp_path, needs, {"test-retry-plan": {"retry": ""}}, plan=RETRY_PLAN, retries=RETRIES)[0] == "fail"


RETRY_JOBS = {"test-shard": "success", "test-retry-plan": "skipped", "test-retry": "skipped"}


@pytest.mark.parametrize("missing", list(RETRY_JOBS))
def test_a_missing_retry_group_job_fails_the_gate_even_when_the_first_run_passed(tmp_path, missing):
    needs = {**RETRY_NEEDS, **{k: v for k, v in RETRY_JOBS.items() if k != missing}}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=RETRIES)
    assert (verdict, errors) == ("fail", [f"retries tests: {missing} is not in needs"])


def test_a_missing_first_job_is_not_rescued_by_a_passing_retry(tmp_path):
    needs = {**RETRY_NEEDS, "test-retry-plan": "success", "test-retry": "success"}
    outputs = {"test-retry-plan": {"retry": "true"}}
    verdict, errors = gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES)
    assert (verdict, errors) == ("fail", ["retries tests: test-shard is not in needs"])


def test_a_failed_retry_planner_does_not_authorize_a_recovery(tmp_path):
    needs = {**RETRY_NEEDS, "test-shard": "failure", "test-retry-plan": "failure", "test-retry": "success"}
    outputs = {"test-retry-plan": {"retry": "true"}}
    verdict, errors = gate(tmp_path, needs, outputs, plan=RETRY_PLAN, retries=RETRIES)
    assert (verdict, errors) == ("fail", ["tests: selected, result failure"])


def test_a_fold_never_overwrites_an_unrelated_need(tmp_path):
    needs = {**RETRY_NEEDS, "tests": "failure", **RETRY_JOBS}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=RETRIES)
    assert (verdict, errors) == ("fail", ["retries tests: the plan key names another job"])


def test_a_fold_into_the_first_job_id_is_allowed(tmp_path):
    retries = json.dumps({"tests": {"job": "tests", "plan": "test-retry-plan", "retry": "test-retry"}})
    needs = {**RETRY_NEEDS, "tests": "success", "test-retry-plan": "skipped", "test-retry": "skipped"}
    assert gate(tmp_path, needs, plan=RETRY_PLAN, retries=retries) == ("pass", [])


def test_two_mappings_may_not_share_a_job(tmp_path):
    retries = json.dumps(
        {
            "tests": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"},
            "wheels": {"job": "wheel-build", "plan": "test-retry-plan", "retry": "wheel-retry"},
        }
    )
    needs = {"plan": "success", "lint": "success", **RETRY_JOBS, "wheel-build": "skipped", "wheel-retry": "skipped"}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=retries)
    assert verdict == "fail"
    assert errors[0].startswith("retries name one job in two places")


@pytest.mark.parametrize(
    ("mapping", "reserved"),
    [
        ({"plan": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"}}, "plan"),
        ({"tests": {"job": "plan", "plan": "test-retry-plan", "retry": "test-retry"}}, "plan"),
        ({"fast-gate": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"}}, "fast-gate"),
    ],
)
def test_a_retry_mapping_may_not_name_the_planner_or_the_stage_gate(tmp_path, mapping, reserved):
    needs = {"lint": "success", "wheels": "skipped", "fast-gate": "success", **RETRY_JOBS}
    if reserved != "plan" or "tests" in mapping:
        needs["plan"] = "success"
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=json.dumps(mapping), stage_gate="fast-gate",
                           stages=json.dumps({"lint": "fast", "tests": "slow", "wheels": "slow"}))  # fmt: skip
    assert verdict == "fail"
    assert f"{reserved} is the planner or the stage-gate job" in errors[0]


def test_a_blank_planner_fails_an_adapter_that_reads_a_plan(tmp_path):
    retries = json.dumps({"": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"}})
    needs = {"lint": "success", **RETRY_JOBS}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=retries, planner="")
    assert verdict == "fail"
    assert errors[0].startswith("planner must name the planner job")


def test_a_blank_planner_is_fine_without_a_plan(tmp_path):
    assert gate(tmp_path, {"lint": "success"}, planner="", adapter="none") == ("pass", [])


@pytest.mark.parametrize(
    "retries",
    [
        '{"": {"job": "test-shard", "plan": "test-retry-plan", "retry": "test-retry"}}',
        '{"tests": {"job": "", "plan": "test-retry-plan", "retry": "test-retry"}}',
    ],
)
def test_retry_keys_and_ids_must_be_non_empty(tmp_path, retries):
    needs = {**RETRY_NEEDS, **RETRY_JOBS}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=retries)
    assert verdict == "fail"
    assert errors[0].startswith("retries must be a JSON object")


@pytest.mark.parametrize("raw", [" ", "\n", "[]", "null", "{}", '{"plan": {"result": "success"}} {}'])
def test_needs_must_be_one_non_empty_object(tmp_path, raw):
    verdict, errors = gate(tmp_path, {}, raw_needs=raw, adapter="none")
    assert (verdict, errors) == ("fail", ["needs must be toJSON(needs) of the gate job: one non-empty JSON object"])


def test_an_empty_needs_string_fails_the_gate(tmp_path):
    # An empty NEEDS (the input left blank) reaches the script as "", which `or` cannot carry: run it directly.
    out = tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "s"),
           "DRAFT": "false", "NEEDS": "", "PLAN": "", "PLANNER": "plan", "ADAPTER": "booleans", "ADVISORY": "",
           "STAGE": "", "STAGES": "", "STAGE_GATE": "", "RETRIES": "", "DRY_RUN": "false"}  # fmt: skip
    proc = subprocess.run(["bash", str(SHARED)], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert "verdict=fail" in out.read_text(encoding="utf-8")


def test_an_unselected_job_with_retries_skips(tmp_path):
    plan = json.dumps({"lint": True, "tests": False, "wheels": False})
    needs = {**RETRY_NEEDS, "test-shard": "skipped", "test-retry-plan": "skipped", "test-retry": "skipped"}
    assert gate(tmp_path, needs, plan=plan, retries=RETRIES) == ("pass", [])


@pytest.mark.parametrize("retries", ["[]", "{bad", '{"tests": {"job": "a"}}', '{"tests": "a"}'])
def test_retries_must_be_an_object_of_job_plan_retry(tmp_path, retries):
    needs = {**RETRY_NEEDS, "test-shard": "success"}
    verdict, errors = gate(tmp_path, needs, plan=RETRY_PLAN, retries=retries)
    assert verdict == "fail"
    assert errors and errors[0].startswith("retries must be a JSON object")


# --- folded checks: pr-title and heavy-gate (docs/ci-gate.md#folded-checks) ------------------------

NONE_OK = {"build": "success"}


@pytest.mark.parametrize(
    ("title_verdict", "expected"),
    [
        ("pass", ("pass", [])),
        ("fail", ("fail", ["pr-title: the PR title fails the check (step Check the title)"])),
        ("", ("fail", ["pr-title: the title check did not finish"])),
    ],
    ids=["good-title", "bad-title", "title-step-failed"],
)
def test_pr_title_folds_the_title_verdict_into_the_gate(tmp_path, title_verdict, expected):
    assert gate(tmp_path, NONE_OK, adapter="none", pr_title="true", title_verdict=title_verdict) == expected


def test_pr_title_off_or_not_expected_ignores_the_title(tmp_path):
    # PR_TITLE is false off pull_request (merge_group skips the check) and when the input is off.
    assert gate(tmp_path, NONE_OK, adapter="none", pr_title="false", title_verdict="") == ("pass", [])


def test_a_bad_title_is_reported_next_to_a_failed_job(tmp_path):
    verdict, errors = gate(tmp_path, {"build": "failure"}, adapter="none", pr_title="true", title_verdict="fail")
    assert verdict == "fail"
    assert errors == ["build: result failure", "pr-title: the PR title fails the check (step Check the title)"]


@pytest.mark.parametrize(
    ("outcome", "verdict", "release", "expected"),
    [
        ("success", "pass", "false", []),
        ("success", "pass", "true", []),
        ("skipped", "", "false", []),
        ("failure", "fail", "false", ["heavy-gate: the heavy tier or a release-pr-needs job did not pass (step heavy-gate)"]),
        ("success", "fail", "true", ["heavy-gate: the heavy tier or a release-pr-needs job did not pass (step heavy-gate)"]),
        ("skipped", "", "true", ["heavy-gate: heavy was skipped; a release PR must run the heavy tier"]),
        ("skipped", "", "", ["heavy-gate: the release-PR check did not finish"]),
        ("", "", "false", ["heavy-gate: the heavy-gate step did not finish"]),
    ],
    ids=["ran", "ran-release-pr", "skipped", "failed", "dry-run-fail", "skipped-release-pr", "no-release-check", "no-outcome"],
)
def test_heavy_gate_folds_the_heavy_gate_step_into_the_gate(tmp_path, outcome, verdict, release, expected):
    got = gate(tmp_path, {"plan": "success", "heavy": "skipped" if outcome == "skipped" else "success"},
               plan=json.dumps({"heavy": outcome != "skipped"}), heavy_gate="true", heavy_job="heavy",
               heavy_outcome=outcome, heavy_verdict=verdict, release_pr=release)  # fmt: skip
    assert got == ("fail" if expected else "pass", expected)


HEAVY_STEP = STEPS["heavy"]["run"]


def heavy_step(tmp_path: Path, needs: dict[str, str], *, release: str = "false", req: str = "", dry_run: str = "false"):
    """The heavy-gate step's exit code, verdict output and ::error:: lines."""
    out = tmp_path / "heavy-out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "HEAVY_JOB": "heavy", "RELEASE_PR": release,
           "RELEASE_PR_NEEDS": req, "DRY_RUN": dry_run,
           "NEEDS": json.dumps({k: {"result": v} for k, v in needs.items()})}  # fmt: skip
    proc = subprocess.run(["bash", "-c", HEAVY_STEP], env=env, capture_output=True, text=True, check=False)
    verdict = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())["verdict"]
    errors = [line.removeprefix("::error::") for line in proc.stdout.splitlines() if line.startswith("::error::")]
    return proc.returncode, verdict, errors


@pytest.mark.parametrize(
    ("needs", "release", "expected"),
    [
        ({"heavy": "success", "supply-chain": "skipped", "fuzz": "skipped"}, "false", (0, "pass", [])),
        ({"heavy": "success", "supply-chain": "success", "fuzz": "success"}, "true", (0, "pass", [])),
        ({"heavy": "failure", "supply-chain": "success", "fuzz": "success"}, "false",
         (1, "fail", ["heavy-gate: heavy: result failure"])),
        ({"heavy": "cancelled", "supply-chain": "success", "fuzz": "success"}, "false",
         (1, "fail", ["heavy-gate: heavy: result cancelled"])),
        ({"heavy": "success", "supply-chain": "skipped", "fuzz": "success"}, "true",
         (1, "fail", ["heavy-gate: supply-chain: result skipped; a release PR needs success"])),
        ({"heavy": "success", "supply-chain": "success", "fuzz": "failure"}, "true",
         (1, "fail", ["heavy-gate: fuzz: result failure; a release PR needs success"])),
        ({"heavy": "success", "supply-chain": "success"}, "false",
         (1, "fail", ["heavy-gate: fuzz: in release-pr-needs, not in needs"])),
        ({"supply-chain": "success", "fuzz": "success"}, "false", (1, "fail", ["heavy-gate: heavy: not in needs"])),
    ],
    ids=["ran", "release-pr", "shard-failed", "cancelled", "release-pr-no-audit", "release-pr-fuzz-failed",
         "typo-in-release-pr-needs", "no-heavy-job"],
)  # fmt: skip
def test_the_heavy_gate_step_applies_heavy_gates_rules(tmp_path, needs, release, expected):
    assert heavy_step(tmp_path, needs, release=release, req="supply-chain fuzz") == expected


def test_the_heavy_gate_step_reports_and_exits_0_on_a_dry_run(tmp_path):
    assert heavy_step(tmp_path, {"heavy": "failure"}, dry_run="true") == (0, "fail", ["heavy-gate: heavy: result failure"])


# --- review round 1 of #211: regressions -------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
VERDICT_STEPS = yaml.safe_load(GATE.read_text(encoding="utf-8"))["jobs"]["verdict"]["steps"]
UNPACK = next(s for s in VERDICT_STEPS if s.get("name") == "Unpack ciwf scripts")


def test_a_skipped_heavy_job_still_needs_every_release_pr_need_in_needs(tmp_path):
    # An ordinary PR leaves heavy out, so the heavy-gate step is skipped; a typo must still fail the gate.
    verdict, errors = gate(tmp_path, {"plan": "success", "heavy": "skipped"}, plan=json.dumps({"heavy": False}),
                           heavy_gate="true", heavy_job="heavy", heavy_outcome="skipped", heavy_verdict="",
                           release_pr="false", release_pr_needs="supply-chain")  # fmt: skip
    assert (verdict, errors) == ("fail", ["heavy-gate: supply-chain is in release-pr-needs, not in needs"])


def test_a_skipped_heavy_job_still_needs_the_heavy_job_in_needs(tmp_path):
    verdict, errors = gate(tmp_path, {"plan": "success", "lint": "success"}, plan=json.dumps({"lint": True}),
                           heavy_gate="true", heavy_job="heavy", heavy_outcome="skipped", heavy_verdict="",
                           release_pr="false")  # fmt: skip
    assert (verdict, errors) == ("fail", ["heavy-gate: heavy is not in needs"])


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs /bin/bash")
def test_the_gate_runs_under_the_systems_bin_bash(tmp_path):
    # macOS ships Bash 3.2, where an empty array is unbound under set -u; the default gate must still pass.
    out = tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "s"),
           "DRAFT": "false", "NEEDS": json.dumps({"build": {"result": "success"}}), "PLAN": "", "PLANNER": "plan",
           "ADAPTER": "none", "ADVISORY": "", "STAGE": "", "STAGES": "", "STAGE_GATE": "", "RETRIES": "",
           "DRY_RUN": "false"}  # fmt: skip
    proc = subprocess.run(["/bin/bash", str(SHARED)], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "verdict=pass" in out.read_text(encoding="utf-8")


def test_a_title_override_without_dry_run_fails_the_gate(tmp_path):
    verdict, errors = gate(tmp_path, NONE_OK, adapter="none", pr_title="true", title_verdict="pass",
                           title_override="feat: a synthetic title")  # fmt: skip
    assert verdict == "fail"
    assert errors == ["pr-title: pr-title-test-override is for the self-test only and needs dry-run"]


def _ctx(event: str, **inputs: object) -> dict[str, object]:
    base: dict[str, object] = {"inputs.pr-title": False, "inputs.heavy-gate": False, "inputs.dry-run": False,
                               "inputs.pr-title-test-override": ""}  # fmt: skip
    base.update({f"inputs.{k.replace('_', '-')}": v for k, v in inputs.items()})
    return {**base, "github.event_name": event}


@pytest.mark.parametrize(
    ("event", "inputs", "runs"),
    [
        ("pull_request", {"pr_title": True}, True),
        ("merge_group", {"pr_title": True}, False),
        ("merge_group", {"pr_title": True, "pr_title_test_override": "feat: x"}, False),
        ("merge_group", {"pr_title": True, "pr_title_test_override": "feat: x", "dry_run": True}, True),
        ("merge_group", {"heavy_gate": True}, True),
    ],
    ids=["pr", "queue", "queue-override-no-dry-run", "queue-self-test", "heavy-gate"],
)
def test_the_title_check_and_its_python_run_only_where_the_title_is_checked(event, inputs, runs):
    ctx = _ctx(event, **inputs)
    assert condition(UNPACK["if"], ctx) == runs
    title_runs = runs and not inputs.get("heavy_gate")
    assert condition(STEPS["title"]["if"], ctx) == title_runs
    assert render(STEPS["gate"]["env"]["PR_TITLE"], ctx) == title_runs


def release_step(
    tmp_path: Path, pr: dict | None, glob: str, bot: str, *, event: str = "pull_request", raw: object = None
) -> tuple[int, str]:
    """The Release PR step's exit code and output, with ciwf from scripts/ as the unpack step leaves it.
    `raw` is the whole event payload, in place of {"pull_request": pr}."""
    import sys

    payload = tmp_path / "event.json"
    if raw is not None:
        payload.write_text(json.dumps(raw), encoding="utf-8")
    elif pr is not None:
        payload.write_text(json.dumps({"pull_request": pr}), encoding="utf-8")
    ctx = {"github.event_name": event, "github.head_ref": (pr or {}).get("head", {}).get("ref", ""),
           "github.event.pull_request.user.login": (pr or {}).get("user", {}).get("login", ""),
           "inputs.bot-login": bot, "inputs.release-pr-head-ref": glob}  # fmt: skip
    out = tmp_path / "rel-out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_EVENT_NAME": event,
           "GITHUB_EVENT_PATH": str(payload), "CIWF_LIB": str(REPO_ROOT / "scripts"), "CIWF_PYTHON": sys.executable,
           **{k: str(render(v, ctx)) for k, v in STEPS["release-pr"]["env"].items()}}  # fmt: skip
    proc = subprocess.run(["bash", "-c", STEPS["release-pr"]["run"]], env=env, capture_output=True, text=True, check=False)
    return proc.returncode, out.read_text(encoding="utf-8") if out.exists() else ""


RELEASE_PR = {"head": {"ref": "release-please--branches--main"}, "user": {"login": "app[bot]"}}


@pytest.mark.parametrize(
    ("glob", "bot"),
    [("", "app[bot]"), ("  release-please--*  ", " app[bot] ")],
    ids=["empty-glob-takes-the-default", "padded-inputs-are-trimmed"],
)
def test_release_pr_detection_normalizes_its_inputs_as_plan_does(tmp_path, glob, bot):
    from ciwf.plan import Event, release_pr

    assert release_pr(Event("pull_request", {"pull_request": RELEASE_PR}), bot, glob)
    assert release_step(tmp_path, RELEASE_PR, glob, bot) == (0, "release-pr=true\n")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"pull_request": {}},
        {"pull_request": {"user": {"login": "app[bot]"}}},
        {"pull_request": {"head": {"ref": ""}, "user": {"login": "app[bot]"}}},
        {"pull_request": {"head": {"ref": "release-please--branches--main"}}},
        {"pull_request": {"head": {"ref": "release-please--branches--main"}, "user": {"login": ""}}},
        {"pull_request": "release-please--branches--main"},
    ],
    ids=["no-pull-request", "empty-pull-request", "no-head", "empty-head-ref", "no-user", "empty-login", "not-an-object"],
)
def test_release_pr_detection_fails_on_a_pull_request_payload_missing_what_it_judges(tmp_path, raw):
    # A readable payload without the head ref or the author must not read as "no release PR".
    code, out = release_step(tmp_path, None, "", "app[bot]", raw=raw)
    assert code != 0
    assert "release-pr=" not in out


@pytest.mark.parametrize("event", ["pull_request_review", "pull_request_target", "merge_group", "push"])
def test_release_pr_detection_counts_only_a_pull_request_event(tmp_path, event):
    # A review payload carries the same pull_request object, but the rule is pull_request only.
    assert release_step(tmp_path, RELEASE_PR, "", "app[bot]", event=event) == (0, "release-pr=false\n")


def test_release_pr_detection_fails_the_step_when_it_cannot_judge(tmp_path):
    code, out = release_step(tmp_path, None, "", "app[bot]")
    assert code != 0
    assert "release-pr=" not in out


ACTION = yaml.safe_load((REPO_ROOT / "actions" / "ci-gate" / "action.yml").read_text(encoding="utf-8"))


def test_the_composite_action_turns_the_folds_off_whatever_the_caller_sets(tmp_path):
    step = ACTION["runs"]["steps"][0]
    out = tmp_path / "out"
    ctx = {"inputs.draft": "false", "inputs.needs": json.dumps({"build": {"result": "success"}}),
           "inputs.plan-adapter": "none", "inputs.planner": "plan", "inputs.dry-run": "false",
           "inputs.draft-verdict": ACTION["inputs"]["draft-verdict"]["default"],
           "github.action_path": str(REPO_ROOT / "actions" / "ci-gate")}  # fmt: skip
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "s"),
           "PR_TITLE": "true", "HEAVY_GATE": "true"}  # fmt: skip
    env.update({k: "" if render(v, ctx) is None else str(render(v, ctx)) for k, v in step["env"].items()})
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "verdict=pass" in out.read_text(encoding="utf-8")


# --- the folded title check judges the same events as pr-title.yml (#214) -------------------------


def folded_title(tmp_path: Path, event: str, pr: dict | None) -> tuple[str, list[str]]:
    """ci-gate's verdict with pr-title true: the title step's `if`, the step itself when it runs, and the gate."""
    import sys

    on = yaml.safe_load(GATE.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]
    defaults = {f"inputs.{k}": v.get("default") for k, v in on.items()}
    ctx = {**defaults, **_ctx(event, pr_title=True), "github.event.pull_request.number": (pr or {}).get("number"),
           "github.event.pull_request.title": (pr or {}).get("title")}  # fmt: skip
    title_verdict = ""
    if condition(STEPS["title"]["if"], ctx):
        out = tmp_path / "title-out"
        env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "CIWF_LIB": str(REPO_ROOT / "scripts"),
               "CIWF_PYTHON": sys.executable,
               **{k: "" if render(v, ctx) is None else str(render(v, ctx)).lower() if isinstance(render(v, ctx), bool)
                  else str(render(v, ctx)) for k, v in STEPS["title"]["env"].items()}}  # fmt: skip
        subprocess.run(["bash", "-c", STEPS["title"]["run"]], env=env, capture_output=True, text=True, check=False)
        title_verdict = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())["verdict"]
    pr_title = str(render(STEPS["gate"]["env"]["PR_TITLE"], ctx)).lower()
    return gate(tmp_path, NONE_OK, adapter="none", pr_title=pr_title, title_verdict=title_verdict)


BAD_PR = {"number": 7, "title": "Fold the title check"}
GOOD_PR = {"number": 7, "title": "feat(ci-gate): fold the title check"}


@pytest.mark.parametrize(
    ("event", "pr", "verdict"),
    [
        ("push", None, "pass"),
        ("schedule", None, "pass"),
        ("merge_group", None, "pass"),
        ("workflow_dispatch", None, "pass"),
        ("pull_request", BAD_PR, "fail"),
        ("pull_request_review", BAD_PR, "fail"),
        ("pull_request_review_comment", BAD_PR, "fail"),
        ("pull_request_target", BAD_PR, "fail"),
        ("pull_request", GOOD_PR, "pass"),
        ("pull_request_review", GOOD_PR, "pass"),
    ],
    ids=["push", "schedule", "queue", "dispatch", "pr-bad", "review-bad", "review-comment-bad", "target-bad",
         "pr-good", "review-good"],
)  # fmt: skip
def test_the_folded_title_check_judges_the_events_pr_title_yml_judges(tmp_path, event, pr, verdict):
    assert folded_title(tmp_path, event, pr)[0] == verdict


# --- merged pull requests and the draft verdict ----------------------------------------------------

ALL_SKIPPED = {"plan": "success", "lint": "skipped", "unit": "skipped", "integration": "skipped", "e2e": "skipped"}
NOTHING = json.dumps({"lint": False, "unit": False, "integration": False, "e2e": False})
DRAFT_ERROR = "draft PR: CI did not run. Mark the PR ready for review."


@pytest.mark.parametrize(("merged", "verdict", "errors"), [("true", "pass", []), ("false", "fail", [DRAFT_ERROR])])
def test_only_a_merged_draft_pr_does_not_fail_as_a_draft(tmp_path, merged, verdict, errors):
    assert gate(tmp_path, ALL_SKIPPED, plan=NOTHING, draft="true", pr_merged=merged) == (verdict, errors)


def test_a_merged_pr_still_fails_on_a_failed_job(tmp_path):
    needs = {**ALL_SKIPPED, "unit": "failure"}
    assert gate(tmp_path, needs, plan=NOTHING, pr_merged="true") == ("fail", ["unit: not selected, result failure"])


@pytest.mark.parametrize(("merged", "verdict"), [("true", "pass"), ("false", "fail")])
def test_only_a_merged_release_pr_may_skip_the_heavy_tier(tmp_path, merged, verdict):
    needs = {**ALL_SKIPPED, "heavy": "skipped"}
    plan = json.dumps({**json.loads(NOTHING), "heavy": False})
    errors = [] if verdict == "pass" else ["heavy-gate: heavy was skipped; a release PR must run the heavy tier"]
    got = gate(tmp_path, needs, plan=plan, heavy_gate="true", heavy_outcome="skipped",
               release_pr="true", pr_merged=merged)  # fmt: skip
    assert got == (verdict, errors)


ACTION_ENV = ACTION["runs"]["steps"][0]["env"]


@pytest.mark.parametrize("env", [STEPS["gate"]["env"], ACTION_ENV], ids=["workflow", "action"])
def test_the_gate_step_reads_the_merged_state_of_a_pull_request_event(env):
    for event, state, merged, want in [
        ("pull_request", "closed", True, True),
        ("pull_request", "closed", False, False),
        ("pull_request", "open", False, False),
        ("merge_group", None, None, False),
    ]:
        ctx = {"github.event_name": event, "github.event.pull_request.state": state,
               "github.event.pull_request.merged": merged}  # fmt: skip
        assert render(env["PR_MERGED"], ctx) == want, (event, state, merged)


def test_draft_verdict_skip_passes_a_draft_without_judging_needs(tmp_path):
    # A caller that guards its planner on draft leaves every job skipped, the planner too.
    needs = {"plan": "skipped", "lint": "skipped"}
    assert gate(tmp_path, needs, draft="true", pr_open="true", draft_verdict="skip") == ("pass", [])
    [notice] = [x for x in (tmp_path / "stdout").read_text(encoding="utf-8").splitlines() if x.startswith("::notice::")]
    assert "CI did not run" in notice


@pytest.mark.parametrize("inputs", [{}, {"draft_verdict": "fail"}], ids=["unset", "fail"])
def test_draft_verdict_fails_a_draft_by_default(tmp_path, inputs):
    got = gate(tmp_path, ALL_SKIPPED, plan=NOTHING, draft="true", **inputs)
    assert got == ("fail", [DRAFT_ERROR])


def test_draft_verdict_skip_still_judges_a_ready_pr(tmp_path):
    needs = {**ALL_SKIPPED, "unit": "failure"}
    got = gate(tmp_path, needs, plan=NOTHING, draft_verdict="skip")
    assert got == ("fail", ["unit: not selected, result failure"])


@pytest.mark.parametrize("draft", ["true", "false"])
@pytest.mark.parametrize("value", ["", "pass", "SKIP"], ids=["empty", "pass", "uppercase"])
def test_an_invalid_draft_verdict_fails(tmp_path, draft, value):
    got = gate(tmp_path, ALL_SKIPPED, plan=NOTHING, draft=draft, draft_verdict=value)
    assert got == ("fail", [f"draft-verdict must be fail or skip, not '{value}'"])


def gate_inputs() -> dict:
    return yaml.safe_load(GATE.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]


@pytest.mark.parametrize(
    ("inputs", "env"),
    [(gate_inputs(), STEPS["gate"]["env"]), (ACTION["inputs"], ACTION_ENV)],
    ids=["workflow", "action"],
)
def test_the_gate_step_gets_the_draft_verdict_input(inputs, env):
    assert inputs["draft-verdict"]["default"] == "fail"
    assert render(env["DRAFT_VERDICT"], {"inputs.draft-verdict": "skip"}) == "skip"


# --- the whole verdict job ------------------------------------------------------------------------


def env_text(value: object) -> str:
    """A rendered expression as the runner puts it in the environment."""
    return "" if value is None else str(value).lower() if isinstance(value, bool) else str(value)


def verdict_job(
    tmp_path: Path, needs: dict[str, str], *, draft: bool, draft_verdict: str, state: str
) -> tuple[bool, list[str], str]:
    """ci-gate.yml's verdict job, step by step as the runner runs it, with heavy-gate and pr-title on:
    whether the job passes, the ids of the steps that ran and the verdict output."""
    import sys

    workflow = yaml.safe_load(GATE.read_text(encoding="utf-8"))
    job = workflow["jobs"]["verdict"]
    title = "Fold the title check"  # no type, so a title check that runs reports it
    pr = {"number": 7, "title": title, "state": state, "draft": draft, "merged": False, "head": {"ref": "feature"},
          "user": {"login": "someone"}}  # fmt: skip
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pr}), encoding="utf-8")
    ctx = {f"inputs.{k}": v.get("default") for k, v in workflow[True]["workflow_call"]["inputs"].items()}
    ctx |= {"inputs.needs": json.dumps({k: {"result": v} for k, v in needs.items()}), "inputs.plan-adapter": "none",
            "inputs.heavy-gate": True, "inputs.pr-title": True, "inputs.draft-verdict": draft_verdict,
            "inputs.dry-run": False, "github.event_name": "pull_request", "github.head_ref": "feature",
            "github.event.pull_request.number": 7, "github.event.pull_request.title": title,
            "github.event.pull_request.draft": draft, "github.event.pull_request.merged": False,
            "github.event.pull_request.state": state,
            "github.event.pull_request.user.login": "someone"}  # fmt: skip

    github_env = tmp_path / "github-env"
    github_env.touch()
    runner = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
              "GITHUB_ENV": str(github_env), "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event),
              "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}  # fmt: skip
    for name, value in (job.get("env") or {}).items():
        ctx[f"env.{name}"] = runner[name] = env_text(render(value, ctx))
    failed, ran, verdict = False, [], ""
    for number, step in enumerate(job["steps"]):
        name = step.get("id") or step["name"]
        expression = str(step.get("if", "true"))
        if (failed and "cancelled()" not in expression) or not condition(expression, ctx):
            ctx[f"steps.{name}.outcome"] = "skipped"
            continue
        out = tmp_path / f"out-{number}"
        out.touch()
        exported = dict(line.split("=", 1) for line in github_env.read_text(encoding="utf-8").splitlines())
        env = {**runner, **exported, "GITHUB_OUTPUT": str(out),
               **{k: env_text(render(v, ctx)) for k, v in step.get("env", {}).items()}}  # fmt: skip
        proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
        ran.append(name)
        ctx[f"steps.{name}.outcome"] = "failure" if proc.returncode else "success"
        failed = failed or proc.returncode != 0
        for line in out.read_text(encoding="utf-8").splitlines():
            key, value = line.split("=", 1)
            ctx[f"steps.{name}.outputs.{key}"] = value
        verdict = ctx.get("steps.gate.outputs.verdict", "")
    return not failed, ran, verdict


FOLDED = ["Unpack ciwf scripts", "title", "release-pr", "heavy"]


@pytest.mark.parametrize(
    ("draft", "state", "draft_verdict", "passes", "ran"),
    [
        (True, "open", "skip", True, ["gate"]),
        # Closed without a merge, it can reopen at the same head: it keeps the draft failure.
        (True, "closed", "skip", False, [*FOLDED, "gate"]),
        (False, "open", "skip", False, [*FOLDED, "gate"]),
        (True, "open", "fail", False, [*FOLDED, "gate"]),
    ],
    ids=["opted-in-draft", "the-same-draft-closed-unmerged", "the-same-pr-ready", "draft-by-default"],
)
def test_an_opted_in_draft_passes_the_whole_verdict_job(tmp_path, draft, state, draft_verdict, passes, ran):
    needs = {"build": "success", "heavy": "failure"}
    got = verdict_job(tmp_path, needs, draft=draft, state=state, draft_verdict=draft_verdict)
    assert got == (passes, ran, "pass" if passes else "fail")


@pytest.mark.parametrize(("state", "verdict"), [("open", "pass"), ("closed", "fail")])
def test_the_composite_action_passes_an_opted_in_draft_only_while_it_is_open(tmp_path, state, verdict):
    step = ACTION["runs"]["steps"][0]
    event = {"github.event_name": "pull_request", "github.event.pull_request.draft": True,
             "github.event.pull_request.merged": False, "github.event.pull_request.state": state,
             "github.action_path": str(REPO_ROOT / "actions" / "ci-gate")}  # fmt: skip
    ctx = {**event, **{f"inputs.{k}": render(v.get("default"), event) for k, v in ACTION["inputs"].items()}}
    ctx |= {"inputs.needs": json.dumps({"heavy": {"result": "failure"}}), "inputs.plan-adapter": "none",
            "inputs.draft-verdict": "skip"}  # fmt: skip
    out = tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "s"),
           **{k: env_text(render(v, ctx)) for k, v in step["env"].items()}}  # fmt: skip
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
    assert (proc.returncode == 0) == (verdict == "pass"), proc.stdout + proc.stderr
    assert out.read_text(encoding="utf-8") == f"verdict={verdict}\n"
