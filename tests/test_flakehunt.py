import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ciwf import flakehunt
from ciwf.gha import CiwfError


def inputs(**kw) -> flakehunt.Inputs:
    return flakehunt.Inputs(**{"mode": "nightly", "runner": "nextest", "count": 4, **kw})


# --- inputs and refusal ---------------------------------------------------------------------------


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
def test_events_that_gate_a_change_are_refused(event):
    with pytest.raises(CiwfError, match="never gates a change"):
        flakehunt.refuse_event(event)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "push", ""])
def test_other_events_run(event):
    flakehunt.refuse_event(event)


@pytest.mark.parametrize(
    ("raw", "mode", "want"),
    [("", "nightly", 20), ("0", "weekly", 5), ("7", "weekly", 7)],
)
def test_count_defaults_by_mode(raw, mode, want):
    assert flakehunt.parse_count(raw, mode) == want


@pytest.mark.parametrize("raw", ["-1", "2.5", "x", "1001"])
def test_bad_count(raw):
    with pytest.raises(CiwfError, match="count must be"):
        flakehunt.parse_count(raw, "nightly")


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"CIWF_RUNNER": "nextest", "CIWF_MODE": "hourly"}, "mode must be"),
        ({"CIWF_RUNNER": "jest", "CIWF_MODE": "nightly"}, "runner must be"),
        ({"CIWF_RUNNER": "pytest", "CIWF_MODE": "nightly", "CIWF_DURATION": "1h"}, "duration is for runner nextest"),
        ({"CIWF_RUNNER": "nextest", "CIWF_MODE": "nightly", "CIWF_DURATION": "1h", "CIWF_COUNT": "5"}, "not both"),
        ({"CIWF_RUNNER": "nextest", "CIWF_MODE": "nightly", "CIWF_DURATION": "soon"}, "duration must be"),
    ],
)
def test_input_errors(monkeypatch, env, message):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match=message):
        flakehunt.read_inputs()


def test_duration_replaces_the_default_count(monkeypatch):
    for k, v in {"CIWF_RUNNER": "nextest", "CIWF_MODE": "weekly", "CIWF_DURATION": "90m", "CIWF_COUNT": "0"}.items():
        monkeypatch.setenv(k, v)
    assert flakehunt.read_inputs().duration == "90m"


# --- changed files --------------------------------------------------------------------------------


def commit_at(repo, when: datetime, msg: str) -> None:
    stamp = when.isoformat(timespec="seconds")
    repo.git("add", "-A")
    env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", msg], cwd=repo.path, env=env, check=True)


def test_changed_files_are_those_since_the_last_commit_before_the_window(git_repo):
    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    git_repo.write("old_test.py")
    git_repo.write("gone_test.py")
    commit_at(git_repo, now - timedelta(days=3), "old")
    git_repo.write("a/new_test.py")
    git_repo.write("old_test.py", "edited")
    git_repo.git("rm", "-q", "gone_test.py")
    commit_at(git_repo, now - timedelta(hours=5), "recent")
    base, files = flakehunt.changed_files(str(git_repo.path), now=now)
    assert base == git_repo.git("rev-parse", "HEAD~1").strip()
    assert sorted(files) == ["a/new_test.py", "old_test.py"]


def test_a_repository_younger_than_the_window_counts_every_file(git_repo):
    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    git_repo.write("a_test.py")
    commit_at(git_repo, now - timedelta(hours=2), "first")
    base, files = flakehunt.changed_files(str(git_repo.path), now=now)
    assert base == flakehunt.EMPTY_TREE
    assert files == ["a_test.py"]


# --- scope ----------------------------------------------------------------------------------------


def test_cargo_packages_map_directories_to_package_names(git_repo):
    git_repo.write("Cargo.toml", '[workspace]\nmembers = ["crates/a", "crates/a/inner"]\n')
    git_repo.write("crates/a/Cargo.toml", '[package]\nname = "a"\n')
    git_repo.write("crates/a/inner/Cargo.toml", '[package]\nname = "a-inner"\n')
    git_repo.commit()
    assert flakehunt.cargo_packages(str(git_repo.path)) == {"crates/a": "a", "crates/a/inner": "a-inner"}


