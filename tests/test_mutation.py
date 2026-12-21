"""ciwf.mutation (mutation.yml): scoping, command building, result parsing, and the plan/prepare/run steps."""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import time
from pathlib import Path

import pytest
from ciwf import mutation
from ciwf.gha import CiwfError
from ciwf.mutation import Result, Survivor

CARGO_OUTCOMES = {
    "outcomes": [
        {"scenario": "Baseline", "summary": "Success"},
        {
            "scenario": {
                "Mutant": {
                    "name": "src/lib.rs:3:5: replace sub -> i32 with 0",
                    "file": "src/lib.rs",
                    "span": {"start": {"line": 3, "column": 5}, "end": {"line": 3, "column": 14}},
                    "replacement": "0",
                    "genre": "FnValue",
                }
            },
            "summary": "MissedMutant",
        },
        {"scenario": {"Mutant": {"name": "src/lib.rs:4:5: replace + with -", "file": "src/lib.rs"}}, "summary": "CaughtMutant"},
        {"scenario": {"Mutant": {"name": "src/lib.rs:5:5: replace * with /", "file": "src/lib.rs"}}, "summary": "Timeout"},
        {"scenario": {"Mutant": {"name": "src/lib.rs:6:5: replace f with ()", "file": "src/lib.rs"}}, "summary": "Unviable"},
        {"scenario": {"Mutant": {"name": "src/other.rs:1:1: replace g", "file": "src/other.rs"}}, "summary": "MissedMutant"},
    ]
}

STRYKER_REPORT = {
    "schemaVersion": "1.0",
    "files": {
        "src/n.js": {
            "mutants": [
                {
                    "mutatorName": "ArithmeticOperator",
                    "replacement": "a / b",
                    "status": "Survived",
                    "location": {"start": {"line": 1, "column": 36}},
                },
                {
                    "mutatorName": "BlockStatement",
                    "replacement": "{}",
                    "status": "Killed",
                    "location": {"start": {"line": 1, "column": 27}},
                },
                {
                    "mutatorName": "StringLiteral",
                    "replacement": '""',
                    "status": "NoCoverage",
                    "location": {"start": {"line": 4, "column": 1}},
                },
                {
                    "mutatorName": "X",
                    "replacement": "y",
                    "status": "CompileError",
                    "location": {"start": {"line": 5, "column": 1}},
                },
                {"mutatorName": "X", "replacement": "y", "status": "Ignored", "location": {"start": {"line": 6, "column": 1}}},
                {"mutatorName": "X", "replacement": "y", "status": "Timeout", "location": {"start": {"line": 7, "column": 1}}},
            ]
        },
        "src/m.js": {
            "mutants": [{"mutatorName": "X", "replacement": "y", "status": "Survived", "location": {"start": {"line": 2}}}]
        },
    },
}

MUTMUT_META = {
    "src/pkg/mod.py": {
        "exit_code_by_key": {
            "pkg.mod.x_add__mutmut_1": 1,
            "pkg.mod.x_sub__mutmut_1": 0,
            "pkg.mod.x_mul__mutmut_1": 33,
            "pkg.mod.x_div__mutmut_1": 36,
            "pkg.mod.x_pow__mutmut_1": 37,
            "pkg.mod.x_neg__mutmut_1": None,
            "pkg.mod.x_abs__mutmut_1": 34,
        },
        "source_span_by_key": {"pkg.mod.x_sub__mutmut_1": [5, 11, 5, 16], "pkg.mod.x_mul__mutmut_1": [8, 1, 8, 4]},
    },
    "src/pkg/__init__.py": {"exit_code_by_key": {}},
}


@pytest.mark.parametrize(
    ("mode", "event", "expected"),
    [
        ("auto", "pull_request", "pr"),
        ("auto", "schedule", "nightly"),
        ("pr", "push", "pr"),
        ("nightly", "workflow_dispatch", "nightly"),
    ],
)
def test_mode_follows_the_event_unless_forced(mode, event, expected):
    assert mutation.resolve_mode(mode, event) == expected


