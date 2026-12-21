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
        ("pr", "push", "pr"),
        ("release", "workflow_dispatch", "release"),
        ("release", "push", "release"),
    ],
)
def test_mode_follows_the_event_unless_forced(mode, event, expected):
    assert mutation.resolve_mode(mode, event) == expected


@pytest.mark.parametrize("mode", ["auto", "pr", "release"])
def test_a_merge_group_is_refused_in_every_mode(mode):
    with pytest.raises(CiwfError, match="merge_group"):
        mutation.resolve_mode(mode, "merge_group")


def test_auto_needs_a_pull_request_and_the_nightly_mode_is_gone():
    for event in ("push", "schedule", "workflow_dispatch"):
        with pytest.raises(CiwfError, match="set mode"):
            mutation.resolve_mode("auto", event)
    with pytest.raises(CiwfError, match="mode must be"):
        mutation.resolve_mode("nightly", "schedule")


def test_the_job_timeout_follows_the_mode():
    assert mutation.resolve_minutes(0, "pr") == 15
    assert mutation.resolve_minutes(0, "release") == 180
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


def command(tool, mode, *, uv_lock=False):
    return mutation.build_command(
        tool,
        mode,
        version="9.9.9",
        out_dir="/out",
        diff_path="/work/changes.diff",
        uv_lock=uv_lock,
    )


def test_cargo_mutants_scopes_a_pr_to_the_diff_and_a_release_to_the_project():
    pr = command("cargo-mutants", "pr")
    assert pr[:2] == ["cargo-mutants", "mutants"] and pr[pr.index("--in-diff") + 1] == "/work/changes.diff"
    assert pr[pr.index("--output") + 1] == "/out"
    release = command("cargo-mutants", "release")
    assert "--in-diff" not in release


def test_cargo_mutants_mutates_every_member_from_a_workspace_root(tmp_path):
    """From a workspace root cargo-mutants mutates only default-members (virtual) or the root package, so
    a change in another member would be `empty` without --workspace."""
    virtual = tmp_path / "virtual"
    virtual.mkdir()
    (virtual / "Cargo.toml").write_text('[workspace]\nmembers = ["a", "b"]\ndefault-members = ["a"]\n')
    rooted = tmp_path / "rooted"
    rooted.mkdir()
    (rooted / "Cargo.toml").write_text('[package]\nname = "r"\n[workspace]\nmembers = ["b"]\n')
    member = tmp_path / "member"
    member.mkdir()
    (member / "Cargo.toml").write_text('[package]\nname = "b"\n')
    assert mutation.cargo_workspace_root(virtual) and mutation.cargo_workspace_root(rooted)
    assert not mutation.cargo_workspace_root(member) and not mutation.cargo_workspace_root(tmp_path)
    for mode in ("pr", "release"):
        argv = mutation.build_command(
            "cargo-mutants", mode, version="9", out_dir="/out", diff_path="/d", uv_lock=False, workspace=True
        )
        assert "--workspace" in argv
        assert "--workspace" not in command("cargo-mutants", mode)
    (member / "Cargo.toml").write_text("[package\n")
    with pytest.raises(mutation.RunError, match="could not be read as TOML"):
        mutation.cargo_workspace_root(member)


def test_mutmut_runs_the_pinned_version_and_names_no_file_itself():
    run = command("mutmut", "release", uv_lock=True)
    assert run[:4] == ["uv", "run", "--frozen", "--with"] and "mutmut==9.9.9" in run
    assert run[-2:] == ["mutmut", "run"]
    assert command("mutmut", "pr") == command("mutmut", "release")[:-2] + ["mutmut", "run"]
    assert "--frozen" not in command("mutmut", "release")


