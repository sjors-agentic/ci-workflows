import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import yaml
from ciwf import testrun
from ciwf.gha import CiwfError


def inp(**kw) -> testrun.Inputs:
    return testrun.Inputs(**{"runner": "nextest", **kw})


def test_bucket_is_stable_and_covers_every_item():
    items = [f"tests/test_{i}.py" for i in range(20)]
    shards = [testrun.shard_items(items, (k, 3), "files") for k in (1, 2, 3)]
    assert sorted(f for shard in shards for f in shard) == sorted(items)
    assert testrun.bucket("tests/test_alpha.py", 3) == 0


def test_empty_bucket_fails():
    with pytest.raises(CiwfError, match="shard 2/3 has no"):
        testrun.shard_items(["tests/test_alpha.py"], (2, 3), "pytest files")


@pytest.mark.parametrize("raw", ["0/2", "3/2", "2", "a/b", "1/0"])
def test_bad_shard(raw):
    with pytest.raises(CiwfError, match="shard must be k/n"):
        testrun.parse_shard(raw)


@pytest.mark.parametrize(
    ("features", "want"),
    [
        ("", []),
        ("all-features", ["--all-features"]),
        ("serde", ["--features", "serde"]),
        ("serde, std", ["--features", "serde,std"]),
    ],
)
def test_features(features, want):
    assert testrun.feature_args(features) == want


def test_bad_feature():
    with pytest.raises(CiwfError, match="not a feature name"):
        testrun.feature_args("serde;rm")


def test_nextest_command(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: str(tmp_path / "target/nextest/ci"))
    steps = testrun.plan_nextest(inp(shard=(2, 3), features="serde", doctests=True), str(tmp_path), str(tmp_path))
    argv = steps[0].argv
    assert argv[:6] == ["cargo", "nextest", "run", "--workspace", "--locked", "--profile"]
    assert ["--partition", "hash:2/3"] == argv[argv.index("--partition") : argv.index("--partition") + 2]
    assert "--no-tests=fail" in argv and ["--features", "serde"] == argv[argv.index("--features") : argv.index("--features") + 2]
    assert len(steps) == 1  # doctests run on shard 1 only
    first = testrun.plan_nextest(inp(doctests=True, args="-p a"), str(tmp_path), str(tmp_path))
    assert first[1].argv == ["cargo", "test", "-p", "a", "--doc", "--locked"]
    assert "--workspace" not in first[0].argv


def test_nextest_coverage_uses_llvm_cov(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    argv = testrun.plan_nextest(inp(coverage="lcov"), str(tmp_path), str(tmp_path))[0].argv
    assert argv[:3] == ["cargo", "llvm-cov", "nextest"] and "--lcov" in argv


def test_pytest_hash_shard(tmp_path: Path):
    for name in ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf"):
        (tmp_path / "tests").mkdir(exist_ok=True)
        (tmp_path / "tests" / f"test_{name}.py").write_text("")
    steps = testrun.plan_pytest(inp(runner="pytest", shard=(2, 3)), str(tmp_path), str(tmp_path), has_split=False)
    assert steps[0].argv[-1] == "tests/test_bravo.py"
    split = testrun.plan_pytest(inp(runner="pytest", shard=(2, 3)), str(tmp_path), str(tmp_path), has_split=True)
    assert split[0].argv[-4:] == ["--splits", "3", "--group", "2"]


def test_go_without_cgo_reports_race_not_run(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "go_patterns", lambda cwd: ["./..."])
    steps, notes = testrun.plan_go(inp(runner="go"), str(tmp_path), str(tmp_path), cgo=False)
    assert "-race" not in steps[0].argv and "race not run" in notes[0]
    steps, _ = testrun.plan_go(inp(runner="go"), str(tmp_path), str(tmp_path), cgo=True)
    assert steps[0].argv[-2:] == ["-race", "./..."]


def test_custom_substitutes_the_shard(tmp_path: Path):
    step = testrun.plan_custom(
        inp(runner="custom", command="task test -- {k} {n}", shard=(2, 5), junit_path="out.xml"), str(tmp_path)
    )[0]
    assert step.argv == ["bash", "-c", "task test -- 2 5"] and step.junit.endswith("out.xml")


def test_read_junit(tmp_path: Path):
    p = tmp_path / "j.xml"
    p.write_text(
        '<testsuites><testsuite name="s"><testcase classname="a" name="ok"/>'
        '<testcase classname="a" name="bad"><failure message="x"/></testcase>'
        '<testcase name="err"><error/></testcase><testcase name="skip"><skipped/></testcase></testsuite></testsuites>'
    )
    res = testrun.read_junit(str(p))
    assert (res.tests, res.failures, res.errors, res.skipped) == (4, 1, 1, 1)
    assert res.failed_names == ["a.bad", "err"]


def test_codecov_refuses_any_self_hosted_runner(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CIWF_RUNNER", "pytest")
    monkeypatch.setenv("CIWF_COVERAGE", "lcov")
    monkeypatch.setenv("CIWF_COVERAGE_UPLOAD", "codecov")
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CIWF_POOL_CACHE", str(tmp_path / "absent"))
    with pytest.raises(CiwfError, match="needs a hosted runner"):
        testrun.read_inputs()
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "github-hosted")
    assert testrun.read_inputs().coverage_upload == "codecov"


def test_codecov_refuses_the_pool(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CIWF_RUNNER", "pytest")
    monkeypatch.setenv("CIWF_COVERAGE", "lcov")
    monkeypatch.setenv("CIWF_COVERAGE_UPLOAD", "codecov")
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CIWF_POOL_CACHE", str(tmp_path))
    with pytest.raises(CiwfError, match="needs a hosted runner"):
        testrun.read_inputs()


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"CIWF_RUNNER": "custom"}, "custom needs a command"),
        ({"CIWF_RUNNER": "pytest", "CIWF_DOCTESTS": "true"}, "doctests is for runner nextest"),
        ({"CIWF_RUNNER": "go", "CIWF_FEATURES": "x"}, "features is for runner nextest"),
        ({"CIWF_RUNNER": "jest"}, "runner must be one of"),
    ],
)
def test_input_errors(monkeypatch, env, error):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match=error):
        testrun.read_inputs()


# --- flaky, quarantine, affected, xdist, durations ---------------------------------------------


@pytest.mark.parametrize(
    ("runner", "mode", "want"),
    [
        ("nextest", "off", []),
        ("nextest", "report", ["--retries", "2"]),
        ("nextest", "fail", ["--retries", "2", "--flaky-result", "fail"]),
        ("pytest", "report", ["--reruns", "2"]),
        ("vitest", "fail", ["--retry", "2"]),
        ("playwright", "report", ["--retries=2"]),
        ("playwright", "fail", ["--retries=2", "--fail-on-flaky-tests"]),
        ("bun", "report", []),
    ],
)
def test_retry_flags(runner, mode, want):
    assert testrun.retry_flags(runner, mode, 2) == want


