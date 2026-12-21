import json
import os
import subprocess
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
        "web/a.spec.ts",
        "web/b.test.tsx",
        "web/c.ts",
        "pkg/x_test.go",
        "top_test.go",
        "pkg/x.go",
    ]
    assert flakehunt.scope("pytest", files, {}) == ["src/b_test.py", "tests/test_a.py"]
    assert flakehunt.scope("playwright", files, {}) == ["web/a.spec.ts", "web/b.test.tsx"]
    assert flakehunt.scope("vitest", files, {}) == ["web/a.spec.ts", "web/b.test.tsx"]
    assert flakehunt.scope("go", files, {}) == [".", "./pkg"]


def test_files_outside_root_are_dropped_and_the_rest_made_root_relative():
    assert flakehunt.to_root_files(["ui/a.test.ts", "api/b.py"], "ui") == ["a.test.ts"]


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


def test_marker_runners_ignore_the_file_with_a_notice(tmp_path):
    (tmp_path / "q.txt").write_text("anything\n")
    q, notes = flakehunt.load_quarantine(inputs(runner="pytest", quarantine_file="q.txt"), str(tmp_path))
    assert q.marker
    assert "ignored for pytest" in notes[0]


@pytest.mark.parametrize("runner", ["pytest", "playwright", "vitest"])
def test_marker_runners_do_not_read_the_file(tmp_path, runner):
    q, notes = flakehunt.load_quarantine(inputs(runner=runner, quarantine_file="missing.txt"), str(tmp_path))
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
    assert flag(steps[0].argv, "-m") == "quarantine"


