import json
import math
import os
import subprocess

import pytest
from ciwf import bench
from ciwf.gha import CiwfError


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if isinstance(text, str) else json.dumps(text))
    return path


def inputs(**over):
    base = {
        "runner": "criterion",
        "command": "",
        "compare": "base",
        "threshold": "10",
        "gate": "false",
        "root": ".",
        "cache": "true",
        "base_cargo_lock": "",
        "event": "pull_request",
        "pr_base": "a" * 40,
        "merge_group_base": "",
        "push_before": "",
        "pytest_benchmark_version": "5.3.1",
    }
    return {**base, **over}


# --- plan -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("runner", ["criterion", "pytest-benchmark", "go", "vitest", "hyperfine"])
def test_gate_is_refused_for_wall_time_runners(runner):
    with pytest.raises(CiwfError, match="not allowed"):
        bench.plan(inputs(runner=runner, gate="true", command="x"))


@pytest.mark.parametrize("threshold", ["4.9", "0", "-5", "nan", "ten"])
def test_a_gate_needs_a_threshold_of_at_least_five(threshold):
    with pytest.raises(CiwfError):
        bench.plan(inputs(runner="gungraun", gate="true", threshold=threshold))


def test_a_report_only_run_may_use_a_low_threshold():
    assert bench.plan(inputs(threshold="1"))["command"] == "cargo bench"


def test_codspeed_is_not_a_runner_of_this_script():
    """CodSpeed has its own workflow, codspeed.yml; it is not a runner of bench.yml."""
    with pytest.raises(CiwfError, match="runner must be one of"):
        bench.plan(inputs(runner="codspeed", command="cargo codspeed run"))


def test_hyperfine_has_no_default_command():
    with pytest.raises(CiwfError, match="set `command`"):
        bench.plan(inputs(runner="hyperfine"))


def test_the_default_pytest_benchmark_command_pins_the_plugin():
    assert '"pytest-benchmark==5.3.1"' in bench.plan(inputs(runner="pytest-benchmark"))["command"]


def test_a_command_overrides_the_default():
    assert bench.plan(inputs(command="cargo bench --bench parse"))["command"] == "cargo bench --bench parse"


def test_the_first_push_of_a_branch_plans_a_head_only_run():
    out = bench.plan(inputs(event="push", push_before=bench.ZERO_SHA))
    assert out["base-sha"] == ""


def test_a_first_push_compares_nothing_and_is_not_an_error(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, None, ok(gating_a=1), CIWF_GATE="true")
    assert (rc, out["verdict"], out["saveable"]) == (0, "empty", "true")


@pytest.mark.parametrize(
    ("event", "expected"),
    [("pull_request", "p"), ("merge_group", "m"), ("push", "b"), ("schedule", ""), ("push", "")],
)
def test_base_sha_per_event(event, expected):
    got = bench.base_sha(event, "p", "m", "b" if expected else bench.ZERO_SHA)
    assert got == (expected if event != "schedule" else "")


def test_compare_base_needs_a_base_commit():
    with pytest.raises(CiwfError, match="compare: baseline"):
        bench.plan(inputs(event="schedule"))


def test_compare_baseline_needs_the_cache():
    with pytest.raises(CiwfError, match="cache: true"):
        bench.plan(inputs(event="schedule", compare="baseline", cache="false"))


def test_compare_baseline_plans_without_a_base_commit():
    assert "base-sha" not in bench.plan(inputs(event="schedule", compare="baseline"))


def test_baseline_ids_tell_apart_roots_that_share_a_slug():
    a = bench.plan(inputs(root="a/b"))["baseline-id"]
    b = bench.plan(inputs(root="a-b"))["baseline-id"]
    assert a != b and a.startswith("criterion-a-b-") and b.startswith("criterion-a-b-")


def test_two_calls_with_identical_inputs_share_a_baseline_but_not_an_artifact_name():
    one, two = bench.plan(inputs()), bench.plan(inputs())
    assert one["baseline-id"] == two["baseline-id"]
    assert one["artifact-id"] != two["artifact-id"]


def test_two_calls_with_different_commands_get_different_baselines():
    one = bench.plan(inputs(command="cargo bench --bench a"))
    two = bench.plan(inputs(command="cargo bench --bench b"))
    assert one["baseline-id"] != two["baseline-id"]