@pytest.mark.parametrize("mode", ["auto", "pr", "nightly"])
def test_a_merge_group_is_refused_in_every_mode(mode):
    with pytest.raises(CiwfError, match="merge_group"):
        mutation.resolve_mode(mode, "merge_group")


def test_auto_needs_a_pull_request_or_a_schedule():
    with pytest.raises(CiwfError, match="set mode"):
        mutation.resolve_mode("auto", "push")
    with pytest.raises(CiwfError, match="mode must be"):
        mutation.resolve_mode("weekly", "schedule")


def test_the_job_timeout_follows_the_mode():
    assert mutation.resolve_minutes(0, "pr") == 15
    assert mutation.resolve_minutes(0, "nightly") == 180
    assert mutation.resolve_minutes(40, "pr") == 40


def test_the_tool_gets_what_is_left_of_the_job_timeout_less_the_reserve():
    reserve = mutation.RESERVE_SECONDS
    assert mutation.tool_seconds(15, None, 1000.0) == 15 * 60 - reserve
    # six minutes went on checkout and setup before the tool starts
    assert mutation.tool_seconds(15, 1000.0, 1000.0 + 360) == 15 * 60 - 360 - reserve
    # a clock that reads before the start does not grant extra time
    assert mutation.tool_seconds(15, 1000.0, 900.0) == 15 * 60 - reserve
    # setup took the whole budget: too little to start the tool
    assert mutation.tool_seconds(15, 1000.0, 1000.0 + 15 * 60) < mutation.MIN_TOOL_SECONDS
    assert mutation.tool_seconds(1, None, 0.0) < mutation.MIN_TOOL_SECONDS
    assert mutation.time_boxed(["tool", "a b"], 600)[-2:] == ["tool", "a b"]
    assert mutation.time_boxed(["tool"], 600)[:3] == ["timeout", "--signal=INT", "--kill-after=60"]


def test_only_this_tools_sources_under_root_are_mutated():
    changed = [
        "ui/src/a.ts",
        "ui/src/a.test.ts",
        "ui/__tests__/b.ts",
        "ui/README.md",
        "api/src/c.ts",
        "ui/src/d.vue",
        "ui/src/a.ts",
    ]
    assert mutation.changed_sources(changed, "stryker", "ui") == ["src/a.ts", "src/d.vue"]
    assert mutation.changed_sources(
        ["src/a.py", "tests/test_a.py", "src/conftest.py", "src/b_test.py", "x.rs"], "mutmut", "."
    ) == ["src/a.py"]
    assert mutation.changed_sources(["src/lib.rs", "src/a.py"], "cargo-mutants", ".") == ["src/lib.rs"]


def command(tool, mode, files=(), *, package_json=None, uv_lock=False):
    return mutation.build_command(
        tool,
        mode,
        list(files),
        version="9.9.9",
        out_dir="/out",
        diff_path="/work/changes.diff",
        state_path="/work/state.json",
        package_json=package_json or {},
        uv_lock=uv_lock,
        config_path="/work/stryker.ciwf.json",
    )


def test_cargo_mutants_scopes_a_pr_to_the_diff_and_a_nightly_to_the_project():
    pr = command("cargo-mutants", "pr", ["src/lib.rs"])
    assert pr[:2] == ["cargo-mutants", "mutants"] and pr[pr.index("--in-diff") + 1] == "/work/changes.diff"
    assert pr[pr.index("--output") + 1] == "/out"
    nightly = command("cargo-mutants", "nightly")
    assert "--in-diff" not in nightly


