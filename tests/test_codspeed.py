import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import codspeed
from ciwf.codspeed import Trigger, macro_gens, pr_labels
from ciwf.gha import CiwfError
from gha_expr import condition

CRON = "17 3 * * *"


def gens(**kw):
    return macro_gens(Trigger(**kw))


@pytest.mark.parametrize("macro", ["gen1", "both"])
def test_the_matching_cron_runs_only_gen_1(macro):
    assert gens(macro=macro, event="schedule", macro_schedule=CRON, schedule=CRON) == ["gen1"]


def test_the_matching_cron_runs_nothing_for_gen_2_alone():
    assert gens(macro="gen2", event="schedule", macro_schedule=CRON, schedule=CRON) == []


@pytest.mark.parametrize(
    ("macro_schedule", "schedule"),
    [("", CRON), ("", ""), (CRON, "0 5 * * 1")],
)
def test_a_schedule_needs_a_non_empty_cron_that_matches(macro_schedule, schedule):
    assert gens(macro="gen1", event="schedule", macro_schedule=macro_schedule, schedule=schedule) == []


@pytest.mark.parametrize(("macro", "want"), [("gen1", ["gen1"]), ("both", ["gen1"]), ("gen2", [])])
def test_a_release_candidate_runs_gen_1_without_a_cron(macro, want):
    assert gens(macro=macro, event="push", release=True) == want


@pytest.mark.parametrize(
    ("macro", "want"),
    [("gen1", ["gen1"]), ("gen2", ["gen2"]), ("both", ["gen1", "gen2"]), ("none", [])],
)
def test_a_dispatch_with_macro_test_runs_what_macro_names(macro, want):
    assert gens(macro=macro, event="workflow_dispatch", macro_test=True) == want


def test_a_dispatch_without_macro_test_runs_nothing():
    assert gens(macro="both", event="workflow_dispatch") == []


def test_a_plain_push_runs_nothing():
    assert gens(macro="both", event="push") == []


LABEL = "bench:macro"


def pr_gens(**kw):
    kw = {"macro": "both", "event": "pull_request", "macro_label": LABEL, "pr_labels": (LABEL,), "same_repo": True} | kw
    return gens(**kw)


@pytest.mark.parametrize(("macro", "want"), [("gen1", ["gen1"]), ("gen2", ["gen2"]), ("both", ["gen1", "gen2"]), ("none", [])])
def test_a_same_repo_pull_request_with_the_label_runs_what_macro_names(macro, want):
    assert pr_gens(macro=macro) == want


def test_the_label_added_by_a_labeled_event_runs_walltime():
    assert pr_gens(action="labeled", label_name=LABEL) == ["gen1", "gen2"]


def test_a_pull_request_without_the_label_runs_nothing():
    assert pr_gens(pr_labels=("bug",), release=True, macro_test=True) == []


def test_a_fork_pull_request_with_the_label_runs_nothing():
    assert pr_gens(same_repo=False) == []


def test_an_empty_macro_label_turns_the_label_path_off():
    assert pr_gens(macro_label="", pr_labels=("",)) == []


def test_a_custom_macro_label_is_matched_exactly():
    assert pr_gens(macro_label="perf", pr_labels=(LABEL,)) == []
    assert pr_gens(macro_label="perf", pr_labels=(LABEL, "perf")) == ["gen1", "gen2"]


def test_a_labelled_pull_request_whose_files_miss_paths_runs_nothing():
    assert pr_gens(paths_match=False) == []
    assert pr_gens(paths_match=False, action="labeled", label_name=LABEL) == []


def test_another_label_added_to_a_labelled_pull_request_runs_nothing():
    assert pr_gens(pr_labels=(LABEL, "bug"), action="labeled", label_name="bug") == []


@pytest.mark.parametrize("event", ["pull_request_target", "merge_group"])
def test_the_queue_and_pull_request_target_never_run_walltime(event):
    assert pr_gens(event=event, release=True, macro_test=True) == []


@pytest.mark.parametrize(
    ("raw", "want"),
    [("", ()), ("null", ()), ("[]", ()), ('["a","bench:macro"]', ("a", LABEL))],
)
def test_pr_labels_reads_the_json_list(raw, want):
    assert pr_labels(raw) == want


@pytest.mark.parametrize("raw", ["not json", '{"a": 1}', "[1]"])
def test_pr_labels_refuses_anything_but_a_list_of_strings(raw):
    with pytest.raises(CiwfError, match="CIWF_PR_LABELS"):
        pr_labels(raw)


def test_a_bad_macro_value_is_refused():
    with pytest.raises(CiwfError, match="macro must be"):
        gens(macro="gen3", event="push")


def plan(monkeypatch, capsys, **env) -> str:
    """The `macro` output of `python -m ciwf.codspeed plan` for a pull request carrying the label, with env overrides."""
    base = {
        "CIWF_MACRO": "gen1",
        "CIWF_EVENT": "pull_request",
        "CIWF_MACRO_LABEL": LABEL,
        "CIWF_PR_LABELS": f'["{LABEL}"]',
        "CIWF_SAME_REPO": "true",
    }
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr("sys.argv", ["codspeed", "plan"])
    for name, value in (base | env).items():
        monkeypatch.setenv(name, value)
    assert codspeed.main() == 0
    return capsys.readouterr().out.splitlines()[0]


def test_the_entry_point_plans_a_labelled_pull_request(monkeypatch, capsys):
    assert plan(monkeypatch, capsys) == 'macro=["gen1"]'


def test_the_entry_point_plans_nothing_when_the_files_miss_paths(monkeypatch, capsys):
    assert plan(monkeypatch, capsys, CIWF_PATHS_MATCH="false") == "macro=[]"