def test_gungraun_runner_version_comes_from_cargo_lock(tmp_path):
    write(tmp_path / "Cargo.lock", 'version = 4\n\n[[package]]\nname = "gungraun"\nversion = "0.20.1"\n')
    assert bench.plan(inputs(runner="gungraun", root=str(tmp_path)))["gungraun-version"] == "0.20.1"


def test_gungraun_runner_follows_each_commits_lockfile(tmp_path):
    write(tmp_path / "Cargo.lock", '[[package]]\nname = "gungraun"\nversion = "0.21.0"\n')
    base_lock = '[[package]]\nname = "gungraun"\nversion = "0.20.1"\n'
    out = bench.plan(inputs(runner="gungraun", root=str(tmp_path), base_cargo_lock=base_lock))
    assert (out["gungraun-version"], out["base-gungraun-version"]) == ("0.21.0", "0.20.1")


def test_a_base_without_gungraun_has_no_runner_version(tmp_path):
    write(tmp_path / "Cargo.lock", '[[package]]\nname = "gungraun"\nversion = "0.21.0"\n')
    out = bench.plan(
        inputs(runner="gungraun", root=str(tmp_path), base_cargo_lock='[[package]]\nname = "serde"\nversion = "1.0.0"\n')
    )
    assert out["base-gungraun-version"] == ""