def test_pytest_repeats_with_pytest_repeat(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="pytest"), str(tmp_path), ["tests/test_a.py"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    changed = steps[0]
    assert f"pytest-repeat=={flakehunt.PYTEST_REPEAT_VERSION}" in changed.argv
    assert flag(changed.argv, "--count") == "4"
    assert flag(changed.argv, "-m") == "not quarantine"
    assert changed.argv[-1] == "./tests/test_a.py"


def test_pytest_disables_the_rerun_plugin_and_reads_a_dash_path_as_a_path(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="pytest"), str(tmp_path), ["-x/test_a.py"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    assert flag(steps[0].argv, "-p") == "no:rerunfailures"
    assert steps[0].argv[-1] == "./-x/test_a.py"


def test_playwright_repeats_each_test_and_escapes_the_paths(tmp_path):
    q = flakehunt.Quarantine(marker=True)
    steps = flakehunt.plan(inputs(runner="playwright"), str(tmp_path), ["web/a.spec.ts"], q, str(tmp_path))
    changed, quarantined = steps
    assert flag(changed.argv, "--repeat-each") == "4"
    assert flag(changed.argv, "--retries") == "0"
    assert flag(changed.argv, "--grep-invert") == "@quarantine"
    assert changed.argv[-1] == r"web/a\.spec\.ts"
    assert flag(quarantined.argv, "--grep") == "@quarantine"
    assert changed.env["PLAYWRIGHT_JUNIT_OUTPUT_FILE"] == changed.junit
    assert changed.env["PLAYWRIGHT_JUNIT_INCLUDE_PROJECT_IN_TEST_NAME"] == "1"
    assert "--reporter=line,junit,json" in changed.argv
    assert changed.env["PLAYWRIGHT_JSON_OUTPUT_FILE"] == changed.run_report != quarantined.run_report
    assert "--config" not in changed.argv and "--config" not in quarantined.argv


@pytest.mark.parametrize(
    ("name", "import_line"),
    [
        ("playwright.config.ts", 'import base from "./playwright.config.ts";'),
        ("playwright.config.mjs", 'import base from "./playwright.config.mjs";'),
        ("playwright.config.cjs", 'const loaded = require("./playwright.config.cjs");'),
    ],
)
def test_playwright_quarantine_runs_with_a_config_that_drops_the_grep_invert(tmp_path, name, import_line):
    (tmp_path / name).write_text("export default {};\n")
    q = flakehunt.Quarantine(marker=True)
    changed, quarantined = flakehunt.plan(inputs(runner="playwright"), str(tmp_path), ["a.spec.ts"], q, str(tmp_path))
    wrapper = flag(quarantined.argv, "--config")
    assert wrapper.startswith(flakehunt.PLAYWRIGHT_WRAPPER)
    assert "--config" not in changed.argv
    text = (tmp_path / wrapper).read_text()
    assert import_line in text
    assert "grepInvert: undefined" in text


def test_vitest_reports_the_project_name_through_a_reporter_written_next_to_the_config(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="vitest", count=1), str(tmp_path), ["a.test.ts"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    assert f"--reporter=./{flakehunt.VITEST_REPORTER}" in steps[0].argv
    text = (tmp_path / flakehunt.VITEST_REPORTER).read_text()
    assert 'classnameTemplate: "{displayName}:{filename}"' in text


def test_vitest_reads_a_dash_path_as_a_path(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="vitest", count=1), str(tmp_path), ["-a.test.ts"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    assert steps[0].argv[-1] == "./-a.test.ts"


def test_vitest_runs_once_per_iteration_with_its_own_report(tmp_path):
    steps = flakehunt.plan(
        inputs(runner="vitest", count=3), str(tmp_path), ["a.test.ts"], flakehunt.Quarantine(marker=True), str(tmp_path)
    )
    changed = [s for s in steps if not s.quarantine]
    assert len(changed) == 3
    assert len({s.junit for s in changed}) == 3
    assert "--retry=0" in changed[0].argv
    assert flag(changed[0].argv, "--testNamePattern") == "^(?!.*@quarantine)"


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

JUNIT = """<testsuites>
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
    assert flakehunt.read_outcomes(str(path), "nextest", 2) == [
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
        '<testsuite><testcase classname="t" name="test_a[1-2]"/>'
        '<testcase classname="t" name="test_a[2-2]"><failure/></testcase></testsuite>'
    )
    tallies = flakehunt.aggregate((i, ok, False) for i, ok in flakehunt.read_outcomes(str(path), "pytest", 2))
    assert tallies == {"t.test_a": flakehunt.Tally(passed=1, failed=1)}


def test_the_same_playwright_test_on_two_projects_is_two_tests(tmp_path):
    path = tmp_path / "j.xml"
    path.write_text(
        '<testsuite><testcase classname="a.spec.ts" name="[chromium] loads"/>'
        '<testcase classname="a.spec.ts" name="[firefox] loads"><failure/></testcase>'
        '<testcase classname="a.spec.ts" name="[chromium] loads"/>'
        '<testcase classname="a.spec.ts" name="[firefox] loads"><failure/></testcase></testsuite>'
    )
    classes = flakehunt.classify(
        flakehunt.aggregate((i, ok, False) for i, ok in flakehunt.read_outcomes(str(path), "playwright", 2))
    )
    assert classes["flaky"] == []
    assert [e["test"] for e in classes["failing"]] == ["a.spec.ts.[firefox] loads"]


def test_the_same_vitest_file_and_title_in_two_projects_are_two_tests(tmp_path):
    path = tmp_path / "j.xml"
    path.write_text(
        '<testsuite><testcase classname="one:a.test.ts" name="loads"/>'
        '<testcase classname="two:a.test.ts" name="loads"><failure/></testcase>'
        '<testcase classname=":b.test.ts" name="solo"/></testsuite>'
    )
    outcomes = flakehunt.read_outcomes(str(path), "vitest", 1)
    assert outcomes == [("one:a.test.ts.loads", True), ("two:a.test.ts.loads", False), ("b.test.ts.solo", True)]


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


def test_a_missing_report_is_an_error_unless_no_tests_ran(tmp_path, monkeypatch):
    outcomes, errors, notices = collect_exits(tmp_path, monkeypatch, "go", {"required": 1, "empty": 0})
    assert outcomes == []
    assert errors == ["required: no JUnit report was written (exit 1)"]
    assert notices == ["empty: no tests ran (exit 0)"]


def test_pytest_exit_5_is_no_tests_not_an_error(tmp_path, monkeypatch):
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, "pytest", {"changed": 5})
    assert (outcomes, errors) == ([], [])


def test_a_quarantine_step_whose_runner_is_missing_is_an_error(tmp_path, monkeypatch):
    _, errors, notices = collect_exits(tmp_path, monkeypatch, "nextest", {"quarantine": 127}, quarantine=True)
    assert errors == ["quarantine: nextest exited 127; it did not finish running the tests"]
    assert notices == []


@pytest.mark.parametrize(
    ("runner", "rc"), [("pytest", 2), ("pytest", 4), ("nextest", 101), ("nextest", 96), ("playwright", 127), ("go", 2)]
)
def test_an_execution_error_exit_is_an_error_even_with_a_report(tmp_path, monkeypatch, runner, rc):
    xml = '<testsuite><testcase classname="" name="test_c"><error message="collection"/></testcase></testsuite>'
    _, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert errors == [f"changed: {runner} exited {rc}; it did not finish running the tests"]


@pytest.mark.parametrize(("runner", "rc"), [("pytest", 1), ("nextest", 100), ("vitest", 1), ("playwright", 1), ("go", 1)])
def test_the_runners_own_test_failure_exit_is_not_an_error(tmp_path, monkeypatch, runner, rc):
    xml = '<testsuite><testcase classname="t" name="a"><failure/></testcase></testsuite>'
    outcomes, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert outcomes == [("t.a", False, False)]
    assert errors == []


@pytest.mark.parametrize("runner", ["playwright", "vitest", "go", "nextest", "pytest"])
@pytest.mark.parametrize("xml", ['<testsuite><testcase classname="t" name="a"/></testsuite>', "<testsuites/>"])
def test_a_failure_exit_with_no_failed_test_in_the_report_is_an_error(tmp_path, monkeypatch, runner, xml):
    rc = 100 if runner == "nextest" else 1
    _, errors, _ = collect_exits(tmp_path, monkeypatch, runner, {"changed": rc}, xml=xml)
    assert errors == [f"changed: {runner} exited {rc} but its report lists no failed test; the run itself failed"]


def test_pytest_exit_5_with_an_empty_report_is_not_an_error(tmp_path, monkeypatch):
    _, errors, _ = collect_exits(tmp_path, monkeypatch, "pytest", {"changed": 5}, xml="<testsuites/>")
    assert errors == []


PLAYWRIGHT_JSON = {
    "suites": [
        {
            "specs": [{"file": "a.spec.ts", "title": "steady", "tests": [{"results": [{"retry": 0}]}]}],
            "suites": [
                {"specs": [{"file": "b.spec.ts", "title": "retried", "tests": [{"results": [{"retry": 0}, {"retry": 1}]}]}]}
            ],
        }
    ]
}


def test_retried_playwright_tests_are_found_in_nested_suites(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(PLAYWRIGHT_JSON))
    assert flakehunt.read_run_report(str(path), "playwright") == (["b.spec.ts: retried"], [])


def test_playwright_runner_errors_are_read_from_the_top_level_errors(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"suites": [], "errors": [{"message": "Error: teardown boom\n    at td.js"}, {}]}))
    assert flakehunt.read_run_report(str(path), "playwright") == ([], ["Error: teardown boom", "unknown"])


def test_vitest_retried_tests_are_read_from_the_reporter_list(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"retried": ["a.test.ts: flaky", "a.test.ts: flaky"]}))
    assert flakehunt.read_run_report(str(path), "vitest") == (["a.test.ts: flaky"], [])


@pytest.mark.parametrize("content", [None, "", "{not json", "[]"])
@pytest.mark.parametrize("runner", ["playwright", "vitest"])
def test_a_missing_or_invalid_run_report_is_an_error_even_when_every_test_passed(tmp_path, monkeypatch, runner, content):
    monkeypatch.setattr(flakehunt, "run_step", lambda step, cwd: 0)
    xml = tmp_path / "changed.xml"
    xml.write_text('<testsuite><testcase classname="t" name="a"/></testsuite>')
    report = tmp_path / "changed.json"
    if content is not None:
        report.write_text(content)
    step = flakehunt.Step("changed", [], str(xml), run_report=str(report))
    outcomes, errors, _ = flakehunt.collect(inputs(runner=runner), [step], str(tmp_path))
    assert outcomes == [("t.a", True, False)]
    assert len(errors) == 1
    assert f"the {runner} report that lists retried tests is missing or invalid" in errors[0]


def collect_with_reports(tmp_path, monkeypatch, runner, rc, xml, report):
    monkeypatch.setattr(flakehunt, "run_step", lambda step, cwd: rc)
    (tmp_path / "changed.xml").write_text(xml)
    (tmp_path / "changed.json").write_text(json.dumps(report))
    step = flakehunt.Step("changed", [], str(tmp_path / "changed.xml"), run_report=str(tmp_path / "changed.json"))
    return flakehunt.collect(inputs(runner=runner), [step], str(tmp_path))


def test_a_playwright_test_that_retried_to_green_is_an_error(tmp_path, monkeypatch):
    xml = '<testsuite><testcase classname="b.spec.ts" name="retried"/></testsuite>'
    _, errors, _ = collect_with_reports(tmp_path, monkeypatch, "playwright", 0, xml, PLAYWRIGHT_JSON)
    assert len(errors) == 1
    assert "retried" in errors[0] and "b.spec.ts: retried" in errors[0]


def test_a_vitest_test_that_retried_to_green_is_an_error(tmp_path, monkeypatch):
    xml = '<testsuite><testcase classname=":a.test.ts" name="flaky"/></testsuite>'
    _, errors, _ = collect_with_reports(tmp_path, monkeypatch, "vitest", 0, xml, {"retried": ["a.test.ts: flaky"]})
    assert len(errors) == 1
    assert "1 test(s) retried" in errors[0] and "a.test.ts: flaky" in errors[0]


def test_a_playwright_teardown_error_is_an_error_beside_a_failed_test(tmp_path, monkeypatch):
    xml = '<testsuite><testcase classname="a.spec.ts" name="bad"><failure/></testcase></testsuite>'
    report = {"suites": [], "errors": [{"message": "Error: teardown boom"}]}
    outcomes, errors, _ = collect_with_reports(tmp_path, monkeypatch, "playwright", 1, xml, report)
    assert outcomes == [("a.spec.ts.bad", False, False)]
    assert errors == ["changed: playwright reported an error: Error: teardown boom"]


VITEST_UNHANDLED_XML = """<testsuites>
<testsuite name="a.test.ts"><testcase classname=":a.test.ts" name="ok"/></testsuite>
<testsuite name="vitest unhandled errors">
  <testcase classname="vitest unhandled errors" name="Uncaught Exception: late"><error message="late"/></testcase>
</testsuite>
</testsuites>"""


def test_a_vitest_unhandled_error_is_an_error_and_not_a_failing_test(tmp_path, monkeypatch):
    outcomes, errors, _ = collect_with_reports(tmp_path, monkeypatch, "vitest", 1, VITEST_UNHANDLED_XML, {"retried": []})
    assert outcomes == [("a.test.ts.ok", True, False)]
    assert errors == ["changed: vitest reported an unhandled error: Uncaught Exception: late"]


def test_quarantined_outcomes_carry_the_step_flag(tmp_path, monkeypatch):
    path = Path(tmp_path / "q.xml")
    path.write_text('<testsuite><testcase classname="t" name="a"/></testsuite>')
    monkeypatch.setattr(flakehunt, "run_step", lambda step, cwd: 0)
    outcomes, _, _ = flakehunt.collect(inputs(), [flakehunt.Step("quarantine", [], str(path), quarantine=True)], str(tmp_path))
    assert outcomes == [("t.a", True, True)]