def test_a_cargo_manifest_whose_package_is_not_a_table_is_skipped(git_repo):
    git_repo.write("a/Cargo.toml", "package = 1\n")
    git_repo.write("b/Cargo.toml", '[package]\nname = "b"\n')
    git_repo.commit()
    assert flakehunt.cargo_packages(str(git_repo.path)) == {"b": "b"}


def test_nextest_scope_is_the_package_owning_each_changed_rust_file():
    packages = {"crates/a": "a", "crates/a/inner": "a-inner", "b": "b"}
    files = ["crates/a/src/lib.rs", "crates/a/inner/src/x.rs", "b/Cargo.toml", "b/README.md", "docs/x.rs", "Cargo.lock"]
    assert flakehunt.scope("nextest", files, packages) == ["a", "a-inner", "b"]


def test_the_deepest_package_owns_a_file_even_when_the_root_name_is_not_shorter():
    packages = {".": "app", "a": "a"}
    assert flakehunt.scope("nextest", ["a/src/lib.rs"], packages) == ["a"]
    assert flakehunt.scope("nextest", ["src/lib.rs"], packages) == ["app"]


def test_a_root_package_owns_every_file_under_it():
    assert flakehunt.scope("nextest", ["src/main.rs"], {".": "app"}) == ["app"]


def test_test_file_scope_per_runner():
    files = [
        "tests/test_a.py",
        "src/b_test.py",
        "src/app.py",
        "web/c.ts",
        "pkg/x_test.go",
        "top_test.go",
        "pkg/x.go",
    ]
    assert flakehunt.scope("pytest", files, {}) == ["src/b_test.py", "tests/test_a.py"]
    assert flakehunt.scope("go", files, {}) == [".", "./pkg"]


def test_files_outside_root_are_dropped_and_the_rest_made_root_relative():
    assert flakehunt.to_root_files(["ui/a_test.py", "api/b.py"], "ui") == ["a_test.py"]


# --- quarantine -----------------------------------------------------------------------------------


def test_nextest_quarantine_is_the_file_filterset_or_the_default(tmp_path):
    (tmp_path / "q.txt").write_text("# kept until nb-12\ntest(slow_one)\n | test(slow_two)\n")
    q, _ = flakehunt.load_quarantine(inputs(quarantine_file="q.txt"), str(tmp_path))
    assert q.nextest_filter == "test(slow_one) | test(slow_two)"
    q, _ = flakehunt.load_quarantine(inputs(), str(tmp_path))
    assert q.nextest_filter == flakehunt.NEXTEST_QUARANTINE


def test_go_quarantine_lists_test_names(tmp_path):
    (tmp_path / "q.txt").write_text("TestA\nTestB  # nb-7\n")
    q, _ = flakehunt.load_quarantine(inputs(runner="go", quarantine_file="q.txt"), str(tmp_path))
    assert q.go_names == ["TestA", "TestB"]
    (tmp_path / "q.txt").write_text("TestA/sub\n")
    with pytest.raises(CiwfError, match="not a test name"):
        flakehunt.load_quarantine(inputs(runner="go", quarantine_file="q.txt"), str(tmp_path))


def test_pytest_ignores_the_quarantine_file_with_a_notice(tmp_path):
    (tmp_path / "q.txt").write_text("anything\n")
    q, notes = flakehunt.load_quarantine(inputs(runner="pytest", quarantine_file="q.txt"), str(tmp_path))
    assert q.marker
    assert "ignored for pytest" in notes[0]


def test_pytest_does_not_read_the_quarantine_file(tmp_path):
    q, notes = flakehunt.load_quarantine(inputs(runner="pytest", quarantine_file="missing.txt"), str(tmp_path))
    assert q.marker
    assert "ignored for" in notes[0]


def test_an_empty_quarantine_file_is_an_error(tmp_path):
    (tmp_path / "q.txt").write_text("# nothing yet\n")
    with pytest.raises(CiwfError, match="lists nothing"):
        flakehunt.load_quarantine(inputs(quarantine_file="q.txt"), str(tmp_path))


# --- commands -------------------------------------------------------------------------------------


def flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def test_nextest_nightly_stresses_the_changed_packages_apart_from_the_quarantine(tmp_path):
    q = flakehunt.Quarantine(nextest_filter="test(/q/)")
    steps = flakehunt.plan(inputs(), str(tmp_path), ["a", "b"], q, str(tmp_path))
    changed, quarantined = steps
    assert flag(changed.argv, "-E") == "(package(=a) | package(=b)) & not (test(/q/))"
    assert flag(quarantined.argv, "-E") == "(test(/q/))"
    assert quarantined.quarantine and not changed.quarantine
    for step in steps:
        assert flag(step.argv, "--stress-count") == "4"
        assert flag(step.argv, "--retries") == "0"
        assert "--no-fail-fast" in step.argv
    assert "--ignore-default-filter" in quarantined.argv
    assert "--ignore-default-filter" in changed.argv
    assert f'path = "{changed.junit}"' in (tmp_path / "nextest-changed.toml").read_text()


def test_nextest_duration_and_weekly_scope(tmp_path):
    q = flakehunt.Quarantine(nextest_filter="test(/q/)")
    steps = flakehunt.plan(inputs(mode="weekly", duration="2h"), str(tmp_path), [], q, str(tmp_path))
    assert flag(steps[0].argv, "-E") == "not (test(/q/))"
    assert "--stress-count" not in steps[0].argv
    assert [flag(s.argv, "--stress-duration") for s in steps] == ["3600s", "3600s"]


@pytest.mark.parametrize(
    ("duration", "parts", "want"), [("3h", 2, "5400s"), ("90m", 1, "5400s"), ("45s", 2, "22500ms"), ("1s", 2, "500ms")]
)
def test_a_duration_is_shared_between_the_runs(duration, parts, want):
    assert flakehunt.split_duration(duration, parts) == want


def test_nextest_duration_is_one_budget_for_changed_and_quarantine(tmp_path):
    q = flakehunt.Quarantine(nextest_filter="test(/q/)")
    steps = flakehunt.plan(inputs(duration="3h"), str(tmp_path), ["a"], q, str(tmp_path))
    assert [flag(s.argv, "--stress-duration") for s in steps] == ["5400s", "5400s"]
    steps = flakehunt.plan(inputs(duration="3h"), str(tmp_path), [], q, str(tmp_path))
    assert [flag(s.argv, "--stress-duration") for s in steps] == ["10800s"]


def test_nightly_without_changed_tests_runs_only_the_quarantine(tmp_path):
    steps = flakehunt.plan(inputs(runner="pytest"), str(tmp_path), [], flakehunt.Quarantine(marker=True), str(tmp_path))
    assert [s.label for s in steps] == ["quarantine"]
    assert flag(steps[0].argv, "--ciwf-quarantine") == "only"
    assert "-m" not in steps[0].argv


