"""ciwf.mutation (mutation.yml): scoping, command building, result parsing, and the plan/prepare/run steps."""

from __future__ import annotations

import json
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


def test_the_time_box_follows_the_mode_and_leaves_a_reserve():
    assert mutation.resolve_minutes(0, "pr") == 15
    assert mutation.resolve_minutes(0, "nightly") == 180
    assert mutation.resolve_minutes(40, "pr") == 40
    assert mutation.budget_seconds(15) == (15 - mutation.RESERVE_MINUTES) * 60
    assert mutation.budget_seconds(3) == 60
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
    )


def test_cargo_mutants_scopes_a_pr_to_the_diff_and_a_nightly_to_the_project():
    pr, _ = command("cargo-mutants", "pr", ["src/lib.rs"])
    assert pr[:2] == ["cargo-mutants", "mutants"] and pr[pr.index("--in-diff") + 1] == "/work/changes.diff"
    assert pr[pr.index("--output") + 1] == "/out"
    nightly, _ = command("cargo-mutants", "nightly")
    assert "--in-diff" not in nightly


def test_stryker_mutates_the_changed_files_in_a_pr_and_runs_incrementally_at_night():
    pr, skipped = command("stryker", "pr", ["src/a.ts", "src/[id].ts", "src/a,b.ts"])
    assert pr[pr.index("--mutate") + 1] == r"src/a.ts,src/\[id\].ts"
    assert skipped == ["src/a,b.ts"]
    assert "--incremental" not in pr
    nightly, _ = command("stryker", "nightly")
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
    argv, _ = command("stryker", "nightly", package_json=pkg)
    packages = [argv[i + 1] for i, a in enumerate(argv) if a == "--package"]
    assert packages == [
        "@stryker-mutator/core@9.9.9",
        "@stryker-mutator/typescript-checker@9.9.9",
        "@stryker-mutator/vitest-runner@9.9.9",
    ]


def test_mutmut_runs_the_pinned_version_with_name_globs_for_the_changed_modules():
    pr, skipped = command("mutmut", "pr", ["src/pkg/mod.py", "src/pkg/__init__.py", "scripts/run-me.py"], uv_lock=True)
    assert pr[:4] == ["uv", "run", "--frozen", "--with"] and "mutmut==9.9.9" in pr
    assert pr[-3:] == ["run", "*pkg.mod.*", "*pkg.*"]
    assert skipped == ["scripts/run-me.py"]
    nightly, _ = command("mutmut", "nightly")
    assert nightly[-2:] == ["mutmut", "run"] and "--frozen" not in nightly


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


def test_mutmut_metas_are_read_from_the_mutants_directory(tmp_path):
    meta = tmp_path / "src" / "pkg" / "mod.py.meta"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps(MUTMUT_META["src/pkg/mod.py"]), encoding="utf-8")
    (tmp_path / "src" / "pkg" / "broken.py.meta").write_text("{", encoding="utf-8")
    assert list(mutation.read_mutmut_metas(tmp_path)) == ["src/pkg/mod.py"]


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


def test_plan_resolves_the_mode_and_refuses_a_merge_group(step_env, monkeypatch):
    monkeypatch.setenv("CIWF_TOOL", "mutmut")
    monkeypatch.setenv("CIWF_EVENT", "schedule")
    assert mutation.cmd_plan() == 0
    assert step_env() == {"mode": "nightly", "minutes": "180"}
    monkeypatch.setenv("CIWF_EVENT", "merge_group")
    with pytest.raises(CiwfError, match="merge_group"):
        mutation.cmd_plan()


def test_prepare_diffs_the_rust_sources_under_root_against_the_base(git_repo, step_env, monkeypatch):
    git_repo.write("crates/a/src/lib.rs", "pub fn f() -> i32 { 1 }\n")
    git_repo.write("crates/a/notes.md", "x\n")
    git_repo.git("add", "-A")
    git_repo.git("commit", "-qm", "base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("crates/a/src/lib.rs", "pub fn f() -> i32 { 2 }\n")
    git_repo.write("crates/a/notes.md", "y\n")
    git_repo.git("commit", "-qam", "change")
    for name, value in {
        "CIWF_MODE": "pr",
        "CIWF_TOOL": "cargo-mutants",
        "CIWF_ROOT": "crates/a",
        "CIWF_TOOL_VERSION": "27.1.0",
        "CIWF_BASE_SHA": base,
        "CIWF_CHANGED": json.dumps(["crates/a/src/lib.rs", "crates/a/notes.md", "crates/b/src/lib.rs"]),
        "CIWF_SETUP_CARGO_TOOLS": "cargo-nextest",
    }.items():
        monkeypatch.setenv(name, value)
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert out["skip"] == "false" and out["cargo-tools"] == "cargo-nextest,cargo-mutants@27.1.0"
    assert out["install-dirs"] == '["crates/a"]'
    plan = json.loads((mutation.work_dir() / "plan.json").read_text(encoding="utf-8"))
    diff = Path(plan["diff"]).read_text(encoding="utf-8")
    assert "+++ b/src/lib.rs" in diff and "notes.md" not in diff  # paths are relative to root, and only Rust files


def test_prepare_skips_a_pr_with_nothing_for_the_tool(step_env, monkeypatch):
    for name, value in {
        "CIWF_MODE": "pr",
        "CIWF_TOOL": "mutmut",
        "CIWF_ROOT": ".",
        "CIWF_TOOL_VERSION": "3.10.0",
        "CIWF_CHANGED": json.dumps(["README.md", "tests/test_a.py"]),
    }.items():
        monkeypatch.setenv(name, value)
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"], out["survived"]) == ("true", "empty", "0")


def test_run_reads_the_result_of_an_overriding_command_and_scores_it(git_repo, step_env, monkeypatch):
    write = 'mkdir -p "$CIWF_MUTATION_OUT/mutants.out" && cp outcomes.json "$CIWF_MUTATION_OUT/mutants.out/outcomes.json"; exit 2'
    git_repo.write("outcomes.json", json.dumps(CARGO_OUTCOMES))
    for name, value in {
        "CIWF_MODE": "nightly",
        "CIWF_TOOL": "cargo-mutants",
        "CIWF_ROOT": ".",
        "CIWF_TOOL_VERSION": "27.1.0",
        "CIWF_COMMAND": write,
        "CIWF_MINUTES": "15",
    }.items():
        monkeypatch.setenv(name, value)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0  # report-only: the run itself never fails the job
    out = step_env()
    assert out["verdict"] == "pass" and out["survived"] == "2" and out["score"] == "50.0"
    assert json.loads(out["results"])["survivors"][0]["path"] == "src/lib.rs"


def test_run_reports_error_when_the_tool_fails_and_the_gate_then_fails_the_job(git_repo, step_env, monkeypatch):
    for name, value in {
        "CIWF_MODE": "nightly",
        "CIWF_TOOL": "stryker",
        "CIWF_ROOT": ".",
        "CIWF_TOOL_VERSION": "10.2.0",
        "CIWF_COMMAND": "exit 1",
        "CIWF_MINUTES": "15",
    }.items():
        monkeypatch.setenv(name, value)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    monkeypatch.setenv("CIWF_VERDICT", "error")
    assert mutation.cmd_gate() == 0  # gate is off
    monkeypatch.setenv("CIWF_GATE", "true")
    with pytest.raises(CiwfError, match="mutation gate"):
        mutation.cmd_gate()