def test_the_entry_point_matches_the_configured_label_without_trimming(monkeypatch, capsys):
    assert plan(monkeypatch, capsys, CIWF_MACRO_LABEL=" perf ", CIWF_PR_LABELS='["perf"]') == "macro=[]"
    assert plan(monkeypatch, capsys, CIWF_MACRO_LABEL=" perf ", CIWF_PR_LABELS='[" perf "]') == 'macro=["gen1"]'


def test_the_entry_point_compares_the_added_label_without_trimming(monkeypatch, capsys):
    env = {"CIWF_PR_LABELS": f'["{LABEL}"]', "CIWF_ACTION": "labeled"}
    assert plan(monkeypatch, capsys, **env, CIWF_LABEL_NAME=f" {LABEL} ") == "macro=[]"
    assert plan(monkeypatch, capsys, **env, CIWF_LABEL_NAME=LABEL) == 'macro=["gen1"]'


# --- static-matrix: the simulation job checks the inputs itself (docs/codspeed.md#static-matrix) ---

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "codspeed.yml"
STATIC_CHECK = next(
    s["run"]
    for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["simulation"]["steps"]
    if s.get("id") == "inputs"
)
STATIC_OK = {"MODE": "simulation", "ARCH": '["x64"]', "PR_MODE": "simulation", "PR_ARCH": '["x64"]', "PATHS": "", "MACRO": "none"}


def static_check(tmp_path: Path, is_pr: str = "true", **overrides: str) -> tuple[int, str]:
    """The static-matrix input check's exit code and its ::error:: or $GITHUB_OUTPUT text."""
    out = tmp_path / "out"
    # The step runs only with static-matrix true, so its STATIC_MATRIX is true.
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "IS_PR": is_pr,
        "STATIC_MATRIX": "true",
        **STATIC_OK,
        **overrides,
    }
    proc = subprocess.run(["bash", "-c", STATIC_CHECK], env=env, capture_output=True, text=True, check=False)
    errors = [line.removeprefix("::error::") for line in proc.stdout.splitlines() if line.startswith("::error::")]
    return proc.returncode, "\n".join(errors) if errors else out.read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("jq") is None, reason="the input check runs jq")
def test_static_matrix_takes_pr_mode_on_a_pull_request(tmp_path):
    code, out = static_check(tmp_path, PR_MODE="simulation,memory", MODE="memory")
    assert code == 0
    assert "mode=simulation,memory\n" in out


@pytest.mark.skipif(shutil.which("jq") is None, reason="the input check runs jq")
@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"PATHS": '["src/**"]'}, "static-matrix needs empty paths: the check job filters by paths"),
        ({"MACRO": "gen1"}, "static-matrix needs macro none, not 'gen1': the check job plans the macro jobs"),
        (
            {"MODE": "walltime"},
            "mode must be simulation, memory or simulation,memory, not 'walltime': walltime runs through macro",
        ),
        ({"PR_ARCH": '["riscv"]'}, """pr-arch must be a JSON list of x64 and arm64, not '["riscv"]'"""),
    ],
    ids=["paths", "macro", "walltime", "bad-arch"],
)
def test_static_matrix_refuses_what_needs_the_check_job(tmp_path, override, error):
    assert static_check(tmp_path, **override) == (1, error)


# --- review round 1 of #211 ------------------------------------------------------------------------

JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
CHECK_INPUTS = next(s for s in JOBS["check"]["steps"] if s.get("id") == "inputs")


def _event(event: str, action: str = "", **ctx: object) -> dict[str, object]:
    return {"github.event_name": event, "github.event.action": action, **ctx}


@pytest.mark.parametrize(
    ("static", "event", "action", "runs"),
    [
        (False, "pull_request", "synchronize", True),
        (True, "pull_request", "synchronize", False),
        (True, "pull_request", "labeled", True),
        (True, "merge_group", "", False),
    ],
    ids=["default", "static", "static-labeled", "queue"],
)
def test_the_check_job_checks_a_static_matrix_on_a_labeled_pull_request(static, event, action, runs):
    # A labeled PR starts no simulation, so with static-matrix only the check job can refuse paths or macro.
    assert condition(JOBS["check"]["if"], _event(event, action, **{"inputs.static-matrix": static})) == runs


@pytest.mark.skipif(shutil.which("jq") is None, reason="the input check runs jq")
@pytest.mark.parametrize(("override", "word"), [({"PATHS": '["src/**"]'}, "paths"), ({"MACRO": "gen1"}, "macro")])
def test_the_check_jobs_input_check_refuses_a_static_matrix_with_paths_or_macro(tmp_path, override, word):
    out = tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "IS_PR": "true", **STATIC_OK, **override,
           "STATIC_MATRIX": "true"}  # fmt: skip
    proc = subprocess.run(["bash", "-c", CHECK_INPUTS["run"]], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert f"static-matrix needs {'empty paths' if word == 'paths' else 'macro none'}" in proc.stdout


@pytest.mark.parametrize(
    ("check", "run", "starts"),
    [("success", "true", True), ("failure", "true", False), ("success", "false", False)],
    ids=["check-passed", "check-failed-after-its-outputs", "nothing-to-run"],
)
def test_the_default_simulation_starts_only_after_a_successful_check(check, run, starts):
    ctx = _event("pull_request", "synchronize", **{"inputs.static-matrix": False, "needs.check.result": check,
                                                  "needs.check.outputs.run": run})  # fmt: skip
    assert condition(JOBS["simulation"]["if"], ctx) == starts