def test_the_base_lockfile_is_read_from_the_base_commit(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    write(tmp_path / "sub" / "Cargo.lock", "old lock")
    git("add", ".")
    git("commit", "-qm", "base")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    write(tmp_path / "sub" / "Cargo.lock", "new lock")
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert bench.base_cargo_lock(sha, "sub") == "old lock"
        assert bench.base_cargo_lock("f" * 40, "sub") == ""
    finally:
        os.chdir(cwd)


def test_gungraun_needs_to_be_locked(tmp_path):
    with pytest.raises(CiwfError, match="Cargo.lock"):
        bench.plan(inputs(runner="gungraun", root=str(tmp_path)))


# --- tool output ----------------------------------------------------------------------------------


def test_criterion_reads_the_median_and_the_full_id(tmp_path):
    new = tmp_path / "criterion" / "group" / "fn" / "new"
    write(new / "estimates.json", {"mean": {"point_estimate": 9.0}, "median": {"point_estimate": 120.5}})
    write(new / "benchmark.json", {"full_id": "group/fn"})
    assert bench.parse_criterion(tmp_path) == {"group/fn": {"value": 120.5, "unit": "ns"}}


def gungraun_summary(version="7", ir=687, id=None, tool="Callgrind"):
    summary = {
        "version": version,
        "module_path": "bench::group::parse",
        "profiles": [{"tool": tool, "data": {"total": {"metrics": {"Ir": {"values": {"new": ir}}}, "regressions": []}}}],
    }
    if id:
        summary["id"] = id
    return summary


def test_gungraun_reads_total_instructions_per_benchmark_id(tmp_path):
    write(tmp_path / "gungraun" / "p" / "a" / "summary.json", gungraun_summary(ir=100, id="short"))
    write(tmp_path / "gungraun" / "p" / "b" / "summary.json", gungraun_summary(ir=200))
    assert bench.parse_gungraun(tmp_path) == {
        "bench::group::parse.short": {"value": 100.0, "unit": "Ir"},
        "bench::group::parse": {"value": 200.0, "unit": "Ir"},
    }


def test_gungraun_reports_an_unsupported_schema_version_as_unreadable(tmp_path):
    write(tmp_path / "gungraun" / "p" / "summary.json", gungraun_summary(version="6"))
    unreadable = []
    assert bench.parse_gungraun(tmp_path, unreadable) == {}
    assert len(unreadable) == 1 and "schema v6" in unreadable[0]


def test_gungraun_summary_without_profiles_is_unreadable(tmp_path):
    summary = gungraun_summary()
    del summary["profiles"]
    write(tmp_path / "gungraun" / "p" / "summary.json", summary)
    unreadable = []
    assert bench.parse_gungraun(tmp_path, unreadable) == {}
    assert len(unreadable) == 1 and "profiles" in unreadable[0]


@pytest.mark.parametrize("ir", ["many", None, True, float("nan")])
def test_gungraun_malformed_instruction_count_is_unreadable(tmp_path, ir):
    write(tmp_path / "target" / "gungraun" / "p" / "summary.json", gungraun_summary(ir=ir))
    benchmarks, unreadable = bench.collect("gungraun", tmp_path, tmp_path / "out")
    assert benchmarks == {} and len(unreadable) == 1 and "Ir" in unreadable[0]


def test_gungraun_skips_a_profile_that_does_not_count_instructions(tmp_path):
    summary = gungraun_summary(ir=5)
    summary["profiles"].insert(0, {"tool": "DHAT", "data": {"total": {"metrics": {"TotalBytes": {}}}}})
    write(tmp_path / "gungraun" / "p" / "summary.json", summary)
    unreadable = []
    assert bench.parse_gungraun(tmp_path, unreadable) == {"bench::group::parse": {"value": 5.0, "unit": "Ir"}}
    assert unreadable == []


@pytest.mark.parametrize(
    "profile", [{"tool": "Callgrind"}, {"tool": "Callgrind", "data": {"total": {}}}, {"tool": "Callgrind", "data": []}]
)
def test_gungraun_profile_without_total_metrics_is_unreadable(tmp_path, profile):
    """The v7 schema requires data.total.metrics: a profile without it must not pass for one that counts no instructions."""
    summary = gungraun_summary()
    summary["profiles"] = [profile]
    write(tmp_path / "target" / "gungraun" / "p" / "summary.json", summary)
    benchmarks, unreadable = bench.collect("gungraun", tmp_path, tmp_path / "out")
    assert benchmarks == {} and len(unreadable) == 1 and "data.total.metrics" in unreadable[0]


def test_gungraun_malformed_profile_after_a_good_one_is_unreadable(tmp_path):
    summary = gungraun_summary(ir=5)
    summary["profiles"].append({"tool": "Callgrind"})
    write(tmp_path / "target" / "gungraun" / "p" / "summary.json", summary)
    benchmarks, unreadable = bench.collect("gungraun", tmp_path, tmp_path / "out")
    assert benchmarks == {} and len(unreadable) == 1 and "data.total.metrics" in unreadable[0]


@pytest.mark.parametrize(
    "late, expected",
    [
        ({"tool": "Callgrind", "data": {"total": {"metrics": 42}}}, "not an object"),
        ({"tool": "Callgrind", "data": {"total": {"metrics": {"Ir": {"values": {"new": 10**400}}}}}}, "Ir"),
    ],
)
def test_gungraun_later_bad_profile_after_a_good_one_is_unreadable(tmp_path, late, expected):
    summary = gungraun_summary(ir=5)
    summary["profiles"].append(late)
    write(tmp_path / "target" / "gungraun" / "p" / "summary.json", summary)
    benchmarks, unreadable = bench.collect("gungraun", tmp_path, tmp_path / "out")
    assert benchmarks == {} and len(unreadable) == 1 and expected in unreadable[0]


def test_criterion_malformed_median_is_unreadable(tmp_path):
    write(tmp_path / "target" / "criterion" / "g" / "new" / "estimates.json", {"median": {"point_estimate": "fast"}})
    benchmarks, unreadable = bench.collect("criterion", tmp_path, tmp_path / "out")
    assert benchmarks == {} and len(unreadable) == 1


def test_a_malformed_json_result_is_unreadable_not_a_crash(tmp_path):
    out = tmp_path / "out"
    write(out / "pytest-benchmark.json", {"benchmarks": [{"fullname": "t", "stats": {"median": "slow"}}]})
    benchmarks, unreadable = bench.collect("pytest-benchmark", tmp_path, out)
    assert benchmarks == {} and len(unreadable) == 1


def test_a_run_with_no_result_files_has_nothing_unreadable(tmp_path):
    assert bench.collect("gungraun", tmp_path, tmp_path / "out") == ({}, [])


def test_collect_reports_a_broken_json_file(tmp_path):
    out = tmp_path / "out"
    write(out / "hyperfine.json", "{not json")
    benchmarks, unreadable = bench.collect("hyperfine", tmp_path, out)
    assert benchmarks == {} and len(unreadable) == 1


def test_pytest_benchmark_seconds_become_nanoseconds():
    data = {"benchmarks": [{"fullname": "tests/b.py::test_sort", "stats": {"median": 0.0002, "mean": 1}}]}
    assert bench.parse_pytest_benchmark(data) == {"tests/b.py::test_sort": {"value": pytest.approx(200000), "unit": "ns"}}


def test_hyperfine_prefers_the_command_name():
    data = {"results": [{"command": "tool --x", "median": 0.5}, {"command": "tool --y", "name": "why", "median": 1.0}]}
    assert bench.parse_hyperfine(data) == {
        "tool --x": {"value": pytest.approx(5e8), "unit": "ns"},
        "why": {"value": pytest.approx(1e9), "unit": "ns"},
    }


GO_OUTPUT = """goos: linux
goarch: amd64
pkg: example.com/m/parse
cpu: Some CPU
BenchmarkParse-8   	  500000	      2100 ns/op	     128 B/op	       2 allocs/op
BenchmarkParse-8   	  500000	      2000 ns/op	     128 B/op	       2 allocs/op
BenchmarkParse-8   	  500000	      9000 ns/op	     128 B/op	       2 allocs/op
BenchmarkSub/small-8 	 1000000	      12.5 ns/op
PASS
pkg: example.com/m/other
BenchmarkParse-8   	  100	      7 ns/op
"""


def test_go_takes_the_median_of_repeated_lines_per_package():
    assert bench.parse_go(GO_OUTPUT) == {
        "example.com/m/parse.BenchmarkParse": {"value": 2100.0, "unit": "ns"},
        "example.com/m/parse.BenchmarkSub/small": {"value": 12.5, "unit": "ns"},
        "example.com/m/other.BenchmarkParse": {"value": 7.0, "unit": "ns"},
    }


def vitest_file(path, *tasks, test="sorting"):
    return {
        "name": str(path),
        "assertionResults": [{"fullName": test, "benchmarks": [{"name": "sort", "tasks": list(tasks)}]}],
    }


def test_vitest_reads_each_task_latency_in_milliseconds(tmp_path):
    """The reporter shape: assertionResults[].benchmarks[].tasks[].latency."""
    data = {
        "testResults": [
            vitest_file(
                tmp_path / "src" / "sort.bench.ts",
                {"name": "native", "latency": {"p50": 0.002, "mean": 0.5}},
                {"name": "custom", "latency": {"mean": 0.004}},
                {"name": "stored", "fromStore": True, "latency": {"p50": 9}},
            )
        ]
    }
    assert bench.parse_vitest(data, tmp_path) == {
        "src/sort.bench.ts > sorting > sort > native": {"value": pytest.approx(2000), "unit": "ns"},
        "src/sort.bench.ts > sorting > sort > custom": {"value": pytest.approx(4000), "unit": "ns"},
    }


def test_vitest_tells_apart_same_named_tasks_in_different_files(tmp_path):
    task = {"name": "native", "latency": {"p50": 1}}
    data = {"testResults": [vitest_file(tmp_path / "a.bench.ts", task), vitest_file(tmp_path / "b.bench.ts", task)]}
    assert len(bench.parse_vitest(data, tmp_path)) == 2


def test_vitest_names_do_not_depend_on_the_worktree(tmp_path):
    task = {"name": "native", "latency": {"p50": 1}}
    names = [
        set(bench.parse_vitest({"testResults": [vitest_file(tree / "src" / "a.bench.ts", task)]}, tree))
        for tree in (tmp_path / "head", tmp_path / "base" / "pkg")
    ]
    assert names[0] == names[1]


# --- comparison and gate --------------------------------------------------------------------------


def side(**values):
    return {name: bench.metric(v, "Ir") for name, v in values.items()}


@pytest.mark.parametrize(
    ("name", "gating"),
    [
        ("bench::gating_parse::run", True),
        ("bench::group::gating_run.short", True),
        ("gating/parse", True),
        ("bench::group::parse", False),
        ("bench::navigating::run", False),
    ],
)
def test_gating_is_a_name_segment_prefix(name, gating):
    assert bench.is_gating(name) is gating


def test_change_is_percent_of_base_and_threshold_is_inclusive():
    rows = bench.compare_rows(side(a=100, b=100, c=100, z=0), side(a=110, b=109, c=50, z=5), 10)
    by = {r["name"]: r for r in rows}
    assert by["a"]["regression"] and not by["b"]["regression"]
    assert by["c"]["improvement"] and by["c"]["pct"] == -50
    assert math.isinf(by["z"]["pct"]) and by["z"]["regression"]


def test_only_benchmarks_in_both_runs_are_compared():
    result = bench.evaluate(side(a=1, old=1), side(a=1, fresh=1), 10, False)
    assert [r["name"] for r in result["rows"]] == ["a"]
    assert (result["new"], result["removed"]) == (["fresh"], ["old"])


def test_report_only_never_trips_the_gate():
    result = bench.evaluate(side(gating_a=100), side(gating_a=200), 10, False)
    assert result["verdict"] == "fail"
    assert not result["gate_failed"]


def test_the_gate_trips_on_a_gating_regression_only():
    base, head = side(gating_a=100, other=100), side(gating_a=104, other=300)
    assert not bench.evaluate(base, head, 5, True)["gate_failed"]
    head = side(gating_a=106, other=100)
    assert bench.evaluate(base, head, 5, True)["gate_failed"]


def test_verdicts():
    assert bench.evaluate(side(a=1), side(a=1), 10, False)["verdict"] == "pass"
    assert bench.evaluate(None, side(a=1), 10, False)["verdict"] == "empty"
    assert bench.evaluate(side(a=1), side(), 10, False)["verdict"] == "empty"
    assert bench.evaluate(side(a=1), None, 10, False)["verdict"] == "error"


def test_the_summary_lists_regressions_first():
    result = bench.evaluate(side(a=100, b=100), side(a=90, b=150), 10, False)
    lines = bench.render_summary(result, "gungraun", 10, False).splitlines()
    rows = [line for line in lines if line.startswith("| `")]
    assert rows[0].startswith("| `b`") and "regression" in rows[0]
    assert "improvement" in rows[1]


# --- compare command ------------------------------------------------------------------------------


def run_compare(tmp_path, monkeypatch, base, head, **env):
    results = tmp_path / "results"
    for name, payload in (("base", base), ("head", head)):
        if payload is not None:
            write(results / f"{name}.json", payload)
    out = tmp_path / "out"
    for k, v in {
        "CIWF_RUNNER": "gungraun",
        "CIWF_THRESHOLD": "10",
        "CIWF_GATE": "false",
        "CIWF_RESULTS": str(results),
        "GITHUB_OUTPUT": str(out),
        **env,
    }.items():
        monkeypatch.setenv(k, v)
    rc = bench.cmd_compare()
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    return rc, outputs


def ok(**values):
    return {"rc": 0, "benchmarks": side(**values)}


def test_compare_outputs_the_regressions_as_json(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, ok(gating_a=100, b=100), ok(gating_a=150, b=100))
    assert rc == 0 and out["verdict"] == "fail"
    assert [r["name"] for r in json.loads(out["regressions"])] == ["gating_a"]


def test_compare_fails_only_when_the_gate_trips(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, ok(gating_a=100), ok(gating_a=150), CIWF_GATE="true")
    assert rc == 1 and out["verdict"] == "fail"


def test_a_failed_head_command_is_an_error_that_fails_only_a_gate(tmp_path, monkeypatch):
    head = {"rc": 101, "benchmarks": {}}
    rc, out = run_compare(tmp_path, monkeypatch, ok(a=1), head)
    assert (rc, out["verdict"]) == (0, "error")
    rc, out = run_compare(tmp_path / "gate", monkeypatch, ok(a=1), head, CIWF_GATE="true")
    assert (rc, out["verdict"]) == (1, "error")


def test_a_missing_baseline_compares_nothing(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, None, ok(a=1), CIWF_GATE="true")
    assert (rc, out["verdict"], out["regressions"]) == (0, "empty", "[]")


def test_unreadable_head_results_are_an_error_that_fails_the_gate(tmp_path, monkeypatch):
    """A valid marked baseline must not let a head whose results cannot be read pass as `empty`."""
    head = {"rc": 0, "benchmarks": {}, "unreadable": ["summary.json is summary schema v8; this block reads v7"]}
    rc, out = run_compare(tmp_path, monkeypatch, ok(gating_a=100), head)
    assert (rc, out["verdict"], out["saveable"]) == (0, "error", "false")
    rc, out = run_compare(tmp_path / "gate", monkeypatch, ok(gating_a=100), head, CIWF_GATE="true")
    assert (rc, out["verdict"]) == (1, "error")


def test_a_head_that_measured_nothing_is_not_saved_as_the_baseline(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, ok(a=1), {"rc": 0, "benchmarks": {}, "unreadable": []})
    assert (rc, out["verdict"], out["saveable"]) == (0, "empty", "false")


def test_a_skipped_tool_saves_no_baseline(tmp_path, monkeypatch):
    _, out = run_compare(tmp_path, monkeypatch, None, None, CIWF_SKIPPED="true")
    assert out["saveable"] == "false"


def test_a_measured_head_is_saveable_even_when_it_regressed(tmp_path, monkeypatch):
    _, out = run_compare(tmp_path, monkeypatch, ok(a=100), ok(a=500))
    assert (out["verdict"], out["saveable"]) == ("fail", "true")


def test_a_failed_setup_step_is_noted_and_keeps_a_report_only_run_green(tmp_path, monkeypatch):
    rc, out = run_compare(
        tmp_path, monkeypatch, ok(a=1), None, CIWF_SETUP_FAILED="true", GITHUB_STEP_SUMMARY=str(tmp_path / "s.md")
    )
    assert (rc, out["verdict"]) == (0, "error")
    assert "setup step" in (tmp_path / "s.md").read_text()


def test_a_failed_setup_step_makes_a_measured_head_an_error_that_is_not_saved(tmp_path, monkeypatch):
    """The base never ran (empty) or an old tool still measured (pass): neither may stand."""
    rc, out = run_compare(tmp_path, monkeypatch, None, ok(gating_a=1), CIWF_SETUP_FAILED="true")
    assert (rc, out["verdict"], out["saveable"]) == (0, "error", "false")
    rc, out = run_compare(tmp_path / "same", monkeypatch, ok(gating_a=1), ok(gating_a=1), CIWF_SETUP_FAILED="true")
    assert (rc, out["verdict"], out["saveable"]) == (0, "error", "false")


def test_a_failed_setup_step_fails_a_gate(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, None, ok(gating_a=1), CIWF_SETUP_FAILED="true", CIWF_GATE="true")
    assert (rc, out["verdict"]) == (1, "error")


def test_clean_removes_only_the_selected_runners_output(tmp_path):
    for sub in ("criterion", "gungraun"):
        write(tmp_path / "target" / sub / "x.json", "{}")
    bench.clean("go", tmp_path, tmp_path / "out")
    assert (tmp_path / "target" / "criterion" / "x.json").exists() and (tmp_path / "target" / "gungraun" / "x.json").exists()
    bench.clean("criterion", tmp_path, tmp_path / "out")
    assert not (tmp_path / "target" / "criterion").exists() and (tmp_path / "target" / "gungraun" / "x.json").exists()


def test_a_relative_target_dir_is_resolved_in_each_workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_TARGET_DIR", "out/t")
    assert bench.target_dir(tmp_path / "head") == tmp_path / "head" / "out" / "t"
    assert bench.target_dir(tmp_path / "base") == tmp_path / "base" / "out" / "t"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "shared"))
    assert bench.target_dir(tmp_path / "base") == tmp_path / "shared"