def test_stryker_mutates_the_changed_files_in_a_pr_and_runs_incrementally_at_night():
    selected, skipped = mutation.select_files("stryker", ["src/a.ts", "src/[id].ts", "src/a,b.ts"])
    assert skipped == ["src/a,b.ts"]
    pr = command("stryker", "pr", selected)
    assert pr[pr.index("--mutate") + 1] == r"src/a.ts,src/\[id\].ts"
    assert pr[-1] == "/work/stryker.ciwf.json"  # the generated config, after the options
    assert "--incremental" not in pr
    nightly = command("stryker", "nightly")
    assert "--mutate" not in nightly
    assert nightly[nightly.index("--incrementalFile") + 1] == "/work/state.json" and "--incremental" in nightly


def test_stryker_plugins_the_project_lists_are_pinned_to_the_tool_version():
    pkg = {
        "devDependencies": {
            "@stryker-mutator/core": "^9.0.0",
            "@stryker-mutator/vitest-runner": "^9.0.0",
            "@stryker-mutator/api": "1",
            "vitest": "3",
        },
        "dependencies": {"@stryker-mutator/typescript-checker": "9"},
    }
    argv = command("stryker", "nightly", package_json=pkg)
    packages = [argv[i + 1] for i, a in enumerate(argv) if a == "--package"]
    assert packages == [
        "@stryker-mutator/core@9.9.9",
        "@stryker-mutator/typescript-checker@9.9.9",
        "@stryker-mutator/vitest-runner@9.9.9",
    ]


def test_mutmut_runs_the_pinned_version_with_name_globs_for_the_changed_modules():
    selected, skipped = mutation.select_files("mutmut", ["src/pkg/mod.py", "src/pkg/__init__.py", "src/pkg/a[1].py"])
    assert skipped == ["src/pkg/a[1].py"]
    pr = command("mutmut", "pr", selected, uv_lock=True)
    assert pr[:4] == ["uv", "run", "--frozen", "--with"] and "mutmut==9.9.9" in pr
    assert pr[pr.index("mutmut") + 1 :] == ["run", "pkg.mod.x_*", "pkg.mod.xǁ*", "pkg.x_*", "pkg.xǁ*"]
    nightly = command("mutmut", "nightly")
    assert nightly[-2:] == ["mutmut", "run"] and "--frozen" not in nightly


def test_a_package_init_selects_the_packages_own_mutants_and_not_its_submodules():
    names = ["pkg.x_top__mutmut_1", "pkg.xǁCǁm__mutmut_1", "pkg.mod.x_inner__mutmut_1", "other.pkg.x_f__mutmut_1"]
    globs = mutation.mutmut_globs(["src/pkg/__init__.py"])
    assert [n for n in names if any(fnmatch.fnmatchcase(n, g) for g in globs)] == names[:2]


def test_a_module_with_a_non_ascii_name_is_selected_and_an_unnameable_one_leaves_no_selector():
    assert mutation.select_files("mutmut", ["src/pkg/café.py"]) == (["src/pkg/café.py"], [])
    assert mutation.mutmut_globs(["src/pkg/café.py"]) == ["pkg.café.x_*", "pkg.café.xǁ*"]
    assert mutation.select_files("mutmut", ["src/pkg/a?.py"]) == ([], ["src/pkg/a?.py"])


def test_cargo_mutants_counts_caught_timeout_and_missed_and_lists_the_missed():
    res = mutation.parse_cargo_mutants(CARGO_OUTCOMES)
    assert (res.killed, res.timeout, res.survived) == (1, 1, 2)  # unviable and baseline are not mutants to score
    assert res.survivors[0] == Survivor("src/lib.rs", 3, "replace sub -> i32 with 0")
    scoped = mutation.parse_cargo_mutants(CARGO_OUTCOMES, only={"src/lib.rs"})
    assert scoped.survived == 1


def test_stryker_counts_no_coverage_as_survived_and_ignores_errors():
    res = mutation.parse_stryker(STRYKER_REPORT)
    assert (res.killed, res.timeout, res.survived) == (1, 1, 3)
    assert Survivor("src/n.js", 1, "ArithmeticOperator: a / b") in res.survivors
    assert any(s.text.endswith("(no test covers it)") and s.line == 4 for s in res.survivors)
    assert mutation.parse_stryker(STRYKER_REPORT, only={"src/n.js"}).survived == 2