def test_mutmut_names_the_mutants_of_each_file_exactly_so_a_packages_init_leaves_its_submodules_alone(tmp_path):
    """fnmatch's `*` spans dots: the glob `pkg.x_*` also matches `pkg.x_utils.x_f__mutmut_1`, unchanged code."""
    write_meta(tmp_path, "src/pkg/__init__.py", json.dumps({"exit_code_by_key": {"pkg.x_top__mutmut_1": None}}))
    write_meta(tmp_path, "src/pkg/x_utils.py", json.dumps({"exit_code_by_key": {"pkg.x_utils.x_f__mutmut_1": None}}))
    write_meta(tmp_path, "src/pkg/mod.py", json.dumps({"exit_code_by_key": {"pkg.mod.xǁCǁm__mutmut_1": None}}))
    whole = {"src/pkg/__init__.py", "src/pkg/mod.py"}
    assert mutation.mutmut_mutant_names(tmp_path, ["src/pkg/__init__.py"], whole=whole, ranges={}, project=tmp_path) == [
        "pkg.x_top__mutmut_1"
    ]
    assert mutation.mutmut_mutant_names(
        tmp_path, ["src/pkg/mod.py", "src/pkg/gone.py"], whole=whole, ranges={}, project=tmp_path
    ) == ["pkg.mod.xǁCǁm__mutmut_1"]
    assert fnmatch.fnmatchcase("pkg.x_utils.x_f__mutmut_1", "pkg.x_*")  # the collision a glob would have


TWO_FUNCTIONS = """\
def changed():
    return 1


def untouched():
    return 2


class K:
    def method(self):
        return 3
"""


def test_a_changed_file_gives_the_mutants_of_the_functions_that_overlap_its_changed_lines_only(tmp_path):
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/mod.py").write_text(TWO_FUNCTIONS, encoding="utf-8")
    keys = {f"pkg.mod.{n}__mutmut_1": None for n in ("x_changed", "x_untouched", "xǁKǁmethod")}
    write_meta(tmp_path, "src/pkg/mod.py", json.dumps({"exit_code_by_key": keys}))

    def names(*ranges, whole=()):
        return mutation.mutmut_mutant_names(
            tmp_path, ["src/pkg/mod.py"], whole=set(whole), ranges={"src/pkg/mod.py": list(ranges)}, project=tmp_path
        )

    assert names((2, 2)) == ["pkg.mod.x_changed__mutmut_1"]
    assert names((10, 10)) == ["pkg.mod.xǁKǁmethod__mutmut_1"]
    assert names((3, 4)) == []  # blank lines between functions
    assert names((1, 1), (5, 5)) == ["pkg.mod.x_changed__mutmut_1", "pkg.mod.x_untouched__mutmut_1"]
    assert names(whole=["src/pkg/mod.py"]) == list(keys)  # covered by a changed test: every mutant


def test_a_mutant_whose_function_is_not_found_stays_in_and_a_decorator_belongs_to_its_function():
    spans = mutation.python_function_spans("@dec\ndef f():\n    pass\n")
    assert spans == {(None, "f"): [(1, 3)]}
    assert mutation.mutant_in_ranges("pkg.x_f__mutmut_1", spans, [(1, 1)])
    assert mutation.mutant_in_ranges("pkg.x_other__mutmut_1", spans, [(9, 9)])
    assert mutation.mutant_in_ranges("pkg.x_f__mutmut_1", None, [(9, 9)])  # a source that does not parse
    assert not mutation.mutant_in_ranges("pkg.x_f__mutmut_1", spans, [(9, 9)])


def test_cargo_mutants_counts_caught_timeout_and_missed_and_lists_the_missed():
    res = mutation.parse_cargo_mutants(CARGO_OUTCOMES)
    assert (res.killed, res.timeout, res.survived) == (1, 1, 2)  # unviable and baseline are not mutants to score
    assert res.survivors[0] == Survivor("src/lib.rs", 3, "replace sub -> i32 with 0")
    scoped = mutation.parse_cargo_mutants(CARGO_OUTCOMES, only={"src/lib.rs"})
    assert scoped.survived == 1


def test_mutmut_maps_exit_codes_to_outcomes_and_leaves_unchecked_mutants_out():
    res = mutation.parse_mutmut(MUTMUT_META)
    assert (res.killed, res.timeout, res.survived) == (
        2,
        1,
        2,
    )  # killed: 1 and 37; no tests (33) survives; None and 34 count for nothing
    assert Survivor("src/pkg/mod.py", 5, "pkg.mod.x_sub__mutmut_1 (mutmut show pkg.mod.x_sub__mutmut_1)") in res.survivors
    assert mutation.parse_mutmut(MUTMUT_META, only={"src/other.py"}).total == 0