def test_pytest_repeats_with_pytest_repeat(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="pytest"), str(tmp_path), ["tests/test_a.py"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    changed = steps[0]
    assert f"pytest-repeat=={flakehunt.PYTEST_REPEAT_VERSION}" in changed.argv
    assert flag(changed.argv, "--count") == "4"
    assert flag(changed.argv, "--ciwf-quarantine") == "skip"
    assert "-m" not in changed.argv
    assert changed.argv[-1] == "./tests/test_a.py"


def test_pytest_disables_the_rerun_plugin_and_reads_a_dash_path_as_a_path(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="pytest"), str(tmp_path), ["-x/test_a.py"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    assert flag(steps[0].argv, "-p") == "no:rerunfailures"
    assert steps[0].argv[-1] == "./-x/test_a.py"


def run_pytest_step(step: flakehunt.Step, project: Path) -> set[str]:
    """Run a planned pytest step with this interpreter's pytest (no uv, no pytest-repeat); -> the ids that ran."""
    argv = step.argv[step.argv.index("pytest") + 1 :]
    at = argv.index("--count")
    del argv[at : at + 2]
    env = {**os.environ, **step.env}
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", *argv, "-rA", "--no-header", "-p", "no:cacheprovider"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode in (0, flakehunt.PYTEST_NO_TESTS_RC), run.stdout + run.stderr
    return {line.split()[1] for line in run.stdout.splitlines() if line.startswith("PASSED ")}


def test_pytest_quarantine_selection_keeps_the_repositorys_own_marker_expression(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text('[pytest]\naddopts = -m "not integration"\nmarkers =\n    integration\n    quarantine\n')
    (project / "test_a.py").write_text(
        "import pytest\n\n"
        "def test_plain(): pass\n\n"
        "@pytest.mark.integration\ndef test_integration(): pass\n\n"
        "@pytest.mark.quarantine\ndef test_quarantined(): pass\n\n"
        "@pytest.mark.quarantine\n@pytest.mark.integration\ndef test_quarantined_integration(): pass\n"
    )
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    steps = flakehunt.plan(inputs(runner="pytest"), str(project), ["test_a.py"], flakehunt.Quarantine(marker=True), str(plan_dir))
    ran = {s.label: run_pytest_step(s, project) for s in steps}
    assert ran == {
        "changed": {"test_a.py::test_plain"},
        "quarantine": {"test_a.py::test_quarantined"},
    }


def test_go_counts_and_splits_the_named_quarantine(tmp_path, monkeypatch):
    monkeypatch.setattr(flakehunt, "gotestsum", lambda: ["gotestsum"])
    q = flakehunt.Quarantine(go_names=["TestA", "TestB"])
    changed, quarantined = flakehunt.plan(inputs(runner="go"), str(tmp_path), ["./pkg"], q, str(tmp_path))
    assert "-count=4" in changed.argv
    assert flag(changed.argv, "-skip") == "^(TestA|TestB)$"
    assert changed.argv[-1] == "./pkg"
    assert flag(quarantined.argv, "-run") == "^(TestA|TestB)$"


def test_go_without_a_quarantine_has_no_quarantine_step(tmp_path, monkeypatch):
    monkeypatch.setattr(flakehunt, "gotestsum", lambda: ["gotestsum"])
    steps = flakehunt.plan(inputs(runner="go"), str(tmp_path), ["./pkg"], flakehunt.Quarantine(), str(tmp_path))
    assert [s.label for s in steps] == ["changed"]
    assert "-skip" not in steps[0].argv


# --- JUnit and counts -----------------------------------------------------------------------------


def report(body: str = "", errors: int = 0) -> str:
    """A JUnit report in the shape nextest, pytest and gotestsum write: counts on <testsuites> and on <testsuite>."""
    counts = f'tests="{body.count("<testcase")}" failures="{body.count("<failure")}" errors="{errors}"'
    return f"<testsuites {counts}><testsuite {counts}>{body}</testsuite></testsuites>"


JUNIT = """<testsuites tests="6" failures="1" errors="1">
<testsuite name="fx@stress-0">
  <testcase classname="fx" name="solid"/>
  <testcase classname="fx" name="flaky"><failure message="x"/></testcase>
  <testcase classname="fx" name="parked"><skipped/></testcase>
</testsuite>
<testsuite name="fx@stress-1">
  <testcase classname="fx" name="solid"/>
  <testcase classname="fx" name="flaky"/>
  <testcase classname="fx" name="broken"><error message="x"/></testcase>
</testsuite>
</testsuites>"""


def test_outcomes_skip_skipped_cases_and_read_failures_and_errors(tmp_path):
    path = tmp_path / "j.xml"
    path.write_text(JUNIT)
    assert flakehunt.read_junit(str(path), "nextest", 2)[0] == [
        ("fx.solid", True),
        ("fx.flaky", False),
        ("fx.solid", True),
        ("fx.flaky", True),
        ("fx.broken", False),
    ]


@pytest.mark.parametrize(
    ("name", "want"),
    [("test_x[1-4]", "test_x"), ("test_x[a-b-3-4]", "test_x[a-b]"), ("test_x[a]", "test_x[a]"), ("test_x[1-5]", "test_x[1-5]")],
)
def test_pytest_repeat_suffix_is_removed(name, want):
    assert flakehunt.strip_repeat(name, 4) == want


def test_repeated_pytest_cases_aggregate_to_one_test(tmp_path):
    path = tmp_path / "j.xml"
    path.write_text(
        report('<testcase classname="t" name="test_a[1-2]"/><testcase classname="t" name="test_a[2-2]"><failure/></testcase>')
    )
    outcomes, _ = flakehunt.read_junit(str(path), "pytest", 2)
    tallies = flakehunt.aggregate((i, ok, False) for i, ok in outcomes)
    assert tallies == {"t.test_a": flakehunt.Tally(passed=1, failed=1)}


def test_flaky_failing_and_quarantined_are_told_apart():
    tallies = flakehunt.aggregate(
        [
            ("a", True, False), ("a", False, False),  # flaky
            ("b", False, False), ("b", False, False),  # failing
            ("c", True, False), ("c", True, False),  # fine
            ("q", True, True), ("q", True, True),  # quarantined, stable
            ("r", True, True), ("r", False, True),  # quarantined and still flaky
        ]
    )  # fmt: skip
    classes = flakehunt.classify(tallies)
    assert [e["test"] for e in classes["flaky"]] == ["a", "r"]
    assert classes["flaky"][0] == {"test": "a", "passed": 1, "failed": 1, "quarantined": False}
    assert [e["test"] for e in classes["failing"]] == ["b"]
    assert [e["test"] for e in classes["quarantined"]] == ["r", "q"]


@pytest.mark.parametrize(
    ("flaky", "failing", "tests", "errors", "want"),
    [
        ([], [], 0, [], "empty"),
        ([], [], 5, [], "pass"),
        ([{}], [], 5, [], "fail"),
        ([], [{}], 5, [], "fail"),
        ([{}], [], 5, ["x"], "error"),
        ([], [], 0, ["x"], "error"),
    ],
)
def test_verdict(flaky, failing, tests, errors, want):
    assert flakehunt.verdict({"flaky": flaky, "failing": failing, "quarantined": []}, tests, errors) == want


def test_summary_lists_each_flaky_test_with_counts_and_a_bead_note():
    classes = flakehunt.classify(flakehunt.aggregate([("a", True, False), ("a", False, False), ("q", True, True)]))
    text = flakehunt.summary(inputs(), classes, 2, "abcdef0123456789", ["a"], [])
    assert "- `a`: 1 passed, 1 failed. Needs a bead." in text
    assert "`q`: 1 passed, 0 failed (quarantined). A candidate to leave quarantine." in text


def test_summary_lists_every_flaky_test_past_the_cap():
    count = flakehunt.MAX_LISTED + 1
    outcomes = [(f"t{i:03}", ok, False) for i in range(count) for ok in (True, False)]
    classes = flakehunt.classify(flakehunt.aggregate(outcomes))
    text = flakehunt.summary(inputs(), classes, count, "abcdef0123456789", [], [])
    assert f"- `t{count - 1:03}`: 1 passed, 1 failed. Needs a bead." in text
    assert "more, in the `results`" not in text


def test_summary_says_so_when_nothing_is_flaky():
    classes = flakehunt.classify(flakehunt.aggregate([("a", True, False)]))
    assert "No flaky tests." in flakehunt.summary(inputs(mode="weekly"), classes, 1, "", [], [])


# --- collecting results ---------------------------------------------------------------------------


def collect_exits(tmp_path, monkeypatch, runner, exits, *, xml=None, quarantine=False):
    """collect() over one step per label in exits; xml, when given, is written as every step's JUnit report."""
    monkeypatch.setattr(flakehunt, "run_step", lambda step, cwd: exits[step.label])
    steps = []
    for label in exits:
        path = tmp_path / f"{label}.xml"
        if xml:
            path.write_text(xml)
        steps.append(flakehunt.Step(label, [], str(path), quarantine=quarantine))
    return flakehunt.collect(inputs(runner=runner), steps, str(tmp_path))


@pytest.mark.parametrize(("runner", "rc"), [("go", 1), ("go", 0), ("nextest", 0), ("nextest", 100), ("pytest", 0), ("pytest", 1)])
def test_a_missing_report_is_an_error_even_after_exit_0(tmp_path, monkeypatch, runner, rc):
    outcomes, errors, notices = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc})
    assert outcomes == []
    assert errors == [f"changed: no JUnit report was written (exit {rc})"]
    assert notices == []


def test_a_report_left_by_an_earlier_run_is_not_evidence_for_this_one(tmp_path):
    stale = tmp_path / "go-changed.xml"
    stale.write_text(report('<testcase classname="t" name="a"/>'))
    step = flakehunt.Step("changed", [sys.executable, "-c", "pass"], str(stale))
    outcomes, errors, _ = flakehunt.collect(inputs(runner="go"), [step], str(tmp_path))
    assert outcomes == []
    assert errors == ["changed: no JUnit report was written (exit 0)"]


@pytest.mark.parametrize("runner", ["go", "nextest", "pytest"])
@pytest.mark.parametrize(
    "xml",
    [
        "<testsuites/>",
        "<testsuite/>",
        "<testsuites><testsuite/></testsuites>",
        "<testsuites tests='1' failures='0'><testsuite tests='1' failures='0'/></testsuites>",
        "<testsuites tests='x' failures='0' errors='0'><testsuite tests='x' failures='0' errors='0'/></testsuites>",
        "<html/>",
    ],
)
def test_a_report_without_its_counts_is_an_error_even_after_exit_0(tmp_path, monkeypatch, runner, xml):
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": 0}, xml=xml)
    assert outcomes == []
    assert len(errors) == 1
    assert errors[0].startswith("changed: the JUnit report is not valid (")


def test_a_go_build_error_beside_a_failed_test_is_an_error(tmp_path, monkeypatch):
    xml = report('<testcase classname="ok" name="TestA"><failure/></testcase>', errors=1)
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, "go", {"changed": 1}, xml=xml)
    assert outcomes == [("ok.TestA", False, False)]
    assert errors == ["changed: go counted 1 error(s) outside its tests; a package did not build or run"]