def test_run_collects_go_output_and_survives_a_failing_command(tmp_path, monkeypatch):
    workdir, results = tmp_path / "w", tmp_path / "r"
    workdir.mkdir()
    results.mkdir()
    printf = "printf 'pkg: p\\nBenchmarkX-4 10 5 ns/op\\n'; exit 3"
    for k, v in {
        "CIWF_RUNNER": "go",
        "CIWF_LABEL": "head",
        "CIWF_WORKDIR": str(workdir),
        "CIWF_RESULTS": str(results),
        "CIWF_COMMAND": printf,
    }.items():
        monkeypatch.setenv(k, v)
    assert bench.cmd_run() == 0
    assert json.loads((results / "head.json").read_text()) == {
        "rc": 3,
        "benchmarks": {"p.BenchmarkX": {"value": 5.0, "unit": "ns"}},
        "unreadable": [],
    }


def test_a_regression_from_zero_is_null_not_infinity():
    rows = bench.compare_rows(side(z=0), side(z=5), 10)
    assert json.loads(bench.regression_json(rows))[0]["pct"] is None


def test_a_skipped_tool_is_empty_not_an_error(tmp_path, monkeypatch):
    rc, out = run_compare(tmp_path, monkeypatch, None, None, CIWF_SKIPPED="true", CIWF_GATE="true")
    assert (rc, out["verdict"]) == (0, "empty")


def test_hyperfine_2_reads_wall_time_even_when_another_metric_comes_first():
    data = {
        "schema_version": 2,
        "primary_metric": "memory_peak_resident",
        "results": [
            {
                "command": "tool",
                "summary": {"memory_peak_resident": {"median": 9e6}, "time_wall_clock": {"median": 0.25}},
            }
        ],
    }
    assert bench.parse_hyperfine(data) == {"tool": {"value": pytest.approx(2.5e8), "unit": "ns"}}


def test_hyperfine_2_without_wall_time_yields_no_benchmark():
    data = {"schema_version": 2, "results": [{"command": "tool", "summary": {"memory_peak_resident": {"median": 9e6}}}]}
    assert bench.parse_hyperfine(data) == {}
