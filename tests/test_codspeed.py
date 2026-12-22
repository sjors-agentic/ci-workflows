import pytest
from ciwf import codspeed
from ciwf.codspeed import Trigger, macro_gens, pr_labels
from ciwf.gha import CiwfError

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