def test_a_go_build_error_with_no_failed_test_is_one_error(tmp_path, monkeypatch):
    _, errors, _ = collect_exits(tmp_path, monkeypatch, "go", {"changed": 1}, xml=report(errors=2))
    assert errors == ["changed: go counted 2 error(s) outside its tests; a package did not build or run"]


def test_a_go_build_error_is_an_error_after_exit_0(tmp_path, monkeypatch):
    _, errors, _ = collect_exits(
        tmp_path, monkeypatch, "go", {"changed": 0}, xml=report('<testcase classname="t" name="a"/>', errors=1)
    )
    assert len(errors) == 1


def test_an_error_test_case_is_not_a_go_build_error(tmp_path, monkeypatch):
    xml = report('<testcase classname="t" name="a"><error/></testcase>')
    _, errors, _ = collect_exits(tmp_path, monkeypatch, "pytest", {"changed": 1}, xml=xml)
    assert errors == []


def test_pytest_exit_5_is_no_tests_not_an_error(tmp_path, monkeypatch):
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, "pytest", {"changed": 5})
    assert (outcomes, errors) == ([], [])


def test_a_quarantine_step_whose_runner_is_missing_is_an_error(tmp_path, monkeypatch):
    _, errors, notices = collect_exits(tmp_path, monkeypatch, "nextest", {"quarantine": 127}, quarantine=True)
    assert errors == ["quarantine: nextest exited 127; it did not finish running the tests"]
    assert notices == []