@pytest.mark.parametrize(
    ("runner", "mode", "want"),
    [
        ("nextest", "exclude", ["-E", "not (test(/q/))"]),
        ("nextest", "only", ["-E", "(test(/q/))"]),
        ("pytest", "only", []),
        ("playwright", "exclude", ["--grep-invert=@quarantine"]),
        ("playwright", "only", ["--grep=@quarantine"]),
        ("vitest", "only", ["--testNamePattern=@quarantine"]),
        ("pytest", "include", []),
    ],
)
def test_quarantine_flags(runner, mode, want):
    assert testrun.quarantine_flags(runner, mode, "test(/q/)") == want


def test_vitest_exclude_pattern_rejects_only_names_with_the_tag():
    flag = testrun.quarantine_flags("vitest", "exclude")[0].split("=", 1)[1]
    assert re.search(flag, "suite fast test") and not re.search(flag, "suite slow @quarantine test")


def test_affected_flags_pass_the_base():
    assert testrun.affected_flags("vitest", "abc1234") == ["--changed=abc1234"]
    assert testrun.affected_flags("playwright", "abc1234") == ["--only-changed=abc1234"]
    assert testrun.affected_flags("bun", "abc1234") == ["--changed=abc1234"]
    assert testrun.affected_flags("pytest", "abc1234") == []


def test_outside_the_graph_names_the_files_a_module_graph_does_not_follow():
    paths = ["src/a.ts", "src/b.tsx", "lib/c.mjs", "tests/fixtures/x.json", "skills/s/SKILL.md", "README.md"]
    assert testrun.outside_the_graph(paths) == ["tests/fixtures/x.json", "skills/s/SKILL.md", "README.md"]


BASE = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("kw", "flaky", "affected", "quarantine", "notice"),
    [
        ({"flaky": "report", "event": "merge_group"}, "report", "off", "include", ""),
        ({"flaky": "report", "event": "pull_request"}, "off", "off", "include", "merge_group only"),
        ({"flaky": "fail", "event": "merge_group", "runner": "bun"}, "off", "off", "include", "no per-test retry"),
        ({"affected": "auto", "event": "pull_request", "runner": "vitest", "affected_base": BASE}, "off", "auto", "include", ""),
        (
            {"affected": "auto", "event": "merge_group", "runner": "vitest", "affected_base": BASE},
            "off",
            "off",
            "include",
            "merge_group runs every test",
        ),
        (
            {"affected": "auto", "event": "push", "runner": "playwright", "affected_base": BASE},
            "off",
            "off",
            "include",
            "push runs every test",
        ),
        (
            {"affected": "auto", "event": "pull_request", "runner": "vitest", "affected_base": BASE, "heavy_tier": True},
            "off",
            "off",
            "include",
            "heavy tier",
        ),
        (
            {"affected": "auto", "event": "pull_request", "runner": "pytest", "affected_base": BASE},
            "off",
            "off",
            "include",
            "no native changed-only",
        ),
        ({"affected": "auto", "event": "pull_request", "runner": "vitest"}, "off", "off", "include", "no base sha"),
        ({"quarantine": "exclude", "runner": "nextest"}, "off", "off", "include", "no quarantine-file"),
        ({"quarantine": "exclude", "runner": "go"}, "off", "off", "include", "no quarantine filter"),
        ({"quarantine": "exclude", "runner": "nextest", "quarantine_file": "q.txt"}, "off", "off", "exclude", ""),
    ],
)
def test_policy_forces_event_bound_inputs_off(kw, flaky, affected, quarantine, notice):
    out, notes = testrun.apply_policy(inp(**kw))
    assert (out.flaky, out.affected, out.quarantine) == (flaky, affected, quarantine)
    assert (notice in " ".join(notes)) if notice else not notes


def test_policy_does_not_change_its_input():
    original = inp(flaky="report", event="pull_request")
    testrun.apply_policy(original)
    assert original.flaky == "report"


def test_quarantine_only_needs_a_runner_with_a_filter(monkeypatch):
    monkeypatch.setenv("CIWF_RUNNER", "go")
    monkeypatch.setenv("CIWF_QUARANTINE", "only")
    with pytest.raises(CiwfError, match="quarantine only needs a runner"):
        testrun.read_inputs()


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"CIWF_RUNNER": "nextest", "CIWF_XDIST": "auto"}, "xdist is for runner pytest"),
        ({"CIWF_RUNNER": "pytest", "CIWF_QUARANTINE_FILE": "q.txt"}, "quarantine-file is a nextest"),
        ({"CIWF_RUNNER": "pytest", "CIWF_FLAKY": "sometimes"}, "flaky must be one of"),
        ({"CIWF_RUNNER": "pytest", "CIWF_RETRIES": "0"}, "retries must be a whole number"),
        ({"CIWF_RUNNER": "pytest", "CIWF_DURATIONS": "-1"}, "durations must be a whole number"),
        ({"CIWF_RUNNER": "pytest", "CIWF_XDIST_DIST": "random"}, "xdist-dist must be one of"),
        ({"CIWF_RUNNER": "go", "CIWF_COVERAGE": "lcov", "CIWF_FLAKY": "report"}, "go cannot combine coverage with flaky"),
    ],
)
def test_new_input_errors(monkeypatch, env, error):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match=error):
        testrun.read_inputs()


def test_pytest_flags_for_durations_xdist_retries_and_quarantine(tmp_path: Path):
    argv = testrun.plan_pytest(
        inp(runner="pytest", durations=5, xdist="auto", xdist_dist="loadgroup", flaky="report", quarantine="exclude"),
        str(tmp_path),
        str(tmp_path),
        has_split=False,
    )[0].argv
    assert "--durations=5" in argv
    assert argv[argv.index("-n") : argv.index("-n") + 4] == ["-n", "auto", "--dist", "loadgroup"]
    assert ["--reruns", "2"] == argv[argv.index("--reruns") : argv.index("--reruns") + 2]
    assert "-m" not in argv and "ciwf_pytest_events" in argv


def test_pytest_defaults_add_no_new_flag_but_durations(tmp_path: Path):
    argv = testrun.plan_pytest(inp(runner="pytest"), str(tmp_path), str(tmp_path), has_split=False)[0].argv
    assert [a for a in argv if a.startswith("--junitxml")] and "--durations=20" in argv
    assert not {"-n", "-m", "--reruns"} & set(argv)


def test_pytest_xdist_keeps_coverage_and_pytest_split(tmp_path: Path):
    argv = testrun.plan_pytest(
        inp(runner="pytest", shard=(2, 3), xdist="auto", coverage="lcov"), str(tmp_path), str(tmp_path), has_split=True
    )[0].argv
    assert "--cov" in argv and "-n" in argv and argv[-4:] == ["--splits", "3", "--group", "2"]