def test_mutmut_maps_exit_codes_to_outcomes_and_leaves_unchecked_mutants_out():
    res = mutation.parse_mutmut(MUTMUT_META)
    assert (res.killed, res.timeout, res.survived) == (
        2,
        1,
        2,
    )  # killed: 1 and 37; no tests (33) survives; None and 34 count for nothing
    assert Survivor("src/pkg/mod.py", 5, "pkg.mod.x_sub__mutmut_1 (mutmut show pkg.mod.x_sub__mutmut_1)") in res.survivors
    assert mutation.parse_mutmut(MUTMUT_META, only={"src/other.py"}).total == 0


def test_mutmut_metas_are_read_for_the_sources_that_exist_now(tmp_path):
    mutants = tmp_path / "mutants"
    (mutants / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    for name in ("mod", "broken", "removed"):
        (mutants / "src" / "pkg" / f"{name}.py.meta").write_text(
            "{" if name == "broken" else json.dumps(MUTMUT_META["src/pkg/mod.py"]), encoding="utf-8"
        )
    for name in ("mod", "broken"):
        (tmp_path / "src" / "pkg" / f"{name}.py").write_text("", encoding="utf-8")
    # `removed.py` was deleted since the nightly that saved the restored mutants/ directory
    assert list(mutation.read_mutmut_metas(mutants, tmp_path)) == ["src/pkg/mod.py"]


def test_the_score_is_detected_over_detected_plus_survived():
    assert Result(killed=6, timeout=2, survived=2).score() == 80.0
    assert Result().score() is None


@pytest.mark.parametrize(
    ("res", "tool_ok", "gate", "expected"),
    [
        (Result(killed=1, survived=1), True, False, "pass"),  # report-only: a low score is not a failure
        (Result(killed=1, survived=1), True, True, "fail"),
        (Result(killed=9, survived=1), True, True, "pass"),
        (Result(), True, True, "empty"),
        (None, True, False, "error"),
        (Result(killed=9), False, False, "error"),
    ],
)
def test_verdict(res, tool_ok, gate, expected):
    assert mutation.verdict(res, tool_ok, gate, 80.0) == expected


def test_the_summary_lists_survivors_as_path_line_and_mutation_and_escapes_the_table():
    res = Result(
        killed=1, survived=2, survivors=[Survivor("src/a.rs", 7, "replace | with `x`"), Survivor("src/b.rs", None, "other")]
    )
    md = mutation.summary_markdown("cargo-mutants", "pr", res, "pass", ["a note"], "crates/core")
    assert "| `crates/core/src/a.rs:7` | `replace \\| with 'x'` |" in md
    assert "| `crates/core/src/b.rs` | `other` |" in md
    assert "33.3%" in md and "- a note" in md


@pytest.mark.parametrize(
    ("parse", "report"),
    [
        (mutation.parse_stryker, []),
        (mutation.parse_stryker, {}),
        (mutation.parse_stryker, {"files": []}),
        (mutation.parse_stryker, {"files": {"a.js": {}}}),
        (mutation.parse_stryker, {"files": {"a.js": {"mutants": [1]}}}),
        (mutation.parse_cargo_mutants, []),
        (mutation.parse_cargo_mutants, {}),
        (mutation.parse_cargo_mutants, {"outcomes": [1]}),
        (mutation.parse_mutmut, {"src/a.py": {"exit_code_by_key": []}}),
    ],
)
def test_a_report_of_the_wrong_shape_is_an_error_not_an_empty_result(parse, report):
    with pytest.raises(mutation.ResultError):
        parse(report)


def test_a_valid_report_without_mutants_is_empty_not_an_error():
    assert mutation.parse_stryker({"files": {}}).total == 0
    assert mutation.parse_cargo_mutants({"outcomes": []}).total == 0


def test_results_of_a_run_without_a_score_hold_zero_counts():
    empty = mutation.results_json("mutmut", "pr", "empty", None, False)
    assert empty == {
        "tool": "mutmut",
        "mode": "pr",
        "verdict": "empty",
        "score": None,
        "killed": 0,
        "timeout": 0,
        "survived": 0,
        "truncated": False,
        "survivors": [],
    }
    assert mutation.results_json("mutmut", "pr", "empty", Result(), False) == empty


def test_an_all_zero_base_means_the_previous_commit():
    assert mutation.base_ref("0" * 40) == "HEAD~1"
    assert mutation.base_ref("") == "HEAD~1"
    assert mutation.base_ref("abc123") == "abc123"


@pytest.mark.parametrize(("workspace", "path"), [(".", "crates/a/src/lib.rs"), ("crates", "a/src/lib.rs")])
def test_the_rust_diff_names_files_relative_to_the_cargo_workspace(git_repo, workspace, path):
    git_repo.write("crates/a/src/lib.rs", "pub fn f() -> i32 { 1 }\n")
    git_repo.write("crates/a/src/other.rs", "pub fn g() {}\n")
    git_repo.write("crates/b/src/lib.rs", "pub fn h() {}\n")
    git_repo.commit("base")
    for f in ("crates/a/src/lib.rs", "crates/a/src/other.rs", "crates/b/src/lib.rs"):
        git_repo.write(f, "pub fn f() -> i32 { 2 }\n")
    git_repo.commit("change")
    diff = git_repo.git(*mutation.diff_args("HEAD~1", "crates/a", ["src/lib.rs"], workspace))
    assert f"+++ b/{path}" in diff
    assert "other.rs" not in diff and "crates/b" not in diff and "b/b/" not in diff


def fake_bin(tmp_path, monkeypatch, **scripts: str) -> Path:
    """Executables on PATH: name -> a Python script body."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in scripts.items():
        exe = bin_dir / name
        exe.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


def test_the_workspace_is_the_one_cargo_locates(git_repo, monkeypatch, tmp_path):
    (git_repo.path / "crates" / "a").mkdir(parents=True)
    fake_bin(tmp_path, monkeypatch, cargo=f"print({str(git_repo.path / 'Cargo.toml')!r})")
    assert mutation.workspace_dir("crates/a") == "."
    fake_bin(tmp_path, monkeypatch, cargo=f"print({str(git_repo.path / 'crates' / 'Cargo.toml')!r})")
    assert mutation.workspace_dir("crates/a") == "crates"
    fake_bin(tmp_path, monkeypatch, cargo="import sys; sys.exit(1)")
    assert mutation.workspace_dir("crates/a") == "crates/a"


def test_the_state_key_names_the_root_and_the_tool_version(tmp_path):
    key = lambda root, version: mutation.tool_state("stryker", root, version, tmp_path)[1]
    assert (
        len({key("web", "10.2.0"), key("admin", "10.2.0"), key("web", "10.3.0"), key("a/b", "10.2.0"), key("a-b", "10.2.0")}) == 5
    )
    assert mutation.tool_state("cargo-mutants", ".", "27.1.0", tmp_path) == ("", "")


def test_stryker_runs_with_the_projects_json_config_and_an_explicit_report(tmp_path):
    (tmp_path / "stryker.config.json").write_text(
        json.dumps(
            {
                "testRunner": "vitest",
                "jsonReporter": {"fileName": "out/custom.json"},
                "thresholds": {"high": 90, "low": 80, "break": 90},
            }
        ),
        encoding="utf-8",
    )
    ext, content = mutation.stryker_config(tmp_path, "/work/report.json")
    config = json.loads(content)
    assert ext == "json" and config["testRunner"] == "vitest"
    assert config["jsonReporter"] == {"fileName": "/work/report.json"}
    assert config["thresholds"] == {"high": 90, "low": 80, "break": None}
    (tmp_path / "stryker.config.json").unlink()
    assert json.loads(mutation.stryker_config(tmp_path, "/work/report.json")[1])["thresholds"] == {"break": None}


def test_stryker_runs_with_the_projects_script_config_and_an_explicit_report(tmp_path):
    (tmp_path / "stryker.config.mjs").write_text("export default {};\n", encoding="utf-8")
    ext, content = mutation.stryker_config(tmp_path, "/work/report.json")
    assert ext == "mjs"
    assert f"import base from {json.dumps((tmp_path / 'stryker.config.mjs').resolve().as_uri())};" in content
    assert 'fileName: "/work/report.json"' in content and "break: null" in content


@pytest.fixture
def step_env(tmp_path, monkeypatch):
    out = tmp_path / "output"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    def outputs() -> dict[str, str]:
        return dict(
            line.split("=", 1)
            for line in out.read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.startswith("{")
        )

    return outputs


def set_env(monkeypatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_plan_resolves_the_mode_and_refuses_a_merge_group(step_env, monkeypatch):
    monkeypatch.setenv("CIWF_TOOL", "mutmut")
    monkeypatch.setenv("CIWF_EVENT", "schedule")
    assert mutation.cmd_plan() == 0
    assert step_env() == {"mode": "nightly", "minutes": "180"}
    monkeypatch.setenv("CIWF_EVENT", "merge_group")
    with pytest.raises(CiwfError, match="merge_group"):
        mutation.cmd_plan()


def test_min_score_is_validated_only_when_the_gate_uses_it(step_env, monkeypatch):
    set_env(monkeypatch, CIWF_TOOL="mutmut", CIWF_EVENT="schedule", CIWF_MIN_SCORE="101")
    assert mutation.cmd_plan() == 0
    monkeypatch.setenv("CIWF_GATE", "true")
    with pytest.raises(CiwfError, match="min-score"):
        mutation.cmd_plan()


def test_prepare_skips_a_pr_with_nothing_for_the_tool_and_reports_the_results_object(step_env, monkeypatch):
    set_env(
        monkeypatch,
        CIWF_MODE="pr",
        CIWF_TOOL="mutmut",
        CIWF_ROOT=".",
        CIWF_TOOL_VERSION="3.10.0",
        CIWF_CHANGED=json.dumps(["README.md", "tests/test_a.py"]),
    )
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"], out["survived"], out["score"]) == ("true", "empty", "0", "")
    assert json.loads(out["results"]) == mutation.results_json("mutmut", "pr", "empty", None, False)


def test_a_pr_that_changes_only_modules_mutmut_cannot_name_runs_nothing_instead_of_the_whole_project(step_env, monkeypatch):
    set_env(
        monkeypatch,
        CIWF_MODE="pr",
        CIWF_TOOL="mutmut",
        CIWF_ROOT=".",
        CIWF_TOOL_VERSION="3.10.0",
        CIWF_CHANGED=json.dumps(["src/pkg/a[1].py"]),
    )
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"]) == ("true", "empty")
    assert not (mutation.work_dir() / "plan.json").exists()


def test_prepare_turns_a_failed_changed_files_step_into_an_error_result(step_env, monkeypatch):
    set_env(monkeypatch, CIWF_MODE="pr", CIWF_TOOL="mutmut", CIWF_ROOT=".", CIWF_CHANGED_OUTCOME="failure")
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"]) == ("true", "error")
    monkeypatch.setenv("CIWF_VERDICT", "error")
    assert mutation.cmd_gate() == 0
    set_env(monkeypatch, CIWF_GATE="true")
    with pytest.raises(CiwfError, match="mutation gate"):
        mutation.cmd_gate()


def test_prepare_diffs_a_new_branch_push_against_the_previous_commit(git_repo, step_env, monkeypatch):
    set_env(
        monkeypatch,
        CIWF_MODE="pr",
        CIWF_TOOL="cargo-mutants",
        CIWF_ROOT=".",
        CIWF_TOOL_VERSION="27.1.0",
        CIWF_BASE_SHA="0" * 40,
        CIWF_CHANGED=json.dumps(["src/lib.rs"]),
    )
    assert mutation.cmd_prepare() == 0
    assert json.loads((mutation.work_dir() / "plan.json").read_text(encoding="utf-8"))["base"] == "HEAD~1"


def run_env(monkeypatch, tool, *, mode="nightly", command="", root=".", minutes="15", **more):
    set_env(
        monkeypatch,
        CIWF_MODE=mode,
        CIWF_TOOL=tool,
        CIWF_ROOT=root,
        CIWF_TOOL_VERSION="1.0.0",
        CIWF_COMMAND=command,
        CIWF_MINUTES=minutes,
        **more,
    )


def test_run_reads_the_result_of_an_overriding_command_and_scores_it(git_repo, step_env, monkeypatch):
    write = 'mkdir -p "$CIWF_MUTATION_OUT/mutants.out" && cp outcomes.json "$CIWF_MUTATION_OUT/mutants.out/outcomes.json"; exit 2'
    git_repo.write("outcomes.json", json.dumps(CARGO_OUTCOMES))
    run_env(monkeypatch, "cargo-mutants", command=write)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0  # report-only: the run itself never fails the job
    out = step_env()
    assert out["verdict"] == "pass" and out["survived"] == "2" and out["score"] == "50.0"
    assert json.loads(out["results"])["survivors"][0]["path"] == "src/lib.rs"


def test_run_reports_error_when_the_tool_fails_and_the_gate_then_fails_the_job(git_repo, step_env, monkeypatch):
    run_env(monkeypatch, "stryker", command="exit 1")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    monkeypatch.setenv("CIWF_VERDICT", "error")
    assert mutation.cmd_gate() == 0  # gate is off
    monkeypatch.setenv("CIWF_GATE", "true")
    with pytest.raises(CiwfError, match="mutation gate"):
        mutation.cmd_gate()


@pytest.mark.parametrize(
    ("report", "expected"),
    [("[]", "error"), ("{}", "error"), ('{"files": {}}', "empty"), ("{", "error")],
)
def test_run_treats_an_unusable_stryker_report_as_an_error_and_an_empty_one_as_empty(
    git_repo, step_env, monkeypatch, report, expected
):
    git_repo.write("report.json", report)
    run_env(monkeypatch, "stryker", command="mkdir -p reports/mutation && cp report.json reports/mutation/mutation.json")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == expected


def test_run_does_not_score_a_stryker_report_an_earlier_run_left(git_repo, step_env, monkeypatch):
    git_repo.write("reports/mutation/mutation.json", json.dumps(STRYKER_REPORT))
    run_env(monkeypatch, "stryker", command="exit 0")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"


STRYKER_WRITES_THE_REPORT_THE_CONFIG_NAMES = """\
import json, os, sys
config = json.load(open(sys.argv[-1]))
assert config["thresholds"]["break"] is None, config
path = config["jsonReporter"]["fileName"]
os.makedirs(os.path.dirname(path), exist_ok=True)
json.dump(%r, open(path, "w"))
sys.exit(1 if os.environ.get("NPX_EXIT") else 0)
"""


def test_stryker_is_read_from_the_report_path_the_generated_config_names(git_repo, step_env, monkeypatch, tmp_path):
    git_repo.write(
        "stryker.config.json",
        json.dumps({"jsonReporter": {"fileName": "out/custom.json"}, "thresholds": {"break": 90}}),
    )
    fake_bin(monkeypatch=monkeypatch, tmp_path=tmp_path, npx=STRYKER_WRITES_THE_REPORT_THE_CONFIG_NAMES % STRYKER_REPORT)
    run_env(monkeypatch, "stryker")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    out = step_env()
    assert out["verdict"] == "pass" and out["survived"] == "3"
    assert not (git_repo.path / "out").exists()


def test_run_does_not_start_the_tool_when_setup_used_up_the_job_timeout(git_repo, step_env, monkeypatch):
    run_env(monkeypatch, "mutmut", command="touch ran", minutes="15", CIWF_STARTED=str(time.time() - 15 * 60))
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    assert not (git_repo.path / "ran").exists()


def test_run_starts_the_tool_when_enough_of_the_job_timeout_is_left(git_repo, step_env, monkeypatch):
    run_env(monkeypatch, "mutmut", command="touch ran", minutes="15", CIWF_STARTED=str(time.time() - 60))
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert (git_repo.path / "ran").exists()


def test_run_reports_error_instead_of_a_red_job_when_setup_failed(git_repo, step_env, monkeypatch):
    run_env(monkeypatch, "mutmut", command="touch ran", CIWF_SETUP_OUTCOME="failure")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    assert not (git_repo.path / "ran").exists()


def pr_cargo_repo(git_repo, monkeypatch, tmp_path, *, comment_only: bool, tool_script: str):
    """crates/a is a member of the workspace at the repository root; the second commit changes its lib.rs."""
    git_repo.write("crates/a/src/lib.rs", "pub fn f() -> i32 { 1 }\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("crates/a/src/lib.rs", "// note\npub fn f() -> i32 { 1 }\n" if comment_only else "pub fn f() -> i32 { 2 }\n")
    git_repo.commit("change")
    fake_bin(
        tmp_path,
        monkeypatch,
        cargo=f"print({str(git_repo.path / 'Cargo.toml')!r})",
        **{"cargo-mutants": tool_script},
    )
    run_env(
        monkeypatch,
        "cargo-mutants",
        mode="pr",
        root="crates/a",
        CIWF_BASE_SHA=base,
        CIWF_CHANGED=json.dumps(["crates/a/src/lib.rs"]),
    )


COPY_THE_DIFF = """\
import shutil, sys
shutil.copy(sys.argv[sys.argv.index("--in-diff") + 1], %r)
"""


def test_a_member_of_a_cargo_workspace_is_diffed_with_workspace_relative_paths(git_repo, step_env, monkeypatch, tmp_path):
    seen = tmp_path / "seen.diff"
    pr_cargo_repo(git_repo, monkeypatch, tmp_path, comment_only=False, tool_script=COPY_THE_DIFF % str(seen))
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert "+++ b/crates/a/src/lib.rs" in seen.read_text(encoding="utf-8")


def test_a_diff_that_matches_no_mutant_is_an_empty_run_not_an_error(git_repo, step_env, monkeypatch, tmp_path):
    # cargo-mutants exits 0 and leaves no output directory
    pr_cargo_repo(git_repo, monkeypatch, tmp_path, comment_only=True, tool_script="")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    out = step_env()
    assert out["verdict"] == "empty" and out["survived"] == "0"
    monkeypatch.setenv("CIWF_GATE", "true")
    monkeypatch.setenv("CIWF_VERDICT", out["verdict"])
    assert mutation.cmd_gate() == 0


def test_a_failing_cargo_mutants_without_a_result_is_still_an_error(git_repo, step_env, monkeypatch, tmp_path):
    pr_cargo_repo(git_repo, monkeypatch, tmp_path, comment_only=False, tool_script="import sys; sys.exit(4)")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"


def test_survivors_of_a_workspace_member_are_located_from_the_repository_root(git_repo, step_env, monkeypatch, tmp_path):
    outcomes = {"outcomes": [CARGO_OUTCOMES["outcomes"][1]]}
    out_dir_script = (
        "import json, os, sys\n"
        'out = sys.argv[sys.argv.index("--output") + 1] + "/mutants.out"\n'
        "os.makedirs(out)\n"
        f'json.dump({outcomes!r}, open(out + "/outcomes.json", "w"))\n'
        "sys.exit(2)\n"
    )
    pr_cargo_repo(git_repo, monkeypatch, tmp_path, comment_only=False, tool_script=out_dir_script)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "pass"
    summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")
    assert "`src/lib.rs:3`" in summary  # the workspace is the repository root, so no crates/a prefix
