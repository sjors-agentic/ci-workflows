import json
import re
from pathlib import Path

import pytest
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
        inp(runner="custom", command="just test {k} {n}", shard=(2, 5), junit_path="out.xml"), str(tmp_path)
    )[0]
    assert step.argv == ["bash", "-c", "just test 2 5"] and step.junit.endswith("out.xml")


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
        ("pytest", "exclude", ["-m", "not quarantine"]),
        ("pytest", "only", ["-m", "quarantine"]),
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


def test_affected_flags_pass_the_base_and_allow_an_empty_selection():
    assert testrun.affected_flags("vitest", "abc1234") == ["--changed=abc1234", "--passWithNoTests"]
    assert testrun.affected_flags("playwright", "abc1234") == ["--only-changed=abc1234", "--pass-with-no-tests"]
    assert testrun.affected_flags("pytest", "abc1234") == []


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
    assert ["-m", "not quarantine"] == argv[argv.index("-m") : argv.index("-m") + 2]


def test_pytest_defaults_add_no_new_flag_but_durations(tmp_path: Path):
    argv = testrun.plan_pytest(inp(runner="pytest"), str(tmp_path), str(tmp_path), has_split=False)[0].argv
    assert [a for a in argv if a.startswith("--junitxml")] and "--durations=20" in argv
    assert not {"-n", "-m", "--reruns"} & set(argv)


def test_pytest_xdist_keeps_coverage_and_pytest_split(tmp_path: Path):
    argv = testrun.plan_pytest(
        inp(runner="pytest", shard=(2, 3), xdist="auto", coverage="lcov"), str(tmp_path), str(tmp_path), has_split=True
    )[0].argv
    assert "--cov" in argv and "-n" in argv and argv[-4:] == ["--splits", "3", "--group", "2"]


def test_pytest_refuses_args_that_clash_with_xdist_and_quarantine(tmp_path: Path):
    with pytest.raises(CiwfError, match="xdist sets -n"):
        testrun.plan_pytest(inp(runner="pytest", xdist="auto", args="-n 4"), str(tmp_path), str(tmp_path), has_split=False)
    with pytest.raises(CiwfError, match="remove -m"):
        testrun.plan_pytest(
            inp(runner="pytest", quarantine="only", args="-m slow"), str(tmp_path), str(tmp_path), has_split=False
        )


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


def test_vitest_and_playwright_write_a_json_report_only_to_find_retried_tests(tmp_path: Path):
    vitest = testrun.plan_vitest(
        inp(runner="vitest", flaky="report", affected="auto", affected_base=BASE), str(tmp_path), str(tmp_path)
    )[0]
    assert vitest.flaky_json and "--reporter=json" in vitest.argv and f"--changed={BASE}" in vitest.argv
    assert not testrun.plan_vitest(inp(runner="vitest"), str(tmp_path), str(tmp_path))[0].flaky_json
    pw = testrun.plan_playwright(inp(runner="playwright", flaky="fail"), str(tmp_path), str(tmp_path))[0]
    assert "--reporter=line,junit,json" in pw.argv and "PLAYWRIGHT_JSON_OUTPUT_FILE" in pw.env


def test_empty_selection_is_allowed_for_changed_only_and_quarantine_only_runs():
    assert testrun.empty_run_allowed(inp(runner="vitest", affected="auto"))
    assert testrun.empty_run_allowed(inp(runner="pytest", quarantine="only"))
    assert not testrun.empty_run_allowed(inp(runner="pytest", quarantine="exclude"))
    assert not testrun.empty_run_allowed(inp(runner="nextest", quarantine="only"))  # no quarantine-file: not active


NEXTEST_JUNIT = """<testsuites><testsuite name="proj">
<testcase name="a::ok" classname="proj" time="0.5"/>
<testcase name="a::flaky" classname="proj" time="2.5"><flakyFailure message="x"/></testcase>
<testcase name="a::bad" classname="proj" time="1.5"><failure message="x"/><rerunFailure message="x"/></testcase>
</testsuite></testsuites>"""

PYTEST_JUNIT = """<testsuites><testsuite name="pytest">
<testcase classname="t" name="test_ok" time="0.1"/>
<testcase classname="t" name="test_flaky" time="0.2"/>
<testcase classname="t" name="test_flaky" time="0.3"/>
<testcase classname="t" name="test_bad" time="0.1"/>
<testcase classname="t" name="test_bad" time="0.1"><failure message="x"/></testcase>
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
    assert (res.tests, res.failures, res.failed_names) == (3, 1, ["t.test_bad"])
    assert res.retried == ["t.test_flaky", "t.test_bad"]
    assert testrun.read_junit(str(p)).tests == 5  # without retries, repeated ids are separate tests


def test_slowest_skips_zero_times_and_breaks_ties_by_name():
    times = [("b", 1.0), ("a", 1.0), ("z", 0.0), ("c", 3.0)]
    assert testrun.slowest(times, 3) == [("c", 3.0), ("a", 1.0), ("b", 1.0)]


def test_flaky_from_playwright_json_reads_nested_suites():
    report = {
        "suites": [
            {
                "suites": [
                    {
                        "specs": [
                            {"file": "a.spec.ts", "title": "fine", "tests": [{"status": "expected"}]},
                            {"file": "a.spec.ts", "title": "shaky", "tests": [{"status": "flaky"}]},
                        ]
                    }
                ]
            }
        ]
    }
    assert testrun.flaky_from_playwright_json(json.dumps(report)) == ["a.spec.ts.shaky"]


def test_flaky_from_vitest_json_is_a_pass_with_failure_messages():
    report = {
        "testResults": [
            {
                "name": "/w/v.test.js",
                "assertionResults": [
                    {"fullName": "fine", "status": "passed", "failureMessages": []},
                    {"fullName": "shaky", "status": "passed", "failureMessages": ["boom"]},
                    {"fullName": "broken", "status": "failed", "failureMessages": ["boom"]},
                ],
            }
        ]
    }
    assert testrun.flaky_from_vitest_json(json.dumps(report)) == ["v.test.js.shaky"]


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
    assert testrun.parse_pytest_list(
        "tests/t.py::test_q\ntests/t.py::test_r[1]\n\n2/9 tests collected (7 deselected) in 0.01s\n"
    ) == [
        "tests/t.py::test_q",
        "tests/t.py::test_r[1]",
    ]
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