def test_pytest_refuses_args_that_clash_with_xdist(tmp_path: Path):
    with pytest.raises(CiwfError, match="xdist sets -n"):
        testrun.plan_pytest(inp(runner="pytest", xdist="auto", args="-n 4"), str(tmp_path), str(tmp_path), has_split=False)


def test_nextest_quarantine_builds_the_filterset_and_lists_it(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    (tmp_path / "q.txt").write_text("# quarantined\ntest(/::flaky_/)\n")
    step = testrun.plan_nextest(inp(quarantine="exclude", quarantine_file="q.txt", flaky="fail"), str(tmp_path), str(tmp_path))[0]
    assert ["-E", "not (test(/::flaky_/))"] == step.argv[step.argv.index("-E") : step.argv.index("-E") + 2]
    assert "--flaky-result" in step.argv and "--no-tests=fail" in step.argv
    assert step.list_argv[:3] == ["cargo", "nextest", "list"] and step.list_argv[-2:] == ["-E", "test(/::flaky_/)"]
    only = testrun.plan_nextest(inp(quarantine="only", quarantine_file="q.txt"), str(tmp_path), str(tmp_path))[0]
    assert "--no-tests=pass" in only.argv
    with pytest.raises(CiwfError, match="remove -E"):
        testrun.plan_nextest(inp(quarantine="exclude", quarantine_file="q.txt", args="-E all()"), str(tmp_path), str(tmp_path))


def test_nextest_quarantine_only_skips_the_unfiltered_doctests(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    (tmp_path / "q.txt").write_text("test(/::flaky_/)\n")
    only, notes = testrun.apply_policy(inp(quarantine="only", quarantine_file="q.txt", doctests=True))
    assert not only.doctests and "doctests: off" in " ".join(notes)
    assert [s.label for s in testrun.plan_nextest(only, str(tmp_path), str(tmp_path))] == ["nextest"]
    for mode in ("exclude", "include"):
        kept, notes = testrun.apply_policy(inp(quarantine=mode, quarantine_file="q.txt", doctests=True))
        assert kept.doctests and not notes
        assert [s.label for s in testrun.plan_nextest(kept, str(tmp_path), str(tmp_path))] == ["nextest", "doctests"]


def test_nextest_layers_the_repository_preset_before_the_action_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    (tmp_path / ".config" / "ciwf").mkdir(parents=True)
    (tmp_path / ".config" / "ciwf" / "nextest.toml").write_text("")
    argv = testrun.plan_nextest(inp(), str(tmp_path), str(tmp_path))[0].argv
    tools = [a.split(":", 1)[0] for i, a in enumerate(argv) if i and argv[i - 1] == "--tool-config-file"]
    assert tools == ["ciwf-preset", "ciwf"]


def test_go_reruns_through_gotestsum_with_packages_and_a_failure_cap(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "go_patterns", lambda cwd: ["./..."])
    argv = testrun.plan_go(inp(runner="go", flaky="report", retries=3), str(tmp_path), str(tmp_path), cgo=False)[0][0].argv
    assert "--rerun-fails=3" in argv and "--rerun-fails-max-failures=10" in argv
    assert argv[argv.index("--packages") + 1] == "./..." and argv[-1] != "./..."
    plain = testrun.plan_go(inp(runner="go"), str(tmp_path), str(tmp_path), cgo=False)[0][0].argv
    assert "--rerun-fails=2" not in plain and plain[-1] == "./..."


def test_vitest_and_playwright_record_retries_only_when_retries_are_tracked(tmp_path: Path):
    vitest = testrun.plan_vitest(
        inp(runner="vitest", flaky="report", affected="auto", affected_base=BASE), str(tmp_path), str(tmp_path)
    )[0]
    reporter = str(tmp_path / testrun.VITEST_REPORTER)
    assert f"--reporter={reporter}" in vitest.argv and f"--changed={BASE}" in vitest.argv
    assert vitest.env["CIWF_RETRY_FILE"] == vitest.retry_report and Path(reporter).is_file()
    assert not testrun.plan_vitest(inp(runner="vitest"), str(tmp_path), str(tmp_path))[0].retry_report
    pw = testrun.plan_playwright(inp(runner="playwright", flaky="fail"), str(tmp_path), str(tmp_path))[0]
    assert "--reporter=line,junit,json" in pw.argv and "PLAYWRIGHT_JSON_OUTPUT_FILE" in pw.env
    forced_off, _ = testrun.apply_policy(inp(runner="playwright", flaky="fail", event="pull_request"))
    assert testrun.plan_playwright(forced_off, str(tmp_path), str(tmp_path))[0].retry_report  # a per-test setting can still retry


def test_playwright_quarantine_listing_forces_the_list_reporter(tmp_path: Path):
    step = testrun.plan_playwright(inp(runner="playwright", quarantine="only"), str(tmp_path), str(tmp_path))[0]
    assert "--reporter=list" in step.list_argv and "--list" in step.list_argv
    assert "json" not in " ".join(step.list_argv) and not step.list_env


@pytest.mark.parametrize("spelling", [["--config", "ui/pw.config.ts"], ["--config=ui/pw.config.ts"], ["-c", "ui/pw.config.ts"]])
def test_vitest_and_playwright_quarantine_listing_reads_the_config_of_the_run(tmp_path: Path, spelling: list[str]):
    args = " ".join(["--bail", *spelling])
    for plan_runner, runner in ((testrun.plan_vitest, "vitest"), (testrun.plan_playwright, "playwright")):
        step = plan_runner(inp(runner=runner, args=args), str(tmp_path), str(tmp_path))[0]
        assert step.list_argv[-len(spelling) :] == spelling and "--bail" not in step.list_argv


def test_pytest_quarantine_listing_reads_the_config_of_the_run(tmp_path: Path):
    for spelling in (["-c", "ci/pytest.ini"], ["--config-file=ci/pytest.ini"], ["--rootdir", "sub"]):
        step = testrun.plan_pytest(inp(runner="pytest", args=" ".join(spelling)), str(tmp_path), str(tmp_path), has_split=False)[
            0
        ]
        assert step.list_argv[-3 - len(spelling) : -3] == spelling


def test_a_replacement_command_schedules_no_quarantine_listing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    (tmp_path / "q.txt").write_text("test(/::flaky_/)\n")
    plans = {
        "playwright": testrun.plan_playwright(inp(runner="playwright", command="./ci/run-e2e"), str(tmp_path), str(tmp_path)),
        "vitest": testrun.plan_vitest(inp(runner="vitest", command="./ci/run-unit"), str(tmp_path), str(tmp_path)),
        "pytest": testrun.plan_pytest(inp(runner="pytest", command="./ci/run-py"), str(tmp_path), str(tmp_path), has_split=False),
        "nextest": testrun.plan_nextest(
            inp(command="./ci/run-rs", quarantine="include", quarantine_file="q.txt"), str(tmp_path), str(tmp_path)
        ),
    }
    for runner, steps in plans.items():
        assert len(steps) == 1 and not steps[0].list_argv, runner
        assert steps[0].argv[0].startswith("./ci/run-"), runner
        assert [a for a in steps[0].argv if a.startswith("./ci/run-")] == steps[0].argv[:1], runner  # the command appears once


def test_empty_selection_is_allowed_for_changed_only_and_quarantine_only_runs():
    assert testrun.empty_run_allowed(inp(runner="vitest", affected="auto"))
    assert testrun.empty_run_allowed(inp(runner="pytest", quarantine="only"))
    assert not testrun.empty_run_allowed(inp(runner="pytest", quarantine="exclude"))
    assert not testrun.empty_run_allowed(inp(runner="nextest", quarantine="only"))  # no quarantine-file: not active


def test_quarantine_only_runs_may_select_nothing_in_the_planned_commands(tmp_path: Path):
    vitest = testrun.plan_vitest(inp(runner="vitest", quarantine="only"), str(tmp_path), str(tmp_path))[0].argv
    playwright = testrun.plan_playwright(inp(runner="playwright", quarantine="only"), str(tmp_path), str(tmp_path))[0].argv
    assert "--passWithNoTests" in vitest and "--pass-with-no-tests" in playwright
    gate = testrun.plan_playwright(inp(runner="playwright", quarantine="exclude"), str(tmp_path), str(tmp_path))[0].argv
    assert "--pass-with-no-tests" not in gate


NEXTEST_JUNIT = """<testsuites><testsuite name="proj">
<testcase name="a::ok" classname="proj" time="0.5"/>
<testcase name="a::flaky" classname="proj" time="2.5"><flakyFailure message="x"/></testcase>
<testcase name="a::bad" classname="proj" time="1.5"><failure message="x"/><rerunFailure message="x"/></testcase>
</testsuite></testsuites>"""

PYTEST_JUNIT = """<testsuites><testsuite name="pytest">
<testcase classname="t" name="test_ok" time="0.1"/>
<testcase classname="t" name="test_flaky" time="0.2"><failure message="x"/></testcase>
<testcase classname="t" name="test_flaky" time="0.3"/>
<testcase classname="t" name="test_bad" time="0.1"><error message="x"/></testcase>
<testcase classname="t" name="test_bad" time="0.1"><failure message="x"/></testcase>
<testcase classname="t" name="test_counted" time="0.1"/>
<testcase classname="t" name="test_counted" time="0.1"/>
</testsuite></testsuites>"""


def test_read_junit_finds_nextest_retries_and_times(tmp_path: Path):
    p = tmp_path / "j.xml"
    p.write_text(NEXTEST_JUNIT)
    res = testrun.read_junit(str(p))
    assert res.retried == ["proj.a::flaky", "proj.a::bad"]
    assert (res.tests, res.failures) == (3, 1)
    assert testrun.slowest(res.times, 2) == [("proj.a::flaky", 2.5), ("proj.a::bad", 1.5)]


def test_read_junit_collapses_pytest_reruns_to_the_last_attempt(tmp_path: Path):
    p = tmp_path / "j.xml"
    p.write_text(PYTEST_JUNIT)
    res = testrun.read_junit(str(p), repeats_are_retries=True)
    assert (res.tests, res.failures, res.failed_names) == (4, 1, ["t.test_bad"])
    # test_counted passed on both attempts (go -count=2): repeated, not retried
    assert res.retried == ["t.test_flaky", "t.test_bad"]
    assert testrun.read_junit(str(p)).tests == 7  # without retries, repeated ids are separate tests


def test_slowest_skips_zero_times_and_breaks_ties_by_name():
    times = [("b", 1.0), ("a", 1.0), ("z", 0.0), ("c", 3.0)]
    assert testrun.slowest(times, 3) == [("c", 3.0), ("a", 1.0), ("b", 1.0)]


def pw_test(project: str, *statuses: str) -> dict:
    return {"projectName": project, "status": "x", "results": [{"status": s} for s in statuses]}


def test_flaky_from_playwright_json_counts_attempts_and_keeps_ids_distinct():
    report = {
        "suites": [
            {
                "title": "a.spec.ts",
                "file": "a.spec.ts",
                "specs": [{"file": "a.spec.ts", "title": "fine", "tests": [pw_test("one", "passed")]}],
                "suites": [
                    {
                        "title": "grp",
                        "file": "a.spec.ts",
                        "specs": [
                            # flaky in one project, out of retries in the other
                            {
                                "file": "a.spec.ts",
                                "title": "shaky",
                                "tests": [pw_test("one", "failed", "passed"), pw_test("two", "failed", "failed", "failed")],
                            },
                            {"file": "a.spec.ts", "title": "steady", "tests": [pw_test("one", "passed")]},
                        ],
                    },
                    {
                        "title": "other",
                        "file": "a.spec.ts",
                        "specs": [{"file": "a.spec.ts", "title": "shaky", "tests": [pw_test("one", "failed", "passed")]}],
                    },
                ],
            }
        ]
    }
    assert testrun.flaky_from_playwright_json(json.dumps(report)) == [
        "a.spec.ts › grp › shaky [one]",
        "a.spec.ts › grp › shaky [two]",
        "a.spec.ts › other › shaky [one]",
    ]


def test_flaky_from_playwright_json_keeps_projects_with_one_name_apart():
    def retried(project_id: str, name: str = "") -> dict:
        return {**pw_test(name, "failed", "passed"), "projectId": project_id}

    def report(*tests: dict) -> str:
        spec = {"file": "a.spec.ts", "title": "shaky", "tests": list(tests)}
        return json.dumps({"suites": [{"title": "a.spec.ts", "specs": [spec]}]})

    assert testrun.flaky_from_playwright_json(report(retried("web", "web"), retried("api", "api"))) == [
        "a.spec.ts › shaky [api]",
        "a.spec.ts › shaky [web]",
    ]
    same = testrun.flaky_from_playwright_json(report(retried("", "web"), retried("web-1", "web")))
    assert same == ['a.spec.ts › shaky [web] (project id "")', 'a.spec.ts › shaky [web] (project id "web-1")']
    unnamed = testrun.flaky_from_playwright_json(report(retried(""), retried("-1")))
    assert unnamed == ['a.spec.ts › shaky (project id "")', 'a.spec.ts › shaky (project id "-1")']


def test_flaky_from_playwright_json_rejects_a_document_that_is_not_a_report():
    bad_results = ('{"results": {}}', '{"results": null}', '{"results": ["passed"]}')
    for text in (
        "{}",
        "[]",
        '{"suites": {}}',
        '{"suites": [{"specs": [{"tests": [{}]}]}]}',
        *[f'{{"suites": [{{"specs": [{{"tests": [{t}]}}]}}]}}' for t in bad_results],
    ):
        with pytest.raises((TypeError, KeyError, ValueError)):
            testrun.flaky_from_playwright_json(text)
    assert testrun.flaky_from_playwright_json('{"suites": []}') == []
    clean = {"suites": [{"specs": [{"file": "a.spec.ts", "title": "t", "tests": [pw_test("one", "passed")]}]}]}
    assert testrun.flaky_from_playwright_json(json.dumps(clean)) == []


def vitest_lines(*events: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


def test_flaky_from_vitest_events_keeps_projects_apart_and_needs_the_closing_line():
    def retried(project: str, file: str = "/w/a/v.test.js") -> dict:
        return {"id": f"{project}:{file}", "project": project, "file": file, "name": "shaky"}

    text = vitest_lines(retried("one"), retried("two"), retried(""), retried("one", "/w/b/v.test.js"), {"done": 2})
    assert testrun.flaky_from_vitest_events(text, "/w") == [
        "a/v.test.js.shaky",
        "a/v.test.js.shaky [one]",
        "a/v.test.js.shaky [two]",
        "b/v.test.js.shaky [one]",
    ]
    assert testrun.flaky_from_vitest_events(vitest_lines({"done": 0}), "/w") == []
    after_done = vitest_lines(retried("one"), {"done": 1}, retried("two"))
    unfinished = ("", vitest_lines(retried("one")), "{}\n", after_done, vitest_lines({"done": 1}, {"done": 1}))
    no_count = tuple(vitest_lines(retried("one"), {"done": v}) for v in (None, True, -1, "2", 1.5))
    for text in (*unfinished, *no_count):
        with pytest.raises((ValueError, KeyError)):
            testrun.flaky_from_vitest_events(text, "/w")


def test_flaky_from_vitest_events_keeps_cases_with_one_name_apart():
    def row(case_id: str, name: str = "row") -> dict:
        return {"id": case_id, "project": "p", "file": "/w/v.test.js", "name": name}

    text = vitest_lines(row("h_0_1"), row("h_0_2"), row("h_0_1"), row("h_0_3", "alone"), {"done": 1})
    assert testrun.flaky_from_vitest_events(text, "/w") == [
        "v.test.js.alone [p]",
        "v.test.js.row [p] (id h_0_1)",
        "v.test.js.row [p] (id h_0_2)",
    ]


def test_list_parsers():
    nextest = {
        "rust-suites": {
            "proj": {
                "testcases": {
                    "a::q": {"filter-match": {"status": "matches"}},
                    "a::ok": {"filter-match": {"status": "mismatch", "reason": "expression"}},
                }
            }
        }
    }
    assert testrun.parse_nextest_list(json.dumps(nextest)) == ["proj.a::q"]
    pytest_out = "ciwf-item tests/t.py::test_q\nciwf-item tests/t.py::test_r[1]\ntests/t.py: 2\n"
    assert testrun.parse_pytest_list(pytest_out) == ["tests/t.py::test_q", "tests/t.py::test_r[1]"]
    vitest = 'npm notice x\n[{"name": "q @quarantine", "file": "/w/src/a.test.ts"}]'
    assert testrun.parse_vitest_list(vitest, "/w") == ["src/a.test.ts.q @quarantine"]
    assert testrun.parse_playwright_list("Listing tests:\n  a.spec.ts:3:1 › q @quarantine\nTotal: 1 test in 1 file\n") == [
        "a.spec.ts:3:1 › q @quarantine"
    ]


@pytest.mark.parametrize(
    ("event", "ref", "want"),
    [
        ("push", "refs/heads/main", True),
        ("push", "refs/heads/feature", False),
        ("push", "refs/tags/v1", False),
        ("schedule", "refs/heads/main", True),
        ("pull_request", "refs/pull/1/merge", False),
        ("merge_group", "refs/heads/gh-readonly-queue/main/x", False),
    ],
)
def test_the_junit_baseline_comes_from_trusted_default_branch_runs(event, ref, want):
    assert testrun.baseline_run(event, ref, "main") is want


@pytest.mark.parametrize(
    ("runner", "want"),
    [
        ("nextest", ["--retries", "0"]),
        ("pytest", ["--force-reruns", "0"]),  # beats a `flaky` marker, which beats --reruns 0
        ("vitest", ["--retry", "0"]),
        ("playwright", ["--retries=0"]),
        ("go", []),
    ],
)
def test_a_retry_mode_forced_off_asks_the_runner_for_zero_retries(runner, want):
    policy, _ = testrun.apply_policy(inp(runner=runner, flaky="fail", event="pull_request"))
    assert policy.flaky == "off" and testrun.retry_args(policy, runner) == want


def test_retry_args_add_nothing_when_flaky_was_never_asked_for():
    policy, notes = testrun.apply_policy(inp(runner="nextest", event="pull_request"))
    assert notes == [] and testrun.retry_args(policy, "nextest") == []


def test_nextest_plan_on_a_pull_request_overrides_the_repository_retry_setting(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    policy, _ = testrun.apply_policy(inp(flaky="report", event="pull_request"))
    argv = testrun.plan_nextest(policy, str(tmp_path), str(tmp_path))[0].argv
    assert argv[argv.index("--retries") : argv.index("--retries") + 2] == ["--retries", "0"]


def test_quarantined_tests_are_listed_in_include_mode_without_a_filter(tmp_path: Path):
    step = testrun.plan_pytest(inp(runner="pytest", quarantine="include"), str(tmp_path), str(tmp_path), has_split=False)[0]
    assert step.list_argv[-1] == "--collect-only" and step.list_env["CIWF_QUARANTINE"] == "only"
    assert "-m" not in step.argv  # the run itself is not filtered
    pw = testrun.plan_playwright(inp(runner="playwright"), str(tmp_path), str(tmp_path))[0]
    assert pw.list_argv and not any(a.startswith("--grep") for a in pw.argv)
    include = inp(runner="pytest")
    assert "Quarantined tests (1)" in "\n".join(testrun.extra_blocks(include, [], [], ["t.py::test_q"], True))
    assert testrun.extra_blocks(include, [], [], [], True) == []  # nothing tagged: no section


def test_the_retry_section_lists_every_test_not_just_the_first_fifty():
    ids = [f"t{i:03}" for i in range(75)]
    block = testrun.flaky_block(ids)
    assert "(75)" in block and "`t074`" in block and "more" not in block and "bead" in block


def test_pytest_plan_records_reruns_through_a_plugin(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    step = testrun.plan_pytest(inp(runner="pytest", flaky="report"), str(tmp_path), str(tmp_path), has_split=False)[0]
    assert step.argv[step.argv.index("-p") + 1] == testrun.PYTEST_PLUGIN
    assert step.env["PYTHONPATH"] == str(tmp_path / "pytest-plugin") and step.env["CIWF_RERUN_FILE"] == step.rerun_file
    assert "-p" not in testrun.plan_pytest(inp(runner="pytest"), str(tmp_path), str(tmp_path), has_split=False)[0].argv


def test_the_rerun_plugin_records_a_node_id_for_each_rerun_outcome(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    plugin_dir, rerun_file = testrun.pytest_plugin(str(tmp_path))
    namespace: dict = {}
    exec((Path(plugin_dir) / f"{testrun.PYTEST_PLUGIN}.py").read_text(), namespace)  # noqa: S102
    module = SimpleNamespace(pytest_runtest_logreport=namespace["pytest_runtest_logreport"])
    monkeypatch.setenv("CIWF_RERUN_FILE", rerun_file)
    for outcome, nodeid in (("rerun", "t.py::a"), ("passed", "t.py::b"), ("rerun", "t.py::a"), ("rerun", "t.py::c")):
        module.pytest_runtest_logreport(SimpleNamespace(outcome=outcome, nodeid=nodeid))
    assert testrun.read_rerun_events(rerun_file) == ["t.py::a", "t.py::c"]  # one id per test
    assert testrun.read_rerun_events(str(tmp_path / "none.txt")) == []


def test_pytest_lists_quarantined_node_ids_when_the_repository_adds_quiet_to_addopts(tmp_path: Path):
    """Real pytest: `-q` in addopts, plus the listing's own flags, would turn node ids into counts."""
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\nmarkers =\n    quarantine: tracked flake\n")
    (tmp_path / "test_a.py").write_text(
        "import pytest\n\n\n@pytest.mark.quarantine\n@pytest.mark.parametrize('x', [1, 2])\n"
        "def test_q(x):\n    pass\n\n\ndef test_fine():\n    pass\n"
    )
    step = testrun.plan_pytest(inp(runner="pytest"), str(tmp_path), str(tmp_path / "tmp"), has_split=False)[0]
    assert step.list_parser is not None and step.list_argv[:4] == ["uv", "run", "pytest", "-q"]
    step.list_argv = [sys.executable, "-m", "pytest", *step.list_argv[4:]]  # the test interpreter, not uv
    listing = testrun.list_quarantined(step, str(tmp_path))
    assert listing == ["test_a.py::test_q[1]", "test_a.py::test_q[2]"]


def test_a_missing_or_unusable_retry_report_is_not_a_clean_run(tmp_path: Path):
    report = tmp_path / "report"
    vitest = testrun.Step("vitest", ["vitest"], retry_report=str(report))
    assert testrun.read_retry_report(vitest, str(tmp_path)) is None  # missing
    report.write_text("{not json")
    assert testrun.read_retry_report(vitest, str(tmp_path)) is None
    report.write_text("{}\n")  # a JSON object, but no closing line
    assert testrun.read_retry_report(vitest, str(tmp_path)) is None
    report.write_text('{"done": null}\n')
    assert testrun.read_retry_report(vitest, str(tmp_path)) is None
    report.write_text('{"done": 0}\n')
    assert testrun.read_retry_report(vitest, str(tmp_path)) == []
    playwright = testrun.Step("playwright", ["playwright"], retry_report=str(report))
    report.write_text("{}")  # Playwright's reader would default a missing `suites` to a clean run
    assert testrun.read_retry_report(playwright, str(tmp_path)) is None
    report.write_text('{"suites": [{"specs": [{"tests": [{"results": {}}]}]}]}')
    assert testrun.read_retry_report(playwright, str(tmp_path)) is None
    report.write_text('{"suites": []}')
    assert testrun.read_retry_report(playwright, str(tmp_path)) == []
    assert testrun.read_retry_report(testrun.Step("nextest", ["x"]), str(tmp_path)) == []


def run_vitest(
    tmp_path: Path, monkeypatch, flaky: str, junit: str, report: str | None, event: str = "merge_group"
) -> tuple[int, dict[str, str], str]:
    """run() for vitest with a stubbed vitest that writes a JUnit file and maybe a retry report."""
    out, summary = tmp_path / "out", tmp_path / "summary.md"
    for k, v in {
        "CIWF_RUNNER": "vitest",
        "CIWF_FLAKY": flaky,
        "CIWF_JUNIT": junit,
        "CIWF_EVENT": event,
        "GITHUB_WORKSPACE": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path / "tmp"),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary),
    }.items():
        monkeypatch.setenv(k, v)

    def fake_run_step(step: testrun.Step, cwd: str) -> int:
        Path(step.junit).write_text('<testsuite><testcase classname="v" name="a" time="1"/></testsuite>')
        if report is not None:
            Path(step.retry_report).write_text(report)
        return 0

    monkeypatch.setattr(testrun, "run_step", fake_run_step)
    rc = testrun.run()
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return rc, outputs, summary.read_text() if summary.exists() else ""


def retried_line(tmp_path: Path, name: str = "shaky") -> dict:
    return {"id": f"id-{name}", "project": "", "file": str(tmp_path / "v.test.js"), "name": name}


def test_flaky_fail_fails_without_a_usable_retry_report_but_report_mode_only_warns(tmp_path: Path, monkeypatch, capsys):
    for report in (None, "{}\n", "{not json"):  # missing, an object with no closing line, unreadable
        rc, _, _ = run_vitest(tmp_path, monkeypatch, "fail", "summary", report)
        assert rc == 1 and "cannot confirm that no test was retried" in capsys.readouterr().out
        rc, _, _ = run_vitest(tmp_path, monkeypatch, "report", "summary", report)
        assert rc == 0


def test_flaky_fail_passes_on_a_complete_report_with_no_retried_test(tmp_path: Path, monkeypatch):
    rc, outputs, _ = run_vitest(tmp_path, monkeypatch, "fail", "summary", vitest_lines({"done": 1}))
    assert rc == 0 and outputs["flaky"] == "[]"


def test_junit_off_still_writes_every_retried_test_to_the_summary(tmp_path: Path, monkeypatch):
    report = vitest_lines(*[retried_line(tmp_path, f"t{i:03}") for i in range(60)], {"done": 1})
    rc, outputs, summary = run_vitest(tmp_path, monkeypatch, "report", "off", report)
    assert rc == 0 and len(json.loads(outputs["flaky"])) == 60
    assert "v.test.js.t059" in summary and "### test:" not in summary


def test_a_retry_forced_off_still_fails_when_a_per_test_setting_retries(tmp_path: Path, monkeypatch, capsys):
    """flaky: report on a pull request is forced off, but `test(..., { retry: 2 })` beats `--retry 0`."""
    rc, outputs, _ = run_vitest(
        tmp_path, monkeypatch, "report", "summary", vitest_lines(retried_line(tmp_path), {"done": 1}), "pull_request"
    )
    assert rc == 1 and json.loads(outputs["flaky"]) == ["v.test.js.shaky"]
    assert "retries are off on pull_request" in capsys.readouterr().out
    rc, _, _ = run_vitest(tmp_path, monkeypatch, "report", "summary", vitest_lines({"done": 1}), "pull_request")
    assert rc == 0
    rc, _, _ = run_vitest(tmp_path, monkeypatch, "report", "summary", None, "pull_request")
    assert rc == 1  # no report, no evidence that nothing retried
    rc, _, _ = run_vitest(tmp_path, monkeypatch, "off", "summary", None, "pull_request")
    assert rc == 0  # retries were never asked for: nothing is tracked


def test_pytest_quarantine_keeps_the_repository_marker_expression(tmp_path: Path):
    """A real pytest run: addopts `-m "not integration"` still applies next to the quarantine selection."""
    (tmp_path / "pytest.ini").write_text(
        '[pytest]\naddopts = -m "not integration"\nmarkers =\n    integration: slow\n    quarantine: flaky\n'
    )
    (tmp_path / "test_sample.py").write_text(
        "import pytest\n\n"
        "def test_plain(): pass\n\n"
        "@pytest.mark.integration\ndef test_integration(): pass\n\n"
        "@pytest.mark.quarantine\ndef test_quarantined(): pass\n\n"
        "@pytest.mark.quarantine\n@pytest.mark.integration\ndef test_quarantined_integration(): pass\n"
    )

    def run(mode: str) -> set[str]:
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        command = f"{sys.executable} -m pytest -p no:cacheprovider"
        step = testrun.plan_pytest(
            inp(runner="pytest", command=command, quarantine=mode), str(tmp_path), str(out), has_split=False
        )[0]
        proc = subprocess.run(
            [*step.argv, "--collect-only", "-q"],
            cwd=tmp_path,
            env={**os.environ, **step.env},
            capture_output=True,
            text=True,
            check=True,
        )
        return {ln.split("::")[1] for ln in proc.stdout.splitlines() if ln.startswith("test_sample.py::")}

    assert run("include") == {"test_plain", "test_quarantined"}
    assert run("exclude") == {"test_plain"}
    assert run("only") == {"test_quarantined"}


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _pr_repo(tmp_path, changed: dict[str, str]) -> str:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("export const a = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    for path, text in changed.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "topic")
    return base


def test_a_script_only_change_keeps_vitest_changed_only(tmp_path):
    base = _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n"})
    assert testrun.affected_fallback(inp(runner="vitest", affected="auto", affected_base=base), str(tmp_path)) == ""


def test_a_changed_fixture_runs_every_test(tmp_path):
    # The module graph does not know which tests open the fixture, so --changed could select none of them.
    base = _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n", "tests/fixtures/x.json": "{}\n"})
    why = testrun.affected_fallback(inp(runner="vitest", affected="auto", affected_base=base), str(tmp_path))
    assert why.startswith("tests/fixtures/x.json changed")


@pytest.mark.parametrize(
    ("path", "text", "mode"),
    [
        ("skills/s/scripts/lint.ts", "export {}\n", 0o644),
        ("packages/cli/bin/cli.js", "export {}\n", 0o644),
        ("src/tool.ts", "#!/usr/bin/env bun\nexport {}\n", 0o644),
        ("src/run.mjs", "export {}\n", 0o755),
    ],
)
@pytest.mark.parametrize("runner", ["vitest", "bun"])
def test_a_changed_entry_point_script_runs_every_test(tmp_path, monkeypatch, runner, path, text, mode):
    # tool-clis.test.ts spawns `bun <script>` and never imports it, so --changed would select none of its tests.
    monkeypatch.setattr(testrun, "bun_version", lambda cwd, launcher: (1, 4, 4))
    base = _pr_repo(tmp_path, {path: text})
    (tmp_path / path).chmod(mode)  # the checkout's mode is what the action reads
    why = testrun.affected_fallback(inp(runner=runner, affected="auto", affected_base=base), str(tmp_path))
    assert why.startswith(f"{path} changed, a script")


def test_a_missing_base_runs_every_test(tmp_path):
    _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n"})
    why = testrun.affected_fallback(inp(runner="vitest", affected="auto", affected_base="f" * 40), str(tmp_path))
    assert "not in the checkout" in why


@pytest.mark.parametrize(("version", "narrows"), [("1.3.13", True), ("1.4.4", True), ("1.3.12", False), ("", False)])
def test_bun_needs_1_3_13_for_changed_only(tmp_path, monkeypatch, version, narrows):
    base = _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n"})
    monkeypatch.setattr(
        testrun, "bun_version", lambda cwd, launcher: tuple(int(x) for x in version.split(".")) if version else None
    )
    why = testrun.affected_fallback(inp(runner="bun", affected="auto", affected_base=base), str(tmp_path))
    assert (why == "") is narrows


def test_a_sharded_bun_run_runs_every_test(tmp_path, monkeypatch):
    base = _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n"})
    monkeypatch.setattr(testrun, "bun_version", lambda cwd, launcher: (1, 4, 4))
    why = testrun.affected_fallback(inp(runner="bun", affected="auto", affected_base=base, shard=(1, 2)), str(tmp_path))
    assert "sharded" in why


def test_bun_passes_changed_when_affected(tmp_path):
    steps = testrun.plan_bun(inp(runner="bun", affected="auto", affected_base=BASE), str(tmp_path), str(tmp_path))
    assert f"--changed={BASE}" in steps[0].argv


def test_a_changed_fixture_outside_the_working_directory_runs_every_test_under_diff_relative(tmp_path):
    # With diff.relative=true, a plain git diff run from packages/web omits fixtures/shared.json.
    base = _pr_repo(tmp_path, {"fixtures/shared.json": "{}\n", "packages/web/src/a.ts": "export const a = 2\n"})
    _git(tmp_path, "config", "diff.relative", "true")
    web = tmp_path / "packages" / "web"
    assert testrun.changed_paths(str(web), base) == ["fixtures/shared.json", "packages/web/src/a.ts"]
    why = testrun.affected_fallback(inp(runner="vitest", affected="auto", affected_base=base), str(web))
    assert why.startswith("fixtures/shared.json changed")


def test_playwright_checks_the_base_commit_only(tmp_path, monkeypatch):
    # --only-changed reads the diff itself, so a diff git cannot give (no merge base) does not stop it.
    base = _pr_repo(tmp_path, {"fixtures/shared.json": "{}\n"})
    monkeypatch.setattr(testrun, "changed_paths", lambda cwd, base: pytest.fail("playwright needs no diff"))
    assert testrun.affected_fallback(inp(runner="playwright", affected="auto", affected_base=base), str(tmp_path)) == ""
    why = testrun.affected_fallback(inp(runner="playwright", affected="auto", affected_base="f" * 40), str(tmp_path))
    assert "not in the checkout" in why


@pytest.mark.parametrize("command", ["npx --yes bun@1.3.12 test", "bunx bun test", "./run-tests.sh"])
def test_a_launcher_that_is_not_bun_has_an_unknown_bun_version(tmp_path, monkeypatch, command):
    base = _pr_repo(tmp_path, {"src/a.ts": "export const a = 2\n"})
    monkeypatch.setattr(testrun, "bun_version", lambda cwd, launcher: pytest.fail("the launcher is not bun"))
    why = testrun.affected_fallback(inp(runner="bun", affected="auto", affected_base=base, command=command), str(tmp_path))
    assert "the Bun version is unknown" in why


@pytest.mark.parametrize(
    ("command", "launcher"), [("", "bun"), ("bun test", "bun"), ("/opt/bin/bun test", "/opt/bin/bun"), ("npx bun test", "")]
)
def test_bun_launcher(command, launcher):
    assert testrun.bun_launcher(command) == launcher


@pytest.mark.parametrize(
    ("runner", "args"),
    [
        ("bun", "--changed"),
        ("bun", "--bail --changed=origin/main"),
        ("vitest", "--changed=HEAD~1"),
        ("playwright", "--only-changed"),
        ("playwright", "--only-changed=origin/main"),
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "push", "merge_group"])
def test_affected_auto_rejects_a_changed_flag_in_args(monkeypatch, runner, args, event):
    for k, v in {"CIWF_RUNNER": runner, "CIWF_AFFECTED": "auto", "CIWF_ARGS": args, "CIWF_EVENT": event}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match="a second one in args"):
        testrun.read_inputs()


def test_affected_auto_rejects_a_changed_flag_in_the_command(monkeypatch):
    for k, v in {"CIWF_RUNNER": "bun", "CIWF_AFFECTED": "auto", "CIWF_COMMAND": "bun test --changed=origin/main"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match="a second one in command"):
        testrun.read_inputs()


@pytest.mark.parametrize(
    ("runner", "affected", "args"),
    [
        ("bun", "off", "--changed=origin/main"),
        ("bun", "auto", "--bail"),
        ("vitest", "auto", "--only-changed"),
        ("playwright", "auto", "--changed"),
        ("pytest", "auto", "--changed"),
    ],
)
def test_other_changed_flags_in_args_stay_allowed(monkeypatch, runner, affected, args):
    for k, v in {"CIWF_RUNNER": runner, "CIWF_AFFECTED": affected, "CIWF_ARGS": args}.items():
        monkeypatch.setenv(k, v)
    assert testrun.read_inputs().args == args


def _bun_supports_changed() -> bool:
    try:
        out = subprocess.run(["bun", "--version"], capture_output=True, text=True, check=False).stdout
    except OSError:
        return False
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", out.strip())
    return bool(match) and tuple(int(x) for x in match.groups()) >= testrun.BUN_CHANGED_SINCE


needs_bun = pytest.mark.skipif(not _bun_supports_changed(), reason="bun 1.3.13 or later is not on PATH")


def _bun_repo(root: Path, project: str, fixture: str) -> str:
    """A repository whose project (a directory of it) holds two modules and a test for each; b.test.ts also reads
    `fixture`, a repository-relative path, with fs and does not import it. Returns the base commit."""
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    web = root / project
    (web / "src").mkdir(parents=True)
    (web / "tests").mkdir()
    (root / fixture).parent.mkdir(parents=True, exist_ok=True)
    (root / fixture).write_text('{"v": 1}\n')
    to_fixture = os.path.relpath(root / fixture, web / "tests").replace(os.sep, "/")
    for name in ("a", "b"):
        (web / "src" / f"{name}.ts").write_text(f"export const {name} = 1\n")
        reads = (
            f'import {{ readFileSync }} from "node:fs"\nreadFileSync(new URL("{to_fixture}", import.meta.url), "utf8")\n'
            if name == "b"
            else ""
        )
        (web / "tests" / f"{name}.test.ts").write_text(
            f'import {{ test, expect }} from "bun:test"\n{reads}import {{ {name} }} from "../src/{name}"\n'
            f'test("{name}", () => expect({name}).toBeGreaterThan(0))\n'
        )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _bun_files_run(root: Path, scratch: Path, monkeypatch, base: str, project: str) -> set[str]:
    """run() for bun on a pull request against `base`, with the real bun: the test files in its JUnit report."""
    out = scratch / "out"
    for k, v in {
        "CIWF_RUNNER": "bun",
        "CIWF_AFFECTED": "auto",
        "CIWF_AFFECTED_BASE": base,
        "CIWF_EVENT": "pull_request",
        "CIWF_WORKDIR": project,
        "GITHUB_WORKSPACE": str(root),
        "RUNNER_TEMP": str(scratch / "tmp"),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(scratch / "summary.md"),
    }.items():
        monkeypatch.setenv(k, v)
    assert testrun.run() == 0
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    report = ET.parse(outputs["junit-path"]).getroot()
    return {suite.get("file", "") for suite in report.iter("testsuite") if int(suite.get("tests", "0")) > 0}


def _commit_pr(root: Path, changed: dict[str, str]) -> None:
    for path, text in changed.items():
        (root / path).write_text(text)
    _git(root, "commit", "-q", "-a", "-m", "topic")


@needs_bun
@pytest.mark.parametrize(
    ("changed", "ran"),
    [
        ("src/a.ts", {"tests/a.test.ts"}),
        ("src/b.ts", {"tests/b.test.ts"}),
        ("tests/fixtures/data.json", {"tests/a.test.ts", "tests/b.test.ts"}),
    ],
)
def test_real_bun_runs_the_tests_a_pull_request_affects(tmp_path, monkeypatch, changed, ran):
    root, scratch = tmp_path / "repo", tmp_path / "scratch"
    root.mkdir()
    base = _bun_repo(root, ".", "tests/fixtures/data.json")
    text = f"export const {Path(changed).stem} = 2\n" if changed.endswith(".ts") else '{"v": 2}\n'
    _commit_pr(root, {changed: text})
    assert _bun_files_run(root, scratch, monkeypatch, base, ".") == ran


@needs_bun
def test_real_bun_runs_every_test_for_a_fixture_outside_the_working_directory(tmp_path, monkeypatch):
    root, scratch = tmp_path / "repo", tmp_path / "scratch"
    root.mkdir()
    base = _bun_repo(root, "packages/web", "fixtures/shared.json")
    _git(root, "config", "diff.relative", "true")
    _commit_pr(root, {"fixtures/shared.json": '{"v": 2}\n'})
    assert _bun_files_run(root, scratch, monkeypatch, base, "packages/web") == {"tests/a.test.ts", "tests/b.test.ts"}


def test_test_yml_fails_fast_in_the_merge_queue_by_default_and_reads_the_callers_list():
    """The leg strategy reads only the input, so a caller's explicit '[]' runs every leg."""
    workflow = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/test.yml").read_text(encoding="utf-8"))
    declared = workflow[True]["workflow_call"]["inputs"]["fail-fast-events"]["default"]
    (strategy,) = [j["strategy"] for j in workflow["jobs"].values() if "fail-fast" in j.get("strategy", {})]
    assert json.loads(declared) == ["merge_group"]
    assert strategy["fail-fast"] == "${{ contains(fromJSON(inputs.fail-fast-events), github.event_name) }}"
