import pytest
from ciwf.codspeed import Trigger, macro_gens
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


@pytest.mark.parametrize(("macro", "want"), [("gen1", ["gen1"]), ("both", ["gen1"]), ("gen2", [])])
def test_the_label_runs_gen_1_without_a_cron(macro, want):
    kw = {"event": "pull_request", "labels": ("bench:macro", "x"), "action": "synchronize"}
    assert gens(macro=macro, **kw) == want


@pytest.mark.parametrize(
    ("macro", "want"),
    [("gen1", ["gen1"]), ("gen2", ["gen2"]), ("both", ["gen1", "gen2"]), ("none", [])],
)
def test_a_dispatch_with_macro_test_runs_what_macro_names(macro, want):
    assert gens(macro=macro, event="workflow_dispatch", macro_test=True) == want


def test_a_dispatch_without_macro_test_runs_nothing():
    assert gens(macro="both", event="workflow_dispatch") == []


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_a_plain_push_or_unlabeled_pull_request_runs_nothing(event):
    assert gens(macro="both", event=event, labels=("other",)) == []


def test_a_fork_pull_request_never_reaches_a_macro_runner():
    assert gens(macro="gen1", event="pull_request", labels=("bench:macro",), same_repo=False, release=True) == []


def test_another_label_does_not_requeue_the_paid_jobs():
    kw = {"event": "pull_request", "action": "labeled", "label": "docs", "labels": ("bench:macro", "docs")}
    assert gens(macro="gen1", **kw) == []


def test_the_bench_label_event_runs_gen_1():
    kw = {"event": "pull_request", "action": "labeled", "label": "bench:macro", "labels": ("bench:macro",)}
    assert gens(macro="gen1", **kw) == ["gen1"]


def test_the_merge_queue_runs_nothing():
    assert gens(macro="gen1", event="merge_group", release=True) == []


def test_a_bad_macro_value_is_refused():
    with pytest.raises(CiwfError, match="macro must be"):
        gens(macro="gen3", event="push")