def write_meta(mutants: Path, rel: str, text: str | None = None) -> None:
    path = mutants / f"{rel}.meta"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(MUTMUT_META["src/pkg/mod.py"]) if text is None else text, encoding="utf-8")


def test_mutmut_metas_are_read_for_the_named_files_that_have_one(tmp_path):
    for rel in ("src/pkg/mod.py", "src/pkg/other.py"):
        write_meta(tmp_path, rel)
    assert list(mutation.read_mutmut_metas(tmp_path, ["src/pkg/mod.py", "src/new/fresh.py"])) == ["src/pkg/mod.py"]


def test_a_release_reads_the_metas_of_python_sources_under_the_configured_paths_only(tmp_path):
    """mutmut copies a non-Python file of a source path (`data.meta`), and a retained directory keeps old metas."""
    project, mutants = tmp_path / "project", tmp_path / "project" / "mutants"
    for rel in ("src/pkg/mod.py", "lib/old.py"):
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text("", encoding="utf-8")
    for rel in ("src/pkg/mod.py", "src/data", "src/pkg/removed.py", "lib/old.py"):
        write_meta(mutants, rel)
    (mutants / "src/data.meta").write_text("not a mutmut meta", encoding="utf-8")
    assert mutation.mutmut_meta_sources(mutants, project, ["src"]) == ["src/pkg/mod.py"]
    assert mutation.mutmut_meta_sources(mutants, project, ["lib", "src/pkg"]) == ["lib/old.py", "src/pkg/mod.py"]


def test_a_torn_mutmut_meta_is_an_error(tmp_path):
    write_meta(tmp_path, "src/pkg/mod.py", "{")
    with pytest.raises(mutation.ResultError):
        mutation.read_mutmut_metas(tmp_path, ["src/pkg/mod.py"])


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
        (mutation.parse_cargo_mutants, []),
        (mutation.parse_cargo_mutants, {}),
        (mutation.parse_cargo_mutants, {"outcomes": [1]}),
        (mutation.parse_mutmut, {"src/a.py": {"exit_code_by_key": []}}),
        (mutation.parse_mutmut, {"src/a.py": {}}),
        (mutation.parse_mutmut, {"src/a.py": {"exit_code_by_key": {"k": [0]}}}),
        (mutation.parse_mutmut, {"src/a.py": {"exit_code_by_key": {"k": 0}, "source_span_by_key": {"k": "x"}}}),
        (mutation.parse_mutmut, {"src/a.py": {"exit_code_by_key": {"k": 0}, "source_span_by_key": {"k": ["x"]}}}),
        (mutation.parse_cargo_mutants, {"outcomes": [{"scenario": {"Mutant": "x"}, "summary": "MissedMutant"}]}),
        (mutation.parse_cargo_mutants, {"outcomes": [{"scenario": {"Mutant": {"file": 1}}, "summary": "MissedMutant"}]}),
        (mutation.parse_cargo_mutants, {"outcomes": [{"scenario": {"Mutant": {"span": "x"}}, "summary": "MissedMutant"}]}),
        (mutation.parse_cargo_mutants, {"outcomes": [{"scenario": {"Mutant": {"name": 3}}, "summary": "MissedMutant"}]}),
        (mutation.parse_cargo_mutants, {"outcomes": [{}]}),
        (mutation.parse_cargo_mutants, {"outcomes": [{"scenario": "Mutant", "summary": "MissedMutant"}]}),
    ],
)
def test_a_report_of_the_wrong_shape_is_an_error_not_an_empty_result(parse, report):
    with pytest.raises(mutation.ResultError):
        parse(report)


def test_a_valid_report_without_mutants_is_empty_not_an_error():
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


def resolved_base(monkeypatch, step_env, **event_env: str) -> str:
    """What the workflow's base step writes for this event, run in the current repository."""
    set_env(monkeypatch, **event_env)
    assert mutation.cmd_base() == 0
    return step_env()["sha"]


def test_plan_resolves_the_mode_and_refuses_a_merge_group(step_env, monkeypatch):
    monkeypatch.setenv("CIWF_TOOL", "mutmut")
    monkeypatch.setenv("CIWF_MODE", "release")
    monkeypatch.setenv("CIWF_EVENT", "push")
    assert mutation.cmd_plan() == 0
    assert step_env() == {"mode": "release", "minutes": "180"}
    monkeypatch.setenv("CIWF_EVENT", "merge_group")
    with pytest.raises(CiwfError, match="merge_group"):
        mutation.cmd_plan()