@pytest.mark.parametrize(("runner", "rc"), [("pytest", 2), ("pytest", 4), ("nextest", 101), ("nextest", 96), ("go", 2)])
def test_an_execution_error_exit_is_an_error_even_with_a_report(tmp_path, monkeypatch, runner, rc):
    xml = report('<testcase classname="" name="test_c"><error message="collection"/></testcase>')
    _, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert errors == [f"changed: {runner} exited {rc}; it did not finish running the tests"]


@pytest.mark.parametrize(("runner", "rc"), [("pytest", 1), ("nextest", 100), ("go", 1)])
def test_the_runners_own_test_failure_exit_is_not_an_error(tmp_path, monkeypatch, runner, rc):
    xml = report('<testcase classname="t" name="a"><failure/></testcase>')
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert outcomes == [("t.a", False, False)]
    assert errors == []


@pytest.mark.parametrize("runner", ["go", "nextest", "pytest"])
@pytest.mark.parametrize("xml", [report('<testcase classname="t" name="a"/>'), report()])
def test_a_failure_exit_with_no_failed_test_in_the_report_is_an_error(tmp_path, monkeypatch, runner, xml):
    rc = 100 if runner == "nextest" else 1
    _, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert errors == [f"changed: {runner} exited {rc} but its report lists no failed test; the run itself failed"]


def test_pytest_exit_5_with_an_empty_report_is_not_an_error(tmp_path, monkeypatch):
    _, errors, _ = collect_exits(tmp_path, monkeypatch, "pytest", {"changed": 5}, xml=report())
    assert errors == []


def test_quarantined_outcomes_carry_the_step_flag(tmp_path, monkeypatch):
    path = Path(tmp_path / "q.xml")
    path.write_text(report('<testcase classname="t" name="a"/>'))
    monkeypatch.setattr(flakehunt, "run_step", lambda step, cwd: 0)
    outcomes, _, _ = flakehunt.collect(inputs(), [flakehunt.Step("quarantine", [], str(path), quarantine=True)], str(tmp_path))
    assert outcomes == [("t.a", True, True)]