def test_min_score_is_validated_only_when_the_gate_uses_it(step_env, monkeypatch):
    set_env(monkeypatch, CIWF_TOOL="mutmut", CIWF_MODE="release", CIWF_EVENT="push", CIWF_MIN_SCORE="101")
    assert mutation.cmd_plan() == 0
    monkeypatch.setenv("CIWF_GATE", "true")
    with pytest.raises(CiwfError, match="min-score"):
        mutation.cmd_plan()


def test_prepare_skips_a_pr_with_nothing_for_the_tool_and_reports_the_results_object(git_repo, step_env, monkeypatch):
    git_repo.write("README.md", "a\n")
    git_repo.write("tests/test_a.py", "x = 1\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("README.md", "b\n")
    git_repo.write("tests/test_a.py", "x = 2\n")
    git_repo.commit("change")
    set_env(
        monkeypatch,
        CIWF_MODE="pr",
        CIWF_TOOL="mutmut",
        CIWF_ROOT=".",
        CIWF_TOOL_VERSION="3.10.0",
        CIWF_BASE=base,
        CIWF_CHANGED=json.dumps(["README.md", "tests/test_a.py"]),
    )
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"], out["survived"], out["score"]) == ("true", "empty", "0", "")
    assert json.loads(out["results"]) == mutation.results_json("mutmut", "pr", "empty", None, False)


def test_prepare_without_a_comparison_base_is_an_error_result_not_a_guess(git_repo, step_env, monkeypatch):
    git_repo.write("a.py", "")
    git_repo.commit("c")
    set_env(monkeypatch, CIWF_MODE="pr", CIWF_TOOL="mutmut", CIWF_ROOT=".", CIWF_CHANGED=json.dumps(["a.py"]))
    assert mutation.cmd_prepare() == 0
    assert (step_env()["skip"], step_env()["verdict"]) == ("true", "error")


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


@pytest.mark.parametrize(
    ("pyproject", "setup_cfg", "expected"),
    [
        (None, None, "mutants"),
        ('[tool.mutmut]\nmutants_dir = "build/mutants"\n', None, "build/mutants"),
        ('[tool.mutmut]\nsource_paths = ["src"]\n', "[mutmut]\nmutants_dir = ignored\n", "mutants"),
        ("[project]\nname = 'x'\n", "[mutmut]\nmutants_dir = out/m\n", "out/m"),
    ],
)
def test_the_mutants_directory_is_the_one_mutmut_is_configured_with(tmp_path, pyproject, setup_cfg, expected):
    if pyproject:
        (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    if setup_cfg:
        (tmp_path / "setup.cfg").write_text(setup_cfg, encoding="utf-8")
    assert mutation.mutmut_mutants_dir(tmp_path) == expected


def test_a_mutants_directory_that_is_not_a_path_stops_the_run(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.mutmut]\nmutants_dir = 3\n", encoding="utf-8")
    with pytest.raises(mutation.RunError):
        mutation.mutmut_mutants_dir(tmp_path)


def run_env(monkeypatch, tool, *, mode="release", command="", root=".", minutes="15", **more):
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
    run_env(monkeypatch, "mutmut", command="exit 1")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    monkeypatch.setenv("CIWF_VERDICT", "error")
    assert mutation.cmd_gate() == 0  # gate is off
    monkeypatch.setenv("CIWF_GATE", "true")
    with pytest.raises(CiwfError, match="mutation gate"):
        mutation.cmd_gate()


def test_a_truncated_release_run_is_an_error_that_keeps_the_partial_counts(git_repo, step_env, monkeypatch):
    caught = {
        "outcomes": [
            {"scenario": "Baseline", "summary": "Success"},
            {
                "scenario": {"Mutant": {"name": "src/lib.rs:3:5: replace sub -> i32 with 0", "file": "src/lib.rs"}},
                "summary": "CaughtMutant",
            },
        ]
    }
    git_repo.write("outcomes.json", json.dumps(caught))
    write = (
        'mkdir -p "$CIWF_MUTATION_OUT/mutants.out" && cp outcomes.json "$CIWF_MUTATION_OUT/mutants.out/outcomes.json"; exit 124'
    )
    run_env(monkeypatch, "cargo-mutants", mode="release", command=write)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    out = step_env()
    results = json.loads(out["results"])
    assert out["verdict"] == "error"
    assert results["truncated"] is True and results["killed"] == 1
    assert "before every mutant finished" in Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")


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
        CIWF_BASE=base,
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


def cargo_pr(git_repo, monkeypatch, tmp_path, **env: str) -> Path:
    """cargo-mutants at the repository root; the tool copies the diff it gets. Returns the copy's path."""
    seen = tmp_path / "seen.diff"
    fake_bin(
        tmp_path,
        monkeypatch,
        cargo=f"print({str(git_repo.path / 'Cargo.toml')!r})",
        **{"cargo-mutants": COPY_THE_DIFF % str(seen)},
    )
    run_env(monkeypatch, "cargo-mutants", mode="pr", **env)
    return seen


def test_a_push_that_creates_its_branch_keeps_a_change_from_its_first_commit(git_repo, step_env, monkeypatch, tmp_path):
    git_repo.write("src/lib.rs", "pub fn f() -> i32 { 1 }\n")
    git_repo.commit("root")
    git_repo.write("src/lib.rs", "pub fn f() -> i32 { 2 }\n")
    git_repo.commit("first pushed commit")
    git_repo.write("src/other.rs", "pub fn g() {}\n")
    git_repo.commit("second pushed commit")
    seen = cargo_pr(
        git_repo,
        monkeypatch,
        tmp_path,
        CIWF_BASE=resolved_base(monkeypatch, step_env, CIWF_EVENT="push", CIWF_PUSH_BEFORE="0" * 40),
        CIWF_CHANGED=json.dumps(["src/lib.rs", "src/other.rs"]),
    )
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    diff = seen.read_text(encoding="utf-8")
    assert "+pub fn f() -> i32 { 2 }" in diff and "+pub fn g() {}" in diff


def test_a_rust_change_to_a_test_mutates_the_crate_it_tests_whole_and_the_changed_lines_of_the_rest(
    git_repo, step_env, monkeypatch, tmp_path
):
    for rel in ("crates/a/src/lib.rs", "crates/a/src/util.rs", "crates/b/src/lib.rs"):
        git_repo.write(rel, "pub fn f() -> i32 { 1 }\npub fn g() -> i32 { 1 }\n")
    git_repo.write("crates/a/Cargo.toml", "[package]\n")
    git_repo.write("crates/b/Cargo.toml", "[package]\n")
    git_repo.write("crates/a/tests/it.rs", "fn t() {}\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("crates/a/tests/it.rs", "fn t() { assert!(true); }\n")
    git_repo.write("crates/b/src/lib.rs", "pub fn f() -> i32 { 1 }\npub fn g() -> i32 { 2 }\n")
    git_repo.commit("change")
    seen = cargo_pr(
        git_repo,
        monkeypatch,
        tmp_path,
        CIWF_BASE=base,
        CIWF_CHANGED=json.dumps(["crates/a/tests/it.rs", "crates/b/src/lib.rs"]),
    )
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    diff = seen.read_text(encoding="utf-8")
    # crate a: its sources, every line, as new files. crate b: only the changed line.
    assert "+++ b/crates/a/src/util.rs" in diff and "+pub fn f() -> i32 { 1 }" in diff
    assert "+++ b/crates/a/src/lib.rs" in diff
    assert diff.count("+pub fn g() -> i32 { 2 }") == 1 and "tests/it.rs" not in diff


def test_a_deleted_python_test_still_puts_the_modules_it_imported_under_mutation(git_repo, step_env, monkeypatch):
    git_repo.write("src/pkg/__init__.py", "")
    git_repo.write("src/pkg/mod.py", "def f(): return 1\n")
    git_repo.write("src/pkg/unrelated.py", "def g(): return 1\n")
    git_repo.write("tests/test_mod.py", "from pkg import mod\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("rm", "-q", "tests/test_mod.py")
    git_repo.commit("delete the test")
    run_env(
        monkeypatch,
        "mutmut",
        mode="pr",
        command="exit 0",
        CIWF_BASE=base,
        CIWF_CHANGED="[]",
    )
    assert mutation.cmd_prepare() == 0
    plan = json.loads((mutation.work_dir() / "plan.json").read_text(encoding="utf-8"))
    assert plan["files"] == plan["covered"] == ["src/pkg/__init__.py", "src/pkg/mod.py"]  # not unrelated.py


def test_a_pr_that_changes_no_source_and_no_test_is_empty(git_repo, step_env, monkeypatch):
    git_repo.write("README.md", "a\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("README.md", "b\n")
    git_repo.commit("docs")
    run_env(
        monkeypatch,
        "mutmut",
        mode="pr",
        CIWF_BASE=base,
        CIWF_CHANGED=json.dumps(["README.md"]),
    )
    assert mutation.cmd_prepare() == 0
    assert (step_env()["skip"], step_env()["verdict"]) == ("true", "empty")


MUTMUT_FAKE = """\
import json, os, sys
args = sys.argv[sys.argv.index("mutmut") + 2:]
with open(%(seen)r, "a") as f:
    f.write(json.dumps(args) + "\\n")
mutants = %(mutants)r
if args == [%(none)r]:  # phase one: generate every mutant, run none, stop the way mutmut does
    if %(phase_one_fails)r:
        os.makedirs(mutants, exist_ok=True)  # the directory exists, the metas do not
        print("Traceback: the test statistics could not be collected", file=sys.stderr)
        sys.exit(1)
    for rel, keys in %(metas)r.items():
        os.makedirs(os.path.dirname(os.path.join(mutants, rel)), exist_ok=True)
        json.dump({"exit_code_by_key": {k: None for k in keys}}, open(os.path.join(mutants, rel + ".meta"), "w"))
    print("AssertionError: Filtered for specific mutants, but nothing matches", file=sys.stderr)
    sys.exit(1)
for rel, keys in %(metas)r.items():
    path = os.path.join(mutants, rel + ".meta")
    meta = json.load(open(path))
    for k in keys:
        if k in args:
            meta["exit_code_by_key"][k] = 0
    json.dump(meta, open(path, "w"))
"""


def mutmut_pr(
    git_repo, monkeypatch, tmp_path, *, changed: list[str], mutants_dir: str = "mutants", phase_one_fails: bool = False
) -> Path:
    """src/pkg: __init__.py has two functions, and the change edits only the body of `top`."""
    git_repo.write("src/pkg/__init__.py", "def top():\n    return 1\n\n\ndef other():\n    return 2\n")
    git_repo.write("src/pkg/x_utils.py", "def f():\n    return 1\n")
    git_repo.write("src/pkg/mod.py", "def h():\n    return 1\n")
    if mutants_dir != "mutants":
        git_repo.write("pyproject.toml", f'[tool.mutmut]\nmutants_dir = "{mutants_dir}"\n')
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("src/pkg/__init__.py", "def top():\n    return 11\n\n\ndef other():\n    return 2\n")
    git_repo.commit("change")
    seen = tmp_path / "seen.jsonl"
    metas = {
        "src/pkg/__init__.py": ["pkg.x_top__mutmut_1", "pkg.x_other__mutmut_1"],
        "src/pkg/x_utils.py": ["pkg.x_utils.x_f__mutmut_1"],
        "src/pkg/mod.py": ["pkg.mod.x_h__mutmut_1"],
    }
    fake = MUTMUT_FAKE % {
        "seen": str(seen),
        "mutants": str(git_repo.path / mutants_dir),
        "none": mutation.MUTMUT_NO_MUTANT,
        "metas": metas,
        "phase_one_fails": phase_one_fails,
    }
    fake_bin(tmp_path, monkeypatch, uv=fake)
    run_env(monkeypatch, "mutmut", mode="pr", CIWF_BASE=base, CIWF_CHANGED=json.dumps(changed))
    return seen


@pytest.mark.parametrize("mutants_dir", ["mutants", "build/mutants"])
def test_mutmut_pr_runs_exactly_the_mutants_of_the_changed_functions_from_the_configured_directory(
    git_repo, step_env, monkeypatch, tmp_path, mutants_dir
):
    seen = mutmut_pr(git_repo, monkeypatch, tmp_path, changed=["src/pkg/__init__.py"], mutants_dir=mutants_dir)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    calls = [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert calls == [[mutation.MUTMUT_NO_MUTANT], ["pkg.x_top__mutmut_1"]]  # not pkg.x_other or pkg.x_utils.*
    out = step_env()
    assert out["verdict"] == "pass" and out["survived"] == "1"
    assert json.loads(out["results"])["survivors"][0]["path"] == "src/pkg/__init__.py"


def test_mutmut_pr_reports_a_failed_generation_as_error_and_runs_no_second_phase(git_repo, step_env, monkeypatch, tmp_path):
    seen = mutmut_pr(git_repo, monkeypatch, tmp_path, changed=["src/pkg/__init__.py"], phase_one_fails=True)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert len(seen.read_text(encoding="utf-8").splitlines()) == 1
    assert step_env()["verdict"] == "error"


@pytest.mark.parametrize("where", ["phase one", "before phase two"])
def test_mutmut_pr_that_the_time_box_ends_before_any_mutant_ran_is_an_error(git_repo, step_env, monkeypatch, tmp_path, where):
    seen = mutmut_pr(git_repo, monkeypatch, tmp_path, changed=["src/pkg/__init__.py"])
    assert mutation.cmd_prepare() == 0
    if where == "phase one":
        monkeypatch.setattr(mutation.gha, "run", lambda *_a, **_k: mutation.TIMED_OUT[0])
    else:
        left = iter([600, 600, mutation.MIN_TOOL_SECONDS - 1])  # cmd_run, phase one, phase two
        monkeypatch.setattr(mutation, "tool_seconds", lambda *_a: next(left))
    assert mutation.cmd_run() == 0
    if where == "before phase two":
        assert seen.read_text(encoding="utf-8").splitlines() == [json.dumps([mutation.MUTMUT_NO_MUTANT])]
    out = step_env()
    assert out["verdict"] == "error" and "no mutant ran" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_mutmut_pr_without_mutants_in_the_changed_files_runs_no_second_phase(git_repo, step_env, monkeypatch, tmp_path):
    seen = mutmut_pr(git_repo, monkeypatch, tmp_path, changed=["src/pkg/new_without_mutants.py"])
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert len(seen.read_text(encoding="utf-8").splitlines()) == 1
    assert step_env()["verdict"] == "empty"


@pytest.mark.parametrize(
    ("tool", "path", "text"),
    [
        ("mutmut", "mutants/src/pkg/mod.py.meta", "{}"),
        ("mutmut", "mutants/src/pkg/mod.py.meta", "{"),
    ],
)
@pytest.mark.parametrize("gate", ["false", "true"])
def test_a_malformed_result_is_an_error_verdict_under_both_gate_settings(git_repo, step_env, monkeypatch, tool, path, text, gate):
    git_repo.write("src/pkg/mod.py", "")
    git_repo.write(path, text)
    run_env(monkeypatch, tool, command="exit 0", CIWF_GATE=gate)
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    assert mutation.cmd_run() == 0  # the step never fails the job; only the gate step does


def test_a_release_with_no_rust_mutants_is_empty_and_a_custom_command_without_a_report_is_an_error(
    git_repo, step_env, monkeypatch, tmp_path
):
    """cargo-mutants 27.1.0 exits 0 without an outcomes file when it finds no mutant, in release too."""
    git_repo.write("src/lib.rs", "// nothing to mutate\n")
    git_repo.commit("c")
    fake_bin(tmp_path, monkeypatch, **{"cargo-mutants": ""})
    run_env(monkeypatch, "cargo-mutants", mode="release")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "empty"
    run_env(monkeypatch, "cargo-mutants", mode="release", command="exit 0")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"


def test_a_mutmut_release_scores_only_the_mutated_python_sources_of_this_project(git_repo, step_env, monkeypatch):
    git_repo.write("src/pkg/mod.py", "")
    write_meta(git_repo.path / "seed", "src/pkg/mod.py")  # 2 killed, 1 timed out, 2 survived
    (git_repo.path / "seed/src/data.meta").write_text("not a mutmut meta", encoding="utf-8")  # a copied asset
    write_meta(git_repo.path / "seed", "src/pkg/removed.py", json.dumps({"exit_code_by_key": {"k": 0}}))  # stale
    # the command leaves the metas; the run clears what an earlier run left first
    (git_repo.path / "mutants" / "src").mkdir(parents=True)
    write_meta(git_repo.path / "mutants", "src/pkg/stale.py", json.dumps({"exit_code_by_key": {"s": 0}}))
    git_repo.write("src/pkg/stale.py", "")
    run_env(monkeypatch, "mutmut", command="cp -R seed mutants")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    out = step_env()
    assert (out["verdict"], out["survived"]) == ("pass", "2")
    # narrowing the source set leaves mod.py's metas out of the run
    git_repo.write("pyproject.toml", '[tool.mutmut]\nsource_paths = ["lib"]\n')
    git_repo.write("lib/other.py", "")
    write_meta(git_repo.path / "seed", "lib/other.py", json.dumps({"exit_code_by_key": {"k": 1}}))
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert (step_env()["verdict"], step_env()["survived"]) == ("pass", "0")


def test_a_cargo_toml_that_is_not_toml_is_an_error_verdict_not_a_red_prepare(git_repo, step_env, monkeypatch):
    git_repo.write("Cargo.toml", "[workspace\n")
    run_env(monkeypatch, "cargo-mutants")
    assert mutation.cmd_prepare() == 0
    out = step_env()
    assert (out["skip"], out["verdict"]) == ("true", "error")


def test_mutants_dir_is_not_cleared_when_git_cannot_list_the_tracked_files(tmp_path, monkeypatch):
    """Outside a repository git ls-files fails: that is no proof the directory holds no source."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "mutants").mkdir()
    (tmp_path / "mutants" / "keep.py").write_text("", encoding="utf-8")
    with pytest.raises(mutation.RunError, match="git ls-files failed"):
        mutation.clear_stale("mutmut", tmp_path.resolve(), tmp_path / "out", "mutants")
    assert (tmp_path / "mutants" / "keep.py").is_file()


@pytest.mark.parametrize("mutants_dir", ["src", "..", "."])
def test_a_mutants_dir_with_tracked_files_or_outside_the_project_is_never_cleared(git_repo, step_env, monkeypatch, mutants_dir):
    git_repo.write("src/pkg/mod.py", "def f():\n    return 1\n")
    git_repo.write("pyproject.toml", f'[tool.mutmut]\nmutants_dir = "{mutants_dir}"\n')
    git_repo.commit("tracked")
    run_env(monkeypatch, "mutmut", command="exit 0")
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    assert step_env()["verdict"] == "error"
    assert (git_repo.path / "src/pkg/mod.py").is_file()


def test_the_base_step_is_the_merge_base_even_when_both_branches_made_the_same_edit(git_repo, step_env, monkeypatch):
    git_repo.write("a.txt", "1\n")
    git_repo.commit("fork point")
    fork = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "-b", "pr")
    git_repo.write("same.txt", "same\n")
    git_repo.write("pr.txt", "pr\n")
    git_repo.commit("pr change")
    git_repo.git("checkout", "-q", "main")
    git_repo.write("same.txt", "same\n")
    git_repo.commit("the target made the same edit")
    target_tip = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "pr")  # pull_request.head.sha is checked out, not the merge with the target
    base = resolved_base(monkeypatch, step_env, CIWF_EVENT="pull_request", CIWF_PR_BASE=target_tip)
    assert base == fork
    assert sorted(git_repo.git("diff", "--name-only", base, "HEAD").split()) == ["pr.txt", "same.txt"]


def test_an_edit_inside_an_inline_rust_test_module_mutates_the_module_whole(git_repo, step_env, monkeypatch, tmp_path):
    lib = "pub fn f() -> i32 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        assert!(super::f() == 1);\n    }\n}\n"
    git_repo.write("src/lib.rs", lib)
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("src/lib.rs", lib.replace("== 1", "!= 0"))
    git_repo.commit("change the assertion")
    seen = cargo_pr(git_repo, monkeypatch, tmp_path, CIWF_BASE=base, CIWF_CHANGED=json.dumps(["src/lib.rs"]))
    assert mutation.cmd_prepare() == 0
    assert mutation.cmd_run() == 0
    diff = seen.read_text(encoding="utf-8")
    assert "+pub fn f() -> i32 {" in diff and "+    1" in diff  # the production code, as new lines
