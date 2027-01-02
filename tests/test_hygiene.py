"""hygiene.yml: the plan, the diff filter, the parsers and the verdict (scripts/ciwf/hygiene.py).

The tools themselves run in fixtures/hygiene, through self-test-hygiene.yml.
"""

import fnmatch
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from ciwf import complexity, hygiene
from ciwf.gha import CiwfError
from gha_expr import condition

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "hygiene.yml"
ACTION = REPO / "actions" / "hygiene" / "action.yml"


def cfg(**over) -> dict:
    base = {"mode": "pr", "checks": set(hygiene.CHECKS), "fork": False}
    base.update(over)
    return base


ALL = ["rust", "python", "js", "go"]


def reasons(p: dict) -> dict[str, str]:
    return {n: c["reason"] for n, c in p["checks"].items() if not c["run"]}


# --- plan ----------------------------------------------------------------------------------------------------------


def test_a_full_run_plans_every_check_of_a_resolved_language():
    p = hygiene.plan(cfg(mode="full"), ALL, None)
    assert p["mode"] == "full"
    assert all(c["run"] for c in p["checks"].values())
    assert p["changed"] is None


def test_a_language_that_is_not_resolved_skips_its_checks_only():
    p = hygiene.plan(cfg(mode="full"), ["python"], None)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture", "deptry", "jscpd", "complexity"}
    assert reasons(p)["shear"] == "rust not selected"


def test_no_language_and_no_source_runs_no_check():
    p = hygiene.plan(cfg(mode="full"), [], None)
    assert not any(c["run"] for c in p["checks"].values())
    assert reasons(p)["jscpd"] == "no source file"


def test_the_cross_language_checks_need_a_source_file_not_a_language():
    """A Java-only or Ruby-only repository still gets jscpd and complexity (lizard reads both languages)."""
    p = hygiene.plan(cfg(mode="full"), [], None, has_source=True)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"jscpd", "complexity"}


def test_checks_input_narrows_the_plan():
    p = hygiene.plan(cfg(mode="full", checks={"vulture"}), ALL, None)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture"}
    assert reasons(p)["knip"] == "knip not in checks"


def test_a_pull_request_runs_a_check_when_the_diff_touches_its_files():
    p = hygiene.plan(cfg(), ALL, ["src/app.py", "README.md"])
    assert p["mode"] == "pr"
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture", "deptry", "jscpd", "complexity"}
    assert reasons(p)["shear"] == "no file it reads changed"
    assert reasons(p)["deadcode"] == "no file it reads changed"


# --- the two policies ----------------------------------------------------------------------------------------------


def legacy(**over) -> dict:
    return cfg(policy="legacy", checks=set(hygiene.LEGACY_CHECKS), **over)


def test_legacy_plans_v3_5s_checks_with_lizard_and_deadcode_in_full_mode_only():
    p = hygiene.plan(legacy(), ALL, ["src/app.py", "main.go"])
    assert list(p["checks"]) == list(hygiene.LEGACY_CHECKS)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture", "deptry", "jscpd", "lizard"}
    assert reasons(p)["deadcode"] == "full mode only"


def test_ratchet_runs_deadcode_on_a_pull_request_that_touches_go_but_never_on_a_fork():
    assert hygiene.plan(cfg(), ALL, ["cmd/a.go"])["checks"]["deadcode"]["run"]
    assert hygiene.plan(cfg(), ALL, ["go.sum"])["checks"]["deadcode"]["run"]
    forked = hygiene.plan(cfg(fork=True), ALL, ["cmd/a.go"])
    assert reasons(forked)["deadcode"] == "a fork's pull request: this check runs the repository's code"


def test_legacy_names_lizard_as_its_own_check_and_knows_no_complexity():
    assert hygiene.parse_names("all", "checks", "legacy") == set(hygiene.LEGACY_CHECKS)
    assert hygiene.parse_names("lizard", "enforce", "legacy") == {"lizard"}
    with pytest.raises(CiwfError, match="unknown check 'complexity'"):
        hygiene.parse_names("complexity", "checks", "legacy")


@pytest.mark.parametrize(
    ("policy", "check", "outcome"),
    [
        ("legacy", "lizard", ("pass", [])),
        ("legacy", "jscpd", ("pass", [])),
        ("ratchet", "jscpd", ("pass", [])),
        ("ratchet", "complexity", ("fail", ["complexity"])),
    ],
)
def test_legacy_lizard_and_jscpd_never_fail_but_ratchet_complexity_can(tmp_path, monkeypatch, policy, check, outcome):
    """Naming a check in `enforce` does not let legacy lizard or jscpd fail the job; ratchet complexity can."""
    monkeypatch.setattr(hygiene.Hygiene, check, lambda self: hygiene.result("ran", count=1))
    planned = {n: {"run": n == check, "reason": ""} for n in hygiene.checks_of(policy)}
    run_cfg = {"root": str(tmp_path), "excludes": [], "work": str(tmp_path / "work"), "policy": policy, "enforce": {check}}
    results, _ = hygiene.execute(run_cfg, {"checks": planned, "changed": None}, files=[])
    assert hygiene.verdict(results) == outcome


def test_legacy_gives_a_release_pr_the_pull_request_rules():
    """v3.5: a changelog-only release PR skips vulture, whatever `enforce` says."""
    assert hygiene.resolve_mode("auto", "pull_request", release_pr=True, policy="legacy") == "pr"
    p = hygiene.plan(legacy(), ALL, ["CHANGELOG.md", ".release-please-manifest.json"])
    assert reasons(p)["vulture"] == "no file it reads changed"


def test_an_unknown_policy_is_an_error():
    with pytest.raises(CiwfError, match="policy must be one of legacy, ratchet, not 'strict'"):
        hygiene.parse_policy("strict")


def test_the_policy_defaults_to_legacy_in_ci(monkeypatch):
    for name in ("CIWF_POLICY", "CIWF_CHECKS", "CIWF_ENFORCE"):
        monkeypatch.delenv(name, raising=False)
    got = hygiene.config_from_env()
    assert (got["policy"], got["checks"]) == ("legacy", set(hygiene.LEGACY_CHECKS))


def test_legacy_keeps_a_pull_requests_vulture_and_knip_findings_in_the_changed_files(hy):
    hy.tools["vulture"] = (
        3,
        "src/a.py:2: unused variable 'x' (100% confidence)\nsrc/b.py:2: unused variable 'y' (100% confidence)\n",
    )
    assert hy(changed=["py/src/b.py"], policy="legacy").vulture()["count"] == 1


def test_legacy_lizard_reports_functions_over_the_cognitive_limit(hy):
    csv = (
        '2,1,9,1,2,"ok@1-2@lz/ok.py","lz/ok.py","ok","ok( a )",1,2,0\n'
        '18,10,72,2,18,"hard@1-18@lz/hard.py","lz/hard.py","hard","hard( xs , ys )",1,18,26\n'
        '5,1,9,1,5,"edge@1-5@lz/e.py","lz/e.py","edge","edge()",1,5,15\n'
    )
    hy.tools["lizard"] = (0, csv)
    h = hy(policy="legacy", lizard_cogc=15)
    r = h.lizard()
    assert (r["status"], r["count"], r["ids"]) == ("ran", 1, ["lizard/cognitive-complexity"])
    (f,) = h.findings["lizard"]
    assert (f["file"], f["line"], f["message"]) == ("lz/hard.py", 1, "hard has cognitive complexity 26 (limit 15)")


def test_a_pr_complexity_change_in_mts_or_cts_calls_for_the_check():
    """The plan asks the backend which files it measures: no second list of extensions."""
    for path in ("web/a.mts", "web/b.cts"):
        assert hygiene.plan(cfg(), ALL, [path])["checks"]["complexity"]["run"], path


@pytest.mark.parametrize(
    ("changed", "runs"),
    [
        (["crates/a/Cargo.toml"], {"shear"}),
        (["Cargo.lock"], {"shear"}),
        (["crates/a/src/lib.rs"], {"shear", "jscpd", "complexity"}),
        (["uv.lock"], {"deptry"}),
        (["pyproject.toml"], {"deptry"}),
        (["web/package.json"], {"knip"}),
        (["web/pnpm-lock.yaml"], {"knip"}),
        (["web/src/app.tsx"], {"knip", "jscpd", "complexity"}),
        (["main.go"], {"deadcode", "jscpd", "complexity"}),
        (["docs/guide.md"], set()),
    ],
)
def test_each_check_reads_its_own_files_in_a_pull_request(changed, runs):
    p = hygiene.plan(cfg(), ALL, changed)
    assert {n for n, c in p["checks"].items() if c["run"]} == runs


def test_a_pull_request_without_a_diff_is_a_full_run():
    p = hygiene.plan(cfg(), ALL, None)
    assert p["mode"] == "full"
    assert "no pull request or merge group diff" in p["why"]
    assert p["checks"]["deadcode"]["run"]


def test_a_fork_skips_every_check_that_runs_repository_code():
    p = hygiene.plan(cfg(mode="full", fork=True), ALL, None)
    assert {n for n, c in p["checks"].items() if not c["run"]} == set(hygiene.TRUSTED_ONLY)
    assert "runs the repository's code" in reasons(p)["knip"]


def test_the_trusted_checks_are_the_ones_that_run_repository_code():
    assert set(hygiene.TRUSTED_ONLY) == {"deptry", "knip", "deadcode"}
    assert set(hygiene.FULL_ONLY) <= set(hygiene.TRUSTED_ONLY)


# --- inputs --------------------------------------------------------------------------------------------------------


def test_names_accept_all_or_a_separated_list():
    assert hygiene.parse_names("all", "enforce") == set(hygiene.CHECKS)
    assert hygiene.parse_names("shear, vulture\nknip", "enforce") == {"shear", "vulture", "knip"}
    assert hygiene.parse_names("", "enforce") == set()


def test_lizard_still_names_the_complexity_check():
    assert hygiene.parse_names("lizard jscpd", "checks") == {"complexity", "jscpd"}


def test_an_unknown_check_name_is_an_error():
    with pytest.raises(CiwfError, match="enforce: unknown check 'sheer'"):
        hygiene.parse_names("shear sheer", "enforce")


@pytest.mark.parametrize(
    ("mode", "event", "want"),
    [
        ("auto", "pull_request", "pr"),
        ("auto", "merge_group", "pr"),
        ("auto", "push", "full"),
        ("auto", "schedule", "full"),
        ("pr", "push", "pr"),
        ("full", "pull_request", "full"),
    ],
)
def test_the_mode_follows_the_event(mode, event, want):
    assert hygiene.resolve_mode(mode, event) == want


def test_a_release_pr_gets_the_full_rules():
    assert hygiene.resolve_mode("auto", "pull_request", release_pr=True) == "full"
    assert hygiene.resolve_mode("pr", "pull_request", release_pr=True) == "pr"


def test_an_unknown_mode_is_an_error():
    with pytest.raises(CiwfError, match="mode must be one of"):
        hygiene.resolve_mode("diff", "push")


def test_config_reads_its_inputs_from_the_environment(monkeypatch):
    for k, v in {
        "CIWF_EVENT": "pull_request",
        "CIWF_ROOT": "svc",
        "CIWF_CHECKS": "shear knip",
        "CIWF_ENFORCE": "shear",
        "CIWF_DRY_RUN": "true",
        "CIWF_SARIF": "true",
        "CIWF_FORK": "true",
        "CIWF_VULTURE_CONFIDENCE": "80",
        "CIWF_EXCLUDE_PATHS": "gen/*\n# comment",
    }.items():
        monkeypatch.setenv(k, v)
    c = hygiene.config_from_env()
    assert (c["root"], c["checks"], c["enforce"], c["dry_run"], c["fork"]) == ("svc", {"shear", "knip"}, {"shear"}, True, True)
    assert c["vulture_confidence"] == 80
    assert c["excludes"] == ["gen/*"]
    assert not c["sarif"], "a pull request saves no SARIF"


@pytest.mark.parametrize(("name", "value"), [("CIWF_VULTURE_CONFIDENCE", "101"), ("CIWF_LIZARD_COGC", "many")])
def test_config_rejects_a_bad_number(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(CiwfError):
        hygiene.config_from_env()


# --- project directories and the diff filter -----------------------------------------------------------------------


def test_every_manifest_is_a_project_unless_a_covering_one_holds_it():
    files = ["Cargo.toml", "crates/a/Cargo.toml", "tools/x/Cargo.toml", "README.md"]
    assert hygiene.project_dirs(files, "Cargo.toml") == [".", "crates/a", "tools/x"]
    assert hygiene.project_dirs(files, "Cargo.toml", lambda o, d: o == ".") == ["."]
    assert hygiene.project_dirs(files, "Cargo.toml", lambda o, d: o == "crates/a") == [".", "crates/a", "tools/x"]
    assert hygiene.project_dirs(["app/pyproject.toml", "app-extra/pyproject.toml"], "pyproject.toml") == ["app", "app-extra"]


def test_a_root_manifest_does_not_hide_a_nested_project_it_does_not_cover():
    """A tooling pyproject.toml or go.mod at the root leaves services/api its own project."""
    files = ["pyproject.toml", "services/api/pyproject.toml", "go.mod", "svc/go.mod"]
    assert hygiene.project_dirs(files, "pyproject.toml") == [".", "services/api"]
    assert hygiene.project_dirs(files, "go.mod") == [".", "svc"]


def test_a_changed_file_touches_its_nearest_project_only():
    dirs = [".", "tools/site"]
    assert hygiene.touched_dirs(dirs, None) == {".", "tools/site"}
    assert hygiene.touched_dirs(dirs, ["tools/site/src/a.rs"]) == {"tools/site"}
    assert hygiene.touched_dirs(dirs, ["src/lib.rs", "tools/site/Cargo.toml"]) == {".", "tools/site"}
    assert hygiene.touched_dirs(dirs, ["README.md"]) == {"."}  # the raw mapping; each check filters first
    assert hygiene.touched_dirs(["crates/a"], ["crates/ab/x.rs", "README.md"]) == set()


@pytest.mark.parametrize(
    ("patterns", "rel", "want"),
    [
        (["crates/*"], "crates/a", True),
        (["crates/*"], "crates/a/fuzz", False),
        (["crates/**"], "crates/a/fuzz", True),
        (["packages/*", "!packages/legacy"], "packages/legacy", False),
        (["packages/*", "!packages/legacy"], "packages/app", True),
        (["./apps/*/"], "apps/web", True),
        (["packages/*"], "tools/site", False),
    ],
)
def test_workspace_globs_keep_a_star_inside_one_segment(patterns, rel, want):
    assert hygiene.workspace_match(patterns, rel) is want


def test_an_npm_workspace_covers_only_the_packages_it_lists(hy, tmp_path):
    (tmp_path / "package.json").write_text('{"workspaces": ["packages/*"]}', encoding="utf-8")
    h = hy(files=[])
    assert h.js_member(".", "packages/app") and not h.js_member(".", "tools/site")
    (tmp_path / "package.json").write_text('{"workspaces": {"packages": ["apps/*"]}}', encoding="utf-8")
    assert h.js_member(".", "apps/web")


def test_a_pnpm_workspace_file_lists_its_packages(hy, tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pnpm-workspace.yaml").write_text(
        "packages:\n  - 'packages/*'\n  - \"!packages/old\" # skipped\ncatalog:\n  x: 1\n", encoding="utf-8"
    )
    h = hy(files=[])
    assert h.js_member(".", "packages/app")
    assert not h.js_member(".", "packages/old")
    assert not h.js_member(".", "tools/site")


def test_a_crate_under_a_member_is_its_own_project(hy, tmp_path):
    (tmp_path / "Cargo.toml").write_text("[workspace]\nmembers = ['crates/*']\n", encoding="utf-8")
    h = hy(files=[])
    assert h.cargo_member(".", "crates/a") and not h.cargo_member(".", "crates/a/fuzz")


def test_a_nested_crate_change_does_not_select_the_root_crate(hy, tmp_path):
    hy.tools["cargo-shear"] = (1, json.dumps(SHEAR))
    files = ["Cargo.toml", "tools/x/Cargo.toml"]
    r = hy(changed=["tools/x/src/lib.rs"], files=files).shear()
    assert r["count"] == 1, "only tools/x runs"


def test_a_root_requirements_project_keeps_its_src_next_to_a_nested_pyproject(hy, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tools").mkdir()
    hy.tools["vulture"] = (3, "src/a.py:2: unused variable 'x' (100% confidence)\n")
    h = hy(files=["requirements.txt", "src/a.py", "tools/pyproject.toml"], vulture_paths="src")
    assert h.vulture()["count"] == 1


def f(file: str, also: str = "") -> dict:
    return hygiene.finding("r", file, 1, "m", also=also)


def test_a_pull_request_keeps_findings_in_changed_files_only():
    found = [f("a.py"), f("b.py"), f("c.py", also="a.py"), f("package.json")]
    assert [x["file"] for x in hygiene.keep_changed(found, ["a.py"])] == ["a.py", "c.py"]
    assert hygiene.keep_changed(found, ["web/src/app.ts"]) == []
    assert hygiene.keep_changed(found, None) == found


def test_excluded_paths_are_repository_relative_and_findings_root_relative():
    found = [f("src/generated/a.py"), f("src/a.py")]
    assert [x["file"] for x in hygiene.drop_excluded(found, ["svc/src/generated/*"], "svc")] == ["src/a.py"]
    assert hygiene.drop_excluded(found, ["svc/src/generated/*"]) == found


# --- git -----------------------------------------------------------------------------------------------------------


def test_changed_paths_of_a_pull_request_come_from_the_test_merge_commit(git_repo):
    git_repo.write("a.txt", "a")
    git_repo.write("keep.txt", "k")
    git_repo.commit()
    git_repo.git("checkout", "-q", "-b", "feature")
    git_repo.write("src/new.py", "x")
    git_repo.git("rm", "-q", "keep.txt")
    git_repo.commit()
    git_repo.git("checkout", "-q", "main")
    git_repo.write("other.txt", "o")
    git_repo.commit()
    git_repo.git("merge", "-q", "--no-ff", "-m", "merge", "feature")
    assert sorted(hygiene.changed_paths("pull_request") or []) == ["keep.txt", "src/new.py"]
    assert hygiene.changed_paths("push") is None


def test_an_exact_head_pull_request_diffs_its_own_changes_from_the_base(git_repo):
    git_repo.write("a.txt", "a")
    git_repo.write("keep.txt", "k")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "-b", "feature")
    git_repo.write("src/new.py", "x")
    git_repo.git("rm", "-q", "keep.txt")
    git_repo.commit()
    git_repo.write("src/second.py", "y")
    git_repo.commit()
    git_repo.git("checkout", "-q", "main")
    git_repo.write("other.txt", "o")
    git_repo.commit()
    main = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "feature")
    # The PR base moved past the fork point: base...HEAD leaves main's own change out.
    want = ["keep.txt", "src/new.py", "src/second.py"]
    assert sorted(hygiene.changed_paths("pull_request", pr_base=main) or []) == want
    assert sorted(hygiene.changed_paths("pull_request", pr_base=base) or []) == want
    assert hygiene.changed_paths("pull_request", pr_base="0" * 40) is None


def test_a_pull_request_without_a_merge_commit_has_no_diff(git_repo):
    git_repo.write("a.txt", "a")
    git_repo.commit()
    assert hygiene.changed_paths("pull_request") is None
    assert hygiene.changed_paths("merge_group", "0" * 40) is None


def test_changed_paths_of_a_merge_group_diff_from_its_base(git_repo):
    git_repo.write("a.txt", "a")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("b.txt", "b")
    git_repo.commit()
    assert hygiene.changed_paths("merge_group", base) == ["b.txt"]


# --- parsers -------------------------------------------------------------------------------------------------------

SHEAR = {
    "summary": {"errors": 1, "warnings": 1, "fixed": 0},
    "findings": [
        {"code": "shear/unused_dependency", "severity": "error", "message": "unused dependency `itoa`", "file": "Cargo.toml",
         "location": {"offset": 83, "length": 4}},
        {"code": "shear/misplaced", "severity": "warning", "message": "move it", "file": "Cargo.toml"},
    ],
}  # fmt: skip


def test_shear_findings_are_the_errors_with_a_line_from_the_offset(tmp_path):
    out = tmp_path / "shear.json"
    out.write_text(json.dumps(SHEAR), encoding="utf-8")
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text("[package]\n" + "x" * 72 + "\n[dependencies]\nitoa = '1'\n", encoding="utf-8")
    found = hygiene.parse_shear(str(out), lambda p: f"crate/{p}", lambda p: str(tmp_path / p))
    assert [(x["rule"], x["file"], x["line"]) for x in found] == [("shear/unused_dependency", "crate/Cargo.toml", 3)]


def test_vulture_lines_become_findings(tmp_path):
    out = tmp_path / "v.txt"
    out.write_text(
        "src/pkg/__init__.py:1: unused variable 'event' (100% confidence)\n"
        "src/pkg/__init__.py:7: unreachable code after 'return' (100% confidence)\n"
        "noise that is not a finding\n",
        encoding="utf-8",
    )
    found = hygiene.parse_vulture(str(out), lambda p: f"py/{p}")
    assert [(x["rule"], x["file"], x["line"]) for x in found] == [
        ("vulture/unused-variable", "py/src/pkg/__init__.py", 1),
        ("vulture/unreachable-code", "py/src/pkg/__init__.py", 7),
    ]


def test_deptry_issues_become_findings_in_the_manifest(tmp_path):
    out = tmp_path / "d.json"
    issue = {"error": {"code": "DEP002", "message": "'packaging' defined as a dependency but not used"}, "module": "packaging",
             "location": {"file": "pyproject.toml", "line": None, "column": None}}  # fmt: skip
    out.write_text(json.dumps([issue]), encoding="utf-8")
    (x,) = hygiene.parse_deptry(str(out), lambda p: p)
    assert (x["rule"], x["file"], x["line"]) == ("deptry/DEP002", "pyproject.toml", 1)


KNIP = {
    "issues": [
        {"file": "src/dead.ts", "dependencies": [], "exports": [], "files": [{"name": "src/dead.ts"}],
         "enumMembers": {}},
        {"file": "package.json", "dependencies": [{"name": "ms", "line": 8, "col": 6, "pos": 138}], "files": []},
        {"file": "src/a.ts", "exports": [{"name": "unusedFn", "line": 3}], "enumMembers": {"Color": [{"name": "Red", "line": 9}]}},
    ],
}  # fmt: skip


def test_knip_issues_become_findings_per_type(tmp_path):
    out = tmp_path / "k.json"
    out.write_text(json.dumps(KNIP), encoding="utf-8")
    found = hygiene.parse_knip(str(out), lambda p: f"web/{p}")
    assert [(x["rule"], x["file"], x["line"]) for x in found] == [
        ("knip/files", "web/src/dead.ts", 1),
        ("knip/dependencies", "web/package.json", 8),
        ("knip/exports", "web/src/a.ts", 3),
        ("knip/enumMembers", "web/src/a.ts", 9),
    ]


def test_deadcode_findings_skip_generated_functions(tmp_path):
    out = tmp_path / "g.json"
    funcs = [
        {"Name": "unused", "Position": {"File": "main.go", "Line": 11, "Col": 6}, "Generated": False},
        {"Name": "gen", "Position": {"File": "gen.go", "Line": 2, "Col": 6}, "Generated": True},
    ]
    out.write_text(json.dumps([{"Name": "main", "Path": "example.com/m", "Funcs": funcs}]), encoding="utf-8")
    assert [(x["file"], x["line"]) for x in hygiene.parse_deadcode(str(out), lambda p: p)] == [("main.go", 11)]


@pytest.mark.parametrize("text", ["", "null", "[]"])
def test_deadcode_with_nothing_to_report_is_clean(tmp_path, text):
    out = tmp_path / "g.json"
    out.write_text(text, encoding="utf-8")
    assert hygiene.parse_deadcode(str(out), lambda p: p) == []


def test_jscpd_clones_count_on_either_side(tmp_path):
    out = tmp_path / "j.json"
    clone = {"firstFile": {"name": "a.py", "start": 4}, "secondFile": {"name": "b.py", "start": 9}, "lines": 12, "tokens": 69}
    out.write_text(json.dumps({"duplicates": [clone]}), encoding="utf-8")
    (x,) = hygiene.parse_jscpd(str(out), lambda p: p)
    assert (x["file"], x["line"], x["also"]) == ("a.py", 4, "b.py")
    assert hygiene.keep_changed([x], ["b.py"]) == [x]
    assert hygiene.keep_changed([x], ["c.py"]) == []


# --- running a check -----------------------------------------------------------------------------------------------


@pytest.fixture
def hy(tmp_path, monkeypatch):
    """A Hygiene over a tiny tree whose tool runs are faked: `tools[name] = (exit code, stdout text)`."""
    (tmp_path / "py" / "src").mkdir(parents=True)
    (tmp_path / "py" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "rs").mkdir()
    (tmp_path / "rs" / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    tools: dict[str, tuple[int, str]] = {}

    def fake_run(cmd, *, cwd=None, stdout=None, **_):
        rc, text = tools.get(cmd[0], (127, ""))
        if stdout:
            Path(stdout).write_text(text, encoding="utf-8")
        return rc

    monkeypatch.setattr(hygiene, "run", fake_run)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")
    base = {"root": ".", "excludes": [], "work": str(tmp_path / "work"), "vulture_paths": "src missing", "vulture_whitelist": "",
            "vulture_confidence": 100}  # fmt: skip
    default_files = ["py/pyproject.toml", "py/src/a.py", "rs/Cargo.toml"]

    class Harness:
        def __init__(self) -> None:
            self.tools = tools

        def __call__(self, changed: list[str] | None = None, files: list[str] | None = None, **over) -> hygiene.Hygiene:
            return hygiene.Hygiene({**base, **over}, {"changed": changed}, files if files is not None else default_files)

    return Harness()


def test_a_vulture_finding_is_reported_with_its_project_path(hy):
    hy.tools["vulture"] = (3, "src/a.py:2: unused variable 'x' (100% confidence)\n")
    r = hy().vulture()
    assert (r["status"], r["count"], r["ids"]) == ("ran", 1, ["vulture/unused-variable"])


def test_vulture_is_clean_when_the_tool_is(hy):
    hy.tools["vulture"] = (0, "")
    assert hy().vulture()["count"] == 0


@pytest.mark.parametrize("rc", [1, 2, 127])
def test_an_unexpected_exit_code_is_an_error_not_a_pass(hy, rc):
    hy.tools["vulture"] = (rc, "")
    r = hy().vulture()
    assert r["status"] == "error"
    assert f"exited {rc}" in r["reason"]


def test_vulture_without_src_is_empty(hy, tmp_path):
    (tmp_path / "py" / "src").rmdir()
    assert hy().vulture()["status"] == "empty"


def test_a_missing_whitelist_is_an_error(hy):
    r = hy(vulture_whitelist="nope.py").vulture()
    assert (r["status"], r["reason"]) == ("error", "vulture-whitelist 'nope.py' is not a file under root")


def test_a_pull_request_counts_vulture_findings_in_every_file_not_only_the_changed_ones(hy):
    """Without a base to compare with, every finding counts: the changed-file filter is gone."""
    hy.tools["vulture"] = (
        3,
        "src/a.py:2: unused variable 'x' (100% confidence)\nsrc/b.py:2: unused variable 'y' (100% confidence)\n",
    )
    assert hy(changed=["py/src/b.py"]).vulture()["count"] == 2


def test_a_pull_request_fails_only_on_dead_code_its_base_lacks_following_renames(hy, monkeypatch):
    h = hy(changed=["py/src/new.py"])
    h.base, h.renames = "b" * 40, {"py/src/old.py": "py/src/new.py"}
    on_base = [hygiene.finding("vulture/unused-function", "py/src/old.py", 9, "unused function 'kept' (60% confidence)")]
    monkeypatch.setattr(h, "on_base", lambda name: (hygiene.result("ran", 1, on_base), on_base))
    found = [
        hygiene.finding("vulture/unused-function", "py/src/new.py", 3, "unused function 'kept' (60% confidence)"),
        hygiene.finding("vulture/unused-function", "py/src/new.py", 7, "unused function 'fresh' (60% confidence)"),
    ]
    r = h.done("vulture", found)
    assert r["count"] == 1 and h.findings["vulture"][0]["message"].startswith("unused function 'fresh'")
    assert [f["line"] for f in h.legacy["vulture"]] == [3]


def test_a_base_that_cannot_run_the_check_is_an_error_not_a_pass(hy, monkeypatch):
    h = hy(changed=["py/src/a.py"])
    h.base = "b" * 40
    monkeypatch.setattr(h, "on_base", lambda name: (hygiene.result("error", reason="vulture exited 2 in ."), []))
    r = h.done("vulture", [hygiene.finding("vulture/unused-function", "py/src/a.py", 1, "unused function 'f'")])
    assert (r["status"], r["reason"]) == ("error", f"on the base {'b' * 12}: vulture exited 2 in .")


def test_shear_needs_cargo(hy, monkeypatch):
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: None)
    r = hy().shear()
    assert r["status"] == "error"
    assert "cargo" in r["reason"]


def test_shear_reports_each_manifest_finding(hy):
    hy.tools["cargo-shear"] = (1, json.dumps(SHEAR))
    r = hy().shear()
    assert (r["status"], r["count"]) == ("ran", 1)


def test_unreadable_tool_output_is_an_error(hy):
    hy.tools["cargo-shear"] = (1, "not json")
    assert hy().shear()["status"] == "error"


def test_deptry_without_a_lock_is_empty(hy):
    r = hy().deptry()
    assert r["status"] == "empty"
    assert "uv.lock" in r["reason"]


# --- verdict, SARIF ------------------------------------------------------------------------------------------------


def res(status="ran", count=0, report_only=True) -> dict:
    return {"status": status, "count": count, "ids": [], "reason": "", "report_only": report_only}


def test_findings_in_checks_nobody_enforces_pass():
    assert hygiene.verdict({"shear": res(count=3), "knip": res(count=1)}) == ("pass", [])


def test_an_enforced_finding_fails_and_names_the_check():
    assert hygiene.verdict({"shear": res(count=1, report_only=False), "knip": res(count=1)}) == ("fail", ["shear"])


def test_an_enforced_tool_error_is_an_error_but_an_unenforced_one_is_not():
    assert hygiene.verdict({"shear": res("error", report_only=False)}) == ("error", ["shear"])
    assert hygiene.verdict({"shear": res("error"), "knip": res()}) == ("pass", [])


def test_a_clean_enforced_check_passes_and_nothing_run_is_empty():
    assert hygiene.verdict({"shear": res(report_only=False)}) == ("pass", [])
    assert hygiene.verdict({"shear": res("skipped"), "knip": res("empty")}) == ("empty", [])


def test_sarif_carries_the_rule_the_location_and_the_level():
    doc = hygiene.sarif("shear", [hygiene.finding("shear/unused_dependency", "Cargo.toml", 8, "unused")], "warning", "svc")
    (run,) = doc["runs"]
    assert doc["version"] == "2.1.0"
    assert run["tool"]["driver"] == {"name": "shear", "rules": [{"id": "shear/unused_dependency"}]}
    (r,) = run["results"]
    assert r["level"] == "warning"
    assert r["locations"][0]["physicalLocation"] == {"artifactLocation": {"uri": "svc/Cargo.toml"}, "region": {"startLine": 8}}


def test_js_install_follows_the_lockfile(tmp_path):
    assert hygiene.js_install(str(tmp_path)) is None
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    cmd = hygiene.js_install(str(tmp_path))
    assert cmd and cmd[0] == "pnpm" and "--ignore-scripts" in cmd and "--frozen-lockfile" in cmd


# --- the workflow and the action ------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def action_step(action: dict, name: str) -> dict:
    return next(s for s in action["runs"]["steps"] if s.get("name") == f"hygiene / {name}")


def test_every_variable_the_module_reads_is_set_by_the_step_that_runs_it(action):
    source = (REPO / "scripts" / "ciwf" / "hygiene.py").read_text(encoding="utf-8")
    # CIWF_SARIF_DIR is exported in the run block; CIWF_LOCAL_BASE is the local diff's base, never set in CI.
    read = set(re.findall(r'"(CIWF_[A-Z_]+)"', source)) - {"CIWF_SARIF_DIR", "CIWF_LOCAL_BASE"}
    for name in ("plan", "check"):
        env = {k for k in action_step(action, name)["env"] if k.startswith("CIWF_")} - {"CIWF_SCRIPTS"}
        assert env <= read, (name, env - read)
    assert read <= set(action_step(action, "check")["env"])


def test_every_input_reaches_the_job(workflow):
    inputs = set(workflow[True]["workflow_call"]["inputs"])
    text = WORKFLOW.read_text(encoding="utf-8")
    used = set(re.findall(r"inputs\.([a-z-]+)", text))
    assert inputs == used


@pytest.mark.parametrize(("name", "task"), [("hygiene.yml", "hygiene-install"), ("package.yml", "package-contents-install")])
def test_the_local_bootstrap_resolves_as_of_the_ci_cutoff(name, task):
    """taskfiles/hygiene.yml's and package.yml's `uv tool install` get the same --exclude-newer as CI's installs."""
    tasks = yaml.safe_load((REPO / "taskfiles" / name).read_text(encoding="utf-8"))
    (install,) = tasks["tasks"][task]["cmds"]
    cutoff = re.search(r'--exclude-newer "([^"{}]+)"', install)
    assert cutoff and cutoff[1] == complexity.PINS["UV_EXCLUDE_NEWER"]


@pytest.mark.skipif(shutil.which("task") is None, reason="Task is not installed")
def test_a_cli_variable_cannot_move_the_bootstrap_cutoff(tmp_path):
    """Task lets `NAME=value` on the command line replace a global var; the cutoff is inline, so none applies."""
    (tmp_path / "hygiene.yml").write_text((REPO / "taskfiles/hygiene.yml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "Taskfile.yml").write_text(
        "version: '3.55'\nincludes:\n  hygiene:\n    taskfile: ./hygiene.yml\n    flatten: true\n", encoding="utf-8"
    )
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    env.pop("CIWF_HYGIENE", None)
    overrides = ["CIWF_EXCLUDE_NEWER=2099-01-01T00:00:00Z", "UV_EXCLUDE_NEWER=2099-01-01"]
    for via in ([], ["-t", "hygiene.yml"]):  # through the include, and the shared file run directly
        run = subprocess.run(
            ["task", "--dry", *via, "hygiene:staged", *overrides],
            cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert run.returncode == 0, run.stderr
        assert f'--exclude-newer "{complexity.PINS["UV_EXCLUDE_NEWER"]}"' in run.stdout + run.stderr, via
        assert "2099" not in run.stdout + run.stderr, via


def test_lint_yml_runs_hygiene_and_not_past_the_cargo_target_guard():
    lint = yaml.safe_load((REPO / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8"))
    (step,) = [s for s in lint["jobs"]["lint"]["steps"] if str(s.get("uses", "")).endswith("actions/hygiene")]
    ctx = {"inputs.hygiene": "complexity", "matrix.group": "lint"}
    assert condition(step["if"], ctx)
    assert not condition(step["if"], ctx | {"steps.guard.outputs.blocked": "true"})


def test_hygiene_yml_defaults_to_the_legacy_policy(workflow):
    assert workflow[True]["workflow_call"]["inputs"]["policy"]["default"] == "legacy"


def test_the_action_pins_are_the_local_pins(action):
    """Renovate bumps the action's env; the local tasks read complexity.PINS."""
    env = {**action_step(action, "install tools")["env"], **action_step(action, "check")["env"]}
    assert {k: str(env[k]) for k in complexity.PINS} == complexity.PINS
    for name in ("CARGO_SHEAR", "BIOME"):
        assert re.fullmatch(r"[0-9a-f]{64}", str(env[f"{name}_SHA256_X64"])), name
        assert re.fullmatch(r"[0-9a-f]{64}", str(env[f"{name}_SHA256_ARM64"])), name
    for name in ("CARGO_SHEAR", "VULTURE", "DEPTRY", "LIZARD", "COMPLEXIPY", "KNIP", "JSCPD", "DEADCODE", "GOCOGNIT", "BIOME"):
        assert re.fullmatch(r"v?\d+\.\d+(\.\d+)?", str(env[f"{name}_VERSION"])), name
    assert "NPM_BEFORE" in env


def test_the_biome_pin_is_the_one_lint_yml_installs(action):
    lint = yaml.safe_load((REPO / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8"))
    assert action_step(action, "install tools")["env"]["BIOME_VERSION"] == lint["env"]["BIOME_VERSION"]


def test_the_job_asks_for_no_permission_beyond_reading_and_installs_no_script(workflow, action):
    assert workflow["permissions"] == {}
    assert workflow["jobs"]["check"]["permissions"] == {"contents": "read"}
    assert "--ignore-scripts" in action_step(action, "install tools")["run"]
    assert "secrets" not in WORKFLOW.read_text(encoding="utf-8").split("jobs:", 1)[1]


def test_the_checkouts_do_not_persist_credentials(workflow):
    steps = workflow["jobs"]["check"]["steps"]
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts and all(c["with"]["persist-credentials"] is False for c in checkouts)


def test_the_ignore_list_for_generated_code_is_a_glob_list():
    assert "**/node_modules/**" in hygiene.JSCPD_IGNORE
    assert "**/*.pb.go" in hygiene.JSCPD_IGNORE
    assert all(g.startswith("**/") for g in hygiene.JSCPD_IGNORE)


def test_the_workflow_outputs_are_the_action_outputs(workflow, action):
    outputs = {k for k in workflow["jobs"]["check"]["outputs"] if k != "cache"}
    assert outputs == set(action["outputs"])


def test_vulture_reads_the_size_suffix_of_sort_by_size(tmp_path):
    out = tmp_path / "v.txt"
    out.write_text("src/a.py:2: unused function 'f' (100% confidence, 3 lines)\n", encoding="utf-8")
    (x,) = hygiene.parse_vulture(str(out), lambda p: p)
    assert (x["rule"], x["line"]) == ("vulture/unused-function", 2)


def test_knip_owner_lists_are_not_findings(tmp_path):
    out = tmp_path / "k.json"
    row = {"file": "src/a.ts", "owners": [{"name": "@team"}], "exports": [{"name": "x", "line": 2}]}
    out.write_text(json.dumps({"issues": [row]}), encoding="utf-8")
    assert [x["rule"] for x in hygiene.parse_knip(str(out), lambda p: p)] == ["knip/exports"]


def test_vulture_exit_3_without_a_readable_finding_is_an_error(hy):
    hy.tools["vulture"] = (3, "something unexpected\n")
    assert hy().vulture()["status"] == "error"


def test_vulture_scans_the_root_of_a_project_without_a_pyproject(hy, tmp_path):
    (tmp_path / "py" / "pyproject.toml").unlink()
    (tmp_path / "src").mkdir()
    hy.tools["vulture"] = (3, "src/a.py:2: unused variable 'x' (100% confidence)\n")
    r = hy(files=["src/a.py"]).vulture()
    assert (r["status"], r["count"]) == ("ran", 1)


def test_a_pull_request_runs_shear_only_in_projects_it_touches(hy):
    hy.tools["cargo-shear"] = (1, json.dumps(SHEAR))
    assert hy(changed=["py/src/a.py"]).shear()["status"] == "empty"
    assert hy(changed=["rs/src/lib.rs"]).shear()["count"] == 1


def test_shear_runs_a_crate_outside_the_workspace_next_to_the_root(hy, tmp_path):
    members = "members = ['rs', 'crates/*']\nexclude = ['crates/old']\n"
    (tmp_path / "Cargo.toml").write_text(f"[workspace]\n{members}", encoding="utf-8")
    hy.tools["cargo-shear"] = (1, json.dumps(SHEAR))
    h = hy(files=["Cargo.toml", "rs/Cargo.toml", "crates/a/Cargo.toml", "crates/old/Cargo.toml", "other/Cargo.toml"])
    assert [h.cargo_member(".", d) for d in ("rs", "crates/a", "crates/old", "other")] == [True, True, False, False]
    r = h.shear()
    assert (r["status"], r["count"]) == ("ran", 3), "the workspace root, the excluded crate and the loose crate each run once"


def test_a_root_changelog_does_not_touch_a_nested_crate_or_project():
    """Only a check's own files select its projects, so a CHANGELOG.md beside the crate never pulls the root in."""
    dirs = [".", "tools/x"]
    changed = ["tools/x/src/lib.rs", "CHANGELOG.md"]
    shear = hygiene.own_files(changed, hygiene.SHEAR_SUFFIXES, hygiene.SHEAR_NAMES)
    assert hygiene.touched_dirs(dirs, shear) == {"tools/x"}
    deptry = hygiene.own_files(["tools/x/a.py", "README.md", "uv.lock"], hygiene.DEPTRY_SUFFIXES, hygiene.DEPTRY_NAMES)
    assert hygiene.touched_dirs(dirs, deptry) == {".", "tools/x"}
    assert hygiene.own_files(None, hygiene.SHEAR_SUFFIXES, hygiene.SHEAR_NAMES) is None
    assert hygiene.touched_dirs(dirs, hygiene.own_files(["README.md"], hygiene.SHEAR_SUFFIXES, hygiene.SHEAR_NAMES)) == set()


# --- diff rules against a real base --------------------------------------------------------------------------------


def test_the_diff_follows_renames_and_names_its_base(git_repo):
    git_repo.write("src/old.py", "x = 1\n" * 20)
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("mv", "src/old.py", "src/new.py")
    git_repo.write("src/add.py", "y = 2\n")
    git_repo.commit()
    d = hygiene.diff_of("merge_group", base)
    assert d is not None
    assert (d["base"], sorted(d["changed"]), d["renames"]) == (base, ["src/add.py", "src/new.py", "src/old.py"],
                                                                {"src/old.py": "src/new.py"})  # fmt: skip


def test_the_staged_diff_is_the_index_against_head_and_the_local_one_counts_untracked_files(git_repo):
    git_repo.write("a.py", "a = 1\n")
    git_repo.commit()
    git_repo.write("a.py", "a = 2\n")
    git_repo.git("add", "a.py")
    git_repo.write("untracked.py", "u = 1\n")
    staged = hygiene.diff_of("staged")
    assert staged is not None and staged["changed"] == ["a.py"]
    git_repo.git("branch", "-q", "base")
    local = hygiene.diff_of("local", local_base="base")
    assert local is not None and sorted(local["changed"]) == ["a.py", "untracked.py"]


def test_the_first_commit_is_staged_against_the_empty_tree(git_repo):
    git_repo.write("a.py", "a = 1\n")
    git_repo.git("add", "a.py")
    assert hygiene.diff_of("staged") == {"base": hygiene.EMPTY_TREE, "changed": ["a.py"], "renames": {}}


def vulture_cfg(work: Path) -> dict:
    return {"root": ".", "excludes": [], "work": str(work), "vulture_paths": "src", "vulture_whitelist": "",
            "vulture_confidence": 60, "lizard_cogc": 15}  # fmt: skip


def test_a_pull_request_that_deletes_the_last_caller_fails_on_the_function_it_left_dead(git_repo, monkeypatch, tmp_path_factory):
    """The dead function sits in a file the PR did not change: only the comparison with the base catches it."""
    git_repo.write("pyproject.toml", "[project]\nname = 'x'\n")
    git_repo.write("src/lib.py", "def helper():\n    return 1\n\n\ndef old():\n    return 2\n")
    git_repo.write("src/app.py", "from lib import helper\n\nhelper()\n")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("src/app.py", "print(1)\n")
    git_repo.commit()

    def fake_vulture(cmd, *, cwd: str = ".", stdout: str = "", **_):
        lines = ["src/lib.py:5: unused function 'old' (60% confidence)"]
        if "helper()" not in Path(cwd, "src", "app.py").read_text(encoding="utf-8"):
            lines.append("src/lib.py:1: unused function 'helper' (60% confidence)")
        Path(stdout).write_text("\n".join(lines) + "\n", encoding="utf-8")
        return 3

    monkeypatch.setattr(hygiene, "run", fake_vulture)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")
    files = hygiene.languages.list_files(".", [])
    hy = hygiene.Hygiene(vulture_cfg(tmp_path_factory.mktemp("work")), {"changed": ["src/app.py"], "base": base}, files)
    try:
        r = hy.vulture()
    finally:
        hy.close()
    assert (r["status"], r["count"]) == ("ran", 1)
    assert hy.findings["vulture"][0]["message"] == "unused function 'helper' (60% confidence)"
    assert [f["message"] for f in hy.legacy["vulture"]] == ["unused function 'old' (60% confidence)"]
    assert "base-tree" not in git_repo.git("worktree", "list")


def fake_complexipy(cmd, *, cwd: str = ".", **_):
    """complexipy, reading each function's score from a `# cc N` comment on its `def` line."""
    out = cmd[cmd.index("--output") + 1]
    rows = []
    for path in [a for a in cmd if a.endswith(".py")]:
        for no, line in enumerate(Path(cwd, path).read_text(encoding="utf-8").splitlines(), 1):
            if m := re.match(r"def (\w+)\(.*# cc (\d+)", line):
                rows.append({"path": path, "function_name": m[1], "line_start": no, "complexity": int(m[2])})
    Path(out).write_text(json.dumps(rows), encoding="utf-8")
    return 0


def py(**scores: int) -> str:
    return "".join(f"def {name}():  # cc {score}\n    pass\n\n\n" for name, score in scores.items())


def test_a_pull_request_fails_a_new_or_worse_function_and_warns_on_an_unchanged_or_lower_one(
    git_repo, monkeypatch, tmp_path_factory
):
    git_repo.write("src/a.py", py(legacy=20, worse=17, lower=22, fine=3))
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("mv", "src/a.py", "src/b.py")
    git_repo.write("src/b.py", py(legacy=20, worse=19, lower=18, fine=3, fresh=16))
    git_repo.commit()
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    p = {"changed": ["src/a.py", "src/b.py"], "base": base, "renames": {"src/a.py": "src/b.py"},
         "complexity_tools": {"python": "complexipy"}}  # fmt: skip
    hy = hygiene.Hygiene(vulture_cfg(tmp_path_factory.mktemp("work")), p, ["src/b.py"])
    r = hy.complexity()
    assert (r["status"], r["count"], r["ids"]) == ("ran", 2, ["complexity/complexipy"])
    assert sorted(f["message"] for f in hy.findings["complexity"]) == [
        "fresh has cognitive complexity 16 (limit 15): new over the limit",
        "worse has cognitive complexity 19 (limit 15): rose from 17",
    ]
    assert sorted(f["message"].split(": ")[1] for f in hy.legacy["complexity"]) == ["lowered from 22", "unchanged"]
    assert hy.coverage == {"python": "complexipy"}


def test_a_full_run_judges_complexity_against_the_committed_baseline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(py(allowed=20, above=18, missing=16), encoding="utf-8")
    complexity.write_baseline(str(tmp_path / complexity.BASELINE), {"src/a.py::allowed": 20, "src/a.py::above": 17,
                              "src/gone.py::old": 30}, 15, [])  # fmt: skip
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    hy = hygiene.Hygiene(vulture_cfg(tmp_path / "work"), {"changed": None, "complexity_tools": {"python": "complexipy"}},
                         ["src/a.py"])  # fmt: skip
    r = hy.complexity()
    assert r["count"] == 2
    assert sorted(f["message"].split(": ")[1] for f in hy.findings["complexity"]) == [
        "above its baseline 17",
        "not in the baseline",
    ]
    assert hy.prune == [{"key": "src/gone.py::old", "why": "gone"}]


def run_finish(tmp_path, monkeypatch, capsys, report_only: bool) -> tuple[int, str, str]:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    cfg = {"root": ".", "sarif": False, "dry_run": False, "lizard_cogc": 15, "work": str(tmp_path / "work")}
    hy = hygiene.Hygiene(cfg, {"changed": None}, [])
    found = [
        hygiene.finding("complexity/lizard", "src/a.rs", 4, "hard has cognitive complexity 30 (limit 15): not in the baseline")
    ]
    hy.findings["complexity"] = found
    results = {n: hygiene.result(reason="not in checks") for n in hygiene.CHECKS}
    results["complexity"] = {**hygiene.result("ran", 1, found), "report_only": report_only}
    rc = hygiene.finish(cfg, {"mode": "full", "why": "full scan", "languages": ["rust"]}, results, hy)
    return rc, (tmp_path / "summary.md").read_text(encoding="utf-8"), capsys.readouterr().out


def test_warn_mode_puts_the_finding_in_the_summary_and_passes(tmp_path, monkeypatch, capsys):
    rc, summary, out = run_finish(tmp_path, monkeypatch, capsys, report_only=True)
    assert rc == 0
    assert "| complexity | `src/a.rs:4` | hard has cognitive complexity 30" in summary
    assert "::warning file=src/a.rs,line=4::complexity/lizard: hard has" in out
    assert "verdict=pass" in (tmp_path / "out").read_text(encoding="utf-8")


def test_enforce_mode_fails_the_job_on_the_same_finding(tmp_path, monkeypatch, capsys):
    rc, _, out = run_finish(tmp_path, monkeypatch, capsys, report_only=False)
    assert rc == 1
    assert "::error file=src/a.rs,line=4::complexity/lizard: hard has" in out
    assert "::error::hygiene verdict fail: complexity" in out


def test_the_staged_rule_fails_a_staged_function_that_rose(git_repo, monkeypatch, capsys):
    git_repo.write("src/a.py", py(f=16))
    git_repo.commit()
    git_repo.write("src/a.py", py(f=18))
    git_repo.git("add", "-A")
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    assert hygiene.main(["local", "--mode", "staged"]) == 1
    assert "f has cognitive complexity 18 (limit 15): rose from 16" in capsys.readouterr().out
    git_repo.write("src/a.py", py(f=16))
    git_repo.git("add", "-A")
    assert hygiene.main(["local", "--mode", "staged"]) == 0


def staged_run(git_repo, monkeypatch, committed: int, staged: int, unstaged: int) -> int:
    """Commit f at `committed`, stage it at `staged`, then leave it at `unstaged` in the working tree only."""
    git_repo.write("src/a.py", py(f=committed))
    git_repo.commit()
    git_repo.write("src/a.py", py(f=staged))
    git_repo.git("add", "-A")
    git_repo.write("src/a.py", py(f=unstaged))
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    return hygiene.main(["local", "--mode", "staged", "--checks", "complexity"])


def test_an_unstaged_simplification_does_not_hide_a_staged_regression(git_repo, monkeypatch, capsys):
    assert staged_run(git_repo, monkeypatch, committed=16, staged=18, unstaged=3) == 1
    assert "f has cognitive complexity 18 (limit 15): rose from 16" in capsys.readouterr().out


def test_an_unstaged_complication_does_not_block_a_clean_staged_change(git_repo, monkeypatch):
    assert staged_run(git_repo, monkeypatch, committed=16, staged=16, unstaged=30) == 0


def test_a_malformed_biome_config_does_not_touch_a_run_without_complexity(git_repo, monkeypatch, tmp_path):
    """The plan reads a tool's config only when its check runs."""
    git_repo.write("biome.json", '{"extends": true}')
    git_repo.write("src/a.ts", "export const a = 1\n")
    git_repo.write("pyproject.toml", "[project]\nname = 'x'\n")
    git_repo.write("src/a.py", "x = 1\n")
    git_repo.commit()
    env = {"CIWF_EVENT": "push", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "vulture", "CIWF_ENFORCE": "all",
           "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "out")}  # fmt: skip
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    p, outputs = hygiene.make_plan(hygiene.config_from_env())
    assert "complexity_tools" not in p and "complexity_error" not in p
    assert outputs["run-vulture"] == "true"


def test_a_malformed_biome_config_is_the_complexity_checks_error_not_the_plans(git_repo, monkeypatch, tmp_path):
    git_repo.write("biome.json", '{"extends": true}')
    git_repo.write("package.json", "{}\n")  # js is a language of the repository: its config is read
    git_repo.write("src/a.ts", "export const a = 1\n")
    git_repo.commit()
    env = {"CIWF_EVENT": "push", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "complexity", "RUNNER_TEMP": str(tmp_path)}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = hygiene.config_from_env()
    p, _ = hygiene.make_plan(cfg)
    assert "Biome `extends` is a string or a list of strings" in p["complexity_error"]
    results, _ = hygiene.execute(cfg, p)
    assert results["complexity"]["status"] == "error"
    assert "Biome `extends`" in results["complexity"]["reason"]


# --- staged: the tool configs come from the index ------------------------------------------------------------------


def fake_biome(calls: list[str]):
    """Biome's rule, reading `maxAllowedComplexity` from the biome.json in its working directory and each function's
    score from a `// cc N` comment, as Biome 2.6.11 reads its config from where it runs."""

    def run(cmd, *, cwd: str = ".", stdout: str = "", stderr: str = "", **_):
        calls.append(cwd)
        config = complexity.loads_jsonc(Path(cwd, "biome.json").read_text(encoding="utf-8"))
        rule = config["linter"]["rules"]["complexity"]["noExcessiveCognitiveComplexity"]
        limit = rule.get("options", {}).get("maxAllowedComplexity", 15)
        diagnostics = []
        for path in [a for a in cmd[1:] if a.endswith(".ts")]:
            for no, line in enumerate(Path(cwd, path).read_text(encoding="utf-8").splitlines(), 1):
                if (m := re.match(r"export function (\w+)\(.*// cc (\d+)", line)) and int(m[2]) > limit:
                    diagnostics.append({
                        "category": "lint/complexity/noExcessiveCognitiveComplexity",
                        "message": f"Excessive complexity of {m[2]} detected (max: {limit}).",
                        "location": {"path": path, "start": {"line": no, "column": 17}},
                    })  # fmt: skip
        Path(stdout).write_text(json.dumps({"diagnostics": diagnostics}), encoding="utf-8")
        if stderr:
            Path(stderr).write_text("", encoding="utf-8")
        return 1 if diagnostics else 0

    return run


def biome_json(limit: int) -> str:
    rule = {"level": "error", "options": {"maxAllowedComplexity": limit}}
    return json.dumps({"linter": {"rules": {"complexity": {"noExcessiveCognitiveComplexity": rule}}}})


def staged_ts(git_repo, monkeypatch, tmp_path_factory) -> list[str]:
    """ciwf230-probe2.sh (2): a committed limit of 15, a staged function of 30."""
    for name in ("CI", "GITHUB_ACTIONS", "CIWF_BIOME_BIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path_factory.mktemp("runner")))
    git_repo.write("package.json", '{"name": "probe", "private": true}\n')
    git_repo.write("biome.json", biome_json(15))
    git_repo.write("app.ts", "export function ok(a) {  // cc 1\n}\n")
    git_repo.commit()
    git_repo.write("hard.ts", "export function hard(a) {  // cc 30\n}\n")
    git_repo.git("add", "hard.ts")
    calls: list[str] = []
    monkeypatch.setattr(complexity, "run", fake_biome(calls))
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    return calls


def test_an_unstaged_biome_config_edit_does_not_change_the_staged_verdict(git_repo, monkeypatch, tmp_path_factory, capsys):
    staged_ts(git_repo, monkeypatch, tmp_path_factory)
    assert hygiene.main(["local", "--mode", "staged", "--checks", "complexity"]) == 1
    git_repo.write("biome.json", biome_json(200))  # unstaged
    assert hygiene.main(["local", "--mode", "staged", "--checks", "complexity"]) == 1
    assert "hard has cognitive complexity 30 (limit 15): new over the limit" in capsys.readouterr().out


def test_a_staged_biome_config_edit_changes_the_staged_verdict(git_repo, monkeypatch, tmp_path_factory):
    calls = staged_ts(git_repo, monkeypatch, tmp_path_factory)
    git_repo.write("biome.json", biome_json(200))
    git_repo.git("add", "biome.json")
    assert hygiene.main(["local", "--mode", "staged", "--checks", "complexity"]) == 0
    assert calls and all(str(git_repo.path) not in c for c in calls if "index" not in c)


def test_a_staged_run_reads_the_extends_target_from_the_index(git_repo, tmp_path):
    git_repo.write("biome.json", '{"extends": ["./config/base.json"]}')
    git_repo.write("config/base.json", biome_json(15))
    git_repo.commit()
    git_repo.write("config/base.json", '{"linter": {"enabled": false}}')  # unstaged: would select lizard
    tree = hygiene.index_configs(".", str(tmp_path / "index"))
    assert complexity.select_tools(tree, ["js"])["js"] == "biome"
    assert json.loads(Path(tree, "config/base.json").read_text(encoding="utf-8")) == json.loads(biome_json(15))


# --- a tool config never fails the plan ----------------------------------------------------------------------------


def golangci_plan(git_repo, monkeypatch, tmp_path, languages: str, enforce: str):
    git_repo.write(".golangci.json", '{"linters":{"enable":true}}')
    git_repo.write("go.mod", "module x\n\ngo 1.22\n")
    git_repo.write("main.go", "package main\n\nfunc main() {}\n")
    git_repo.write("src/a.py", py(f=3))
    git_repo.commit()
    env = {"CIWF_EVENT": "push", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "complexity", "CIWF_ENFORCE": enforce,
           "CIWF_LANGUAGES": languages, "RUNNER_TEMP": str(tmp_path)}  # fmt: skip
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    cfg = hygiene.config_from_env()
    p, _ = hygiene.make_plan(cfg)
    results, _ = hygiene.execute(cfg, p)
    return p, results["complexity"], hygiene.verdict(results)


def test_a_malformed_golangci_config_is_not_read_when_go_is_not_measured(git_repo, monkeypatch, tmp_path):
    p, r, outcome = golangci_plan(git_repo, monkeypatch, tmp_path, '["python"]', "complexity")
    assert "complexity_error" not in p and p["complexity_tools"] == {"python": "complexipy", "other": "lizard"}
    assert (r["status"], outcome) == ("ran", ("pass", []))


def test_a_malformed_golangci_config_warns_when_advisory(git_repo, monkeypatch, tmp_path):
    _, r, outcome = golangci_plan(git_repo, monkeypatch, tmp_path, '["python","go"]', "")
    assert r["status"] == "error" and "`linters.enable` is a list of strings" in r["reason"]
    assert r["report_only"] and outcome == ("empty", [])  # nothing enforced: no failing verdict


def test_a_malformed_golangci_config_fails_when_enforced(git_repo, monkeypatch, tmp_path):
    _, r, outcome = golangci_plan(git_repo, monkeypatch, tmp_path, '["python","go"]', "complexity")
    assert r["status"] == "error"
    assert outcome == ("error", ["complexity"])


def test_any_exception_reading_a_selected_config_is_the_checks_error(git_repo, monkeypatch, tmp_path):
    def boom(root, resolved):
        raise TypeError("argument of type 'bool' is not iterable")

    monkeypatch.setattr(complexity, "select_tools", boom)
    git_repo.write("src/a.py", py(f=3))
    git_repo.commit()
    for k, v in {"CIWF_EVENT": "push", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "complexity",
                 "RUNNER_TEMP": str(tmp_path)}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    p, _ = hygiene.make_plan(hygiene.config_from_env())
    assert p["complexity_error"] == "unreadable tool config: TypeError: argument of type 'bool' is not iterable"


# --- the ci-workflows checkout is not the caller's code --------------------------------------------------------------


@pytest.fixture
def helper_in_root(git_repo, monkeypatch):
    """A caller root with the helper checkout at .ci-workflows, as hygiene.yml and lint.yml lay it out."""
    helper = git_repo.path / ".ci-workflows"
    (helper / "scripts" / "ciwf").mkdir(parents=True)
    monkeypatch.setattr(hygiene, "HELPER_DIR", str(helper))
    return git_repo


def test_the_helper_checkout_is_excluded_when_it_lies_in_the_root(helper_in_root, monkeypatch):
    assert hygiene.helper_dir(".") == ".ci-workflows"
    assert hygiene.helper_dir(".ci-workflows") == ""  # ci-workflows' own tree
    monkeypatch.setenv("CIWF_EVENT", "push")
    cfg = hygiene.config_from_env()
    assert (cfg["helper"], cfg["excludes"][-1]) == (".ci-workflows", ".ci-workflows/**")
    assert hygiene.drop_excluded([hygiene.finding("vulture/x", ".ci-workflows/scripts/ciwf/ghapi.py", 203, "m")],
                                 cfg["excludes"]) == []  # fmt: skip


def test_an_installed_tool_excludes_nothing(git_repo, monkeypatch, tmp_path_factory):
    monkeypatch.setattr(hygiene, "HELPER_DIR", str(tmp_path_factory.mktemp("uv-tools")))
    assert hygiene.helper_dir(".") == ""


def helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, check: str, **over) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, stdout=None, **_):
        calls.append(cmd)
        if stdout:
            Path(stdout).write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(hygiene, "run", fake_run)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    work = tmp_path_factory.mktemp("work")
    cfg = {"root": ".", "excludes": [".ci-workflows/**"], "helper": ".ci-workflows", "work": str(work),
           "vulture_paths": ".", "vulture_whitelist": "", "vulture_confidence": 100, "jscpd_min_tokens": 50,
           "lizard_cogc": 15, **over}  # fmt: skip
    files = ["app.py", "pyproject.toml", "uv.lock"]
    getattr(hygiene.Hygiene(cfg, {"changed": None, "policy": "legacy"}, files), check)()
    return calls


def test_legacy_lizard_excludes_the_helper_checkout(helper_in_root, monkeypatch, tmp_path_factory):
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "lizard")
    assert cmd[cmd.index("./.ci-workflows/*") - 1] == "-x"


def test_vulture_excludes_the_helper_checkout_by_absolute_path(helper_in_root, monkeypatch, tmp_path_factory):
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "vulture")
    assert cmd[cmd.index("--exclude") + 1] == os.path.join(os.path.abspath(".ci-workflows"), "*")


def test_deptry_excludes_the_helper_checkout(helper_in_root, monkeypatch, tmp_path_factory):
    helper_in_root.write("pyproject.toml", "[project]\nname='x'\n")
    helper_in_root.write("uv.lock", "")
    cmds = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "deptry")
    deptry = next(c for c in cmds if "deptry" in c)
    assert deptry[deptry.index("--extend-exclude") + 1] == r"(^|/)\.ci\-workflows(/|$)"


def test_jscpd_ignores_the_helper_checkout_with_or_without_its_config(helper_in_root, monkeypatch, tmp_path_factory):
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "jscpd")
    assert ".ci-workflows/**" in cmd[cmd.index("--ignore") + 1].split(",")
    helper_in_root.write(".jscpd.json", '{"ignore": ["**/gen/**"]}')
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "jscpd")
    assert cmd[cmd.index("--ignore") + 1] == "**/gen/**,.ci-workflows/**"


# --- exclude-paths: lint.yml's hygiene-exclude-paths, `--exclude` and HYGIENE_EXCLUDE --------------------------------


def test_lint_yml_passes_hygiene_exclude_paths_to_the_hygiene_step(workflow):
    lint = yaml.safe_load((REPO / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8"))
    given = lint[True]["workflow_call"]["inputs"]["hygiene-exclude-paths"]
    want = workflow[True]["workflow_call"]["inputs"]["exclude-paths"]
    assert (given["type"], given["default"], given["description"]) == (want["type"], "", want["description"])
    (step,) = [s for s in lint["jobs"]["lint"]["steps"] if str(s.get("uses", "")).endswith("actions/hygiene")]
    assert step["with"]["exclude-paths"] == "${{ inputs.hygiene-exclude-paths }}"


@pytest.fixture
def archive_repo(git_repo, monkeypatch):
    """A kept src/a.py, and an archive/ and a gen/ tree that each hold a function over the complexity limit."""
    monkeypatch.setattr(complexity, "run", fake_complexipy)
    monkeypatch.setattr(complexity.shutil, "which", lambda name: f"/bin/{name}")
    git_repo.write("src/a.py", py(fine=3))
    return git_repo


EXCLUDE_FORMS = [["--exclude", "archive/**", "--exclude", "gen/**"], ["--exclude", "archive/**\ngen/**"]]


@pytest.mark.parametrize("exclude", EXCLUDE_FORMS, ids=["repeated", "newline-separated"])
def test_a_full_run_leaves_the_excluded_trees_out(archive_repo, capsys, exclude):
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.write("gen/g.py", py(big=30))
    archive_repo.commit()
    args = ["local", "--mode", "full", "--checks", "complexity"]
    assert hygiene.main(args) == 1
    out = capsys.readouterr().out
    assert "archive/old.py" in out and "gen/g.py" in out
    assert hygiene.main([*args, *exclude]) == 0
    out = capsys.readouterr().out
    assert "archive/old.py" not in out and "gen/g.py" not in out


def test_a_diff_run_leaves_the_excluded_tree_out(archive_repo, capsys):
    archive_repo.commit()
    base = archive_repo.git("rev-parse", "HEAD").strip()
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    args = ["local", "--mode", "diff", "--base", base, "--checks", "complexity"]
    assert hygiene.main(args) == 1
    assert "archive/old.py" in capsys.readouterr().out
    assert hygiene.main([*args, "--exclude", "archive/**"]) == 0
    assert "archive/old.py" not in capsys.readouterr().out


def test_a_staged_run_does_not_measure_an_excluded_staged_file(archive_repo, capsys):
    archive_repo.commit()
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.git("add", "-A")
    assert hygiene.main(["local", "--mode", "staged"]) == 1
    assert "archive/old.py" in capsys.readouterr().out
    assert hygiene.main(["local", "--mode", "staged", "--exclude", "archive/**"]) == 0
    assert "archive/old.py" not in capsys.readouterr().out


def baseline_keys(repo) -> list[str]:
    return sorted(json.loads((repo.path / complexity.BASELINE).read_text(encoding="utf-8"))["functions"])


def test_baseline_writes_no_entry_for_an_excluded_file(archive_repo):
    archive_repo.write("src/b.py", py(hard=20))
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    assert hygiene.main(["baseline"]) == 0
    assert baseline_keys(archive_repo) == ["archive/old.py::huge", "src/b.py::hard"]
    (archive_repo.path / complexity.BASELINE).unlink()
    assert hygiene.main(["baseline", "--exclude", "archive/**"]) == 0
    assert baseline_keys(archive_repo) == ["src/b.py::hard"]


def test_baseline_drops_an_existing_entry_under_an_excluded_path(archive_repo, capsys):
    archive_repo.write("src/b.py", py(hard=20))
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    complexity.write_baseline(str(archive_repo.path / complexity.BASELINE),
                              {"archive/old.py::huge": 40, "src/b.py::hard": 20}, 15, [])  # fmt: skip
    assert hygiene.main(["baseline"]) == 0
    assert baseline_keys(archive_repo) == ["archive/old.py::huge", "src/b.py::hard"]
    assert hygiene.main(["baseline", "--exclude", "archive/**"]) == 0
    assert baseline_keys(archive_repo) == ["src/b.py::hard"]
    assert "1 removed" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("task") is None, reason="Task is not installed")
@pytest.mark.parametrize("name", ["hygiene", "hygiene:diff", "hygiene:staged", "hygiene:baseline"])
def test_the_task_variable_feeds_exclude_and_no_variable_adds_none(tmp_path, name):
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    env.pop("CIWF_HYGIENE", None)

    def command(*extra: str) -> str:
        run = subprocess.run(["task", "--dry", "-t", str(REPO / "taskfiles/hygiene.yml"), name, *extra],
                             cwd=tmp_path, env=env, capture_output=True, text=True, check=False)  # fmt: skip
        assert run.returncode == 0, run.stderr
        return next(line for line in (run.stdout + run.stderr).splitlines() if "bin/ciwf-hygiene" in line)

    assert " --exclude 'archive/**' " in command("HYGIENE_EXCLUDE=archive/**")
    assert " --exclude " not in command()


def test_a_diff_that_only_touches_excluded_files_plans_no_check(archive_repo, monkeypatch, tmp_path):
    archive_repo.commit()
    base = archive_repo.git("rev-parse", "HEAD").strip()
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    for k, v in {"CIWF_EVENT": "local", "CIWF_MODE": "pr", "CIWF_POLICY": "ratchet", "CIWF_LOCAL_BASE": base,
                 "CIWF_CHECKS": "complexity", "RUNNER_TEMP": str(tmp_path)}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    assert hygiene.make_plan(hygiene.config_from_env())[0]["checks"]["complexity"]["run"] is True
    monkeypatch.setenv("CIWF_EXCLUDE_PATHS", "archive/**")
    p, outputs = hygiene.make_plan(hygiene.config_from_env())
    assert p["checks"]["complexity"]["run"] is False
    assert outputs["install-complexipy"] == "false"


# --- enforce: none --------------------------------------------------------------------------------------------------


def test_enforce_none_reports_the_findings_and_exits_zero(archive_repo, capsys):
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    args = ["local", "--mode", "full", "--checks", "complexity"]
    assert hygiene.main([*args, "--enforce", "all"]) == 1
    capsys.readouterr()
    assert hygiene.main([*args, "--enforce", "none"]) == 0
    assert "archive/old.py" in capsys.readouterr().out


@pytest.mark.parametrize("enforce", ["none shear", "shear,none", "none none"])
def test_enforce_none_mixed_with_names_is_an_error(enforce):
    with pytest.raises(CiwfError, match="`none`.*cannot be combined"):
        hygiene.parse_names(enforce, "enforce")


def test_none_names_no_check_and_only_enforce_takes_it():
    assert hygiene.parse_names("none", "enforce") == set()
    with pytest.raises(CiwfError, match="checks: unknown check 'none'"):
        hygiene.parse_names("none", "checks")


def test_hygiene_enforce_none_behaves_like_an_empty_one_in_ci(archive_repo, monkeypatch, tmp_path, capsys):
    """lint.yml and the action hand `enforce` to CIWF_ENFORCE, which config_from_env reads through parse_names."""
    archive_repo.write("archive/old.py", py(huge=40))
    archive_repo.commit()
    env = {"CIWF_EVENT": "push", "CIWF_MODE": "full", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "complexity",
           "RUNNER_TEMP": str(tmp_path), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
           "GITHUB_OUTPUT": str(tmp_path / "out")}  # fmt: skip
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    def verdict(enforce: str) -> tuple[int, set[str]]:
        monkeypatch.setenv("CIWF_ENFORCE", enforce)
        cfg = hygiene.config_from_env()
        p, _ = hygiene.make_plan(cfg)
        results, hy = hygiene.execute(cfg, p)
        assert results["complexity"]["count"] == 1
        return hygiene.finish(cfg, p, results, hy), cfg["enforce"]

    assert verdict("") == (0, set())
    assert verdict("none") == (0, set())
    assert verdict("complexity")[0] == 1


@pytest.mark.skipif(shutil.which("task") is None, reason="Task is not installed")
def test_the_task_variable_passes_enforce_none_and_an_empty_one_means_all(tmp_path):
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    env.pop("CIWF_HYGIENE", None)

    def command(value: str) -> str:
        run = subprocess.run(["task", "--dry", "-t", str(REPO / "taskfiles/hygiene.yml"), "hygiene:staged", f"HYGIENE_ENFORCE={value}"],
                             cwd=tmp_path, env=env, capture_output=True, text=True, check=False)  # fmt: skip
        assert run.returncode == 0, run.stderr
        return next(line for line in (run.stdout + run.stderr).splitlines() if "bin/ciwf-hygiene" in line)

    assert " --enforce none " in command("none")
    assert " --enforce all " in command("")


# --- review round 1: an exclusion drops findings, and never hides a reference ----------------------------------------


def semantic_vulture(cmd, *, cwd: str = ".", stdout: str = "", **_):
    """vulture over `src`: a function is unused when no scanned file mentions it twice; --exclude drops files like
    vulture does, by fnmatch on the absolute path."""
    if "--exclude" in cmd:  # the flag replaces the project's [tool.vulture] exclude
        skip = cmd[cmd.index("--exclude") + 1].split(",")
    else:
        config = tomllib.loads(Path(cwd, "pyproject.toml").read_text(encoding="utf-8"))
        skip = [os.path.join(os.path.abspath(cwd), g) for g in config.get("tool", {}).get("vulture", {}).get("exclude", [])]
    texts = {
        os.path.relpath(p, cwd): p.read_text(encoding="utf-8")
        for p in sorted(Path(cwd, "src").rglob("*.py"))
        if not any(fnmatch.fnmatch(os.path.abspath(p), g) for g in skip)
    }
    lines = []
    for rel, text in texts.items():
        for no, line in enumerate(text.splitlines(), 1):
            m = re.match(r"def (\w+)\(", line)
            if m and sum(t.count(m[1]) for t in texts.values()) == 1:
                lines.append(f"{rel}:{no}: unused function '{m[1]}' (60% confidence)")
    Path(stdout).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 3 if lines else 0


@pytest.fixture
def archived_caller(git_repo, monkeypatch):
    """src/keep.py:unused_func is referenced only from src/archive/use.py. The base commit is returned."""
    git_repo.write("pyproject.toml", "[project]\nname = 'x'\n")
    git_repo.write("src/keep.py", "def unused_func():\n    return 1\n")
    git_repo.write("src/archive/use.py", "from keep import unused_func\n\nprint(unused_func())\n")
    git_repo.commit()
    monkeypatch.setattr(hygiene, "run", semantic_vulture)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")
    return git_repo.git("rev-parse", "HEAD").strip()


def vulture_with_excludes(work, excludes: list[str], plan_: dict, **cfg_over):
    files = hygiene.languages.list_files(".", excludes)
    hy = hygiene.Hygiene({**vulture_cfg(work), "excludes": excludes, **cfg_over}, plan_, files)
    try:
        return hy.vulture(), hy
    finally:
        hy.close()


def test_an_excluded_tree_still_counts_as_a_caller_in_a_full_run(archived_caller, tmp_path_factory):
    """v3.6.0's hygiene.yml `exclude-paths` dropped findings only: a caller that passed keeps passing."""
    r, _ = vulture_with_excludes(tmp_path_factory.mktemp("work"), ["src/archive/**"], {"changed": None, "policy": "legacy"})
    assert (r["status"], r["count"]) == ("ran", 0)


def test_an_excluded_tree_still_counts_as_a_caller_on_both_sides_of_a_diff(git_repo, archived_caller, tmp_path_factory):
    git_repo.write("src/keep.py", "# a comment-only edit\ndef unused_func():\n    return 1\n")
    git_repo.commit()
    plan_ = {"changed": ["src/keep.py"], "base": archived_caller}
    r, hy = vulture_with_excludes(tmp_path_factory.mktemp("work"), ["src/archive/**"], plan_)
    assert (r["status"], r["count"]) == ("ran", 0)
    assert hy.legacy.get("vulture", []) == []


def test_a_finding_in_an_excluded_tree_is_dropped(archived_caller, tmp_path_factory):
    dead = Path("src/archive/dead.py")
    dead.write_text("def dead():\n    return 0\n", encoding="utf-8")
    r, hy = vulture_with_excludes(tmp_path_factory.mktemp("work"), ["src/archive/**"], {"changed": None})
    assert r["count"] == 0 and hy.findings["vulture"] == []
    r, _ = vulture_with_excludes(tmp_path_factory.mktemp("work"), [], {"changed": None})
    assert r["count"] == 1


def test_the_base_side_of_a_diff_leaves_out_the_manifests_the_head_leaves_out(git_repo, monkeypatch, tmp_path_factory):
    git_repo.write("go.mod", "module x\n")
    git_repo.write("archive/go.mod", "module y\n")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("main.go", "package main\n")
    git_repo.commit()
    ran: list[str] = []

    dead = [
        {
            "Name": "main",
            "Path": "x",
            "Funcs": [{"Name": "u", "Position": {"File": "main.go", "Line": 1, "Col": 1}, "Generated": False}],
        }
    ]

    def fake_run(cmd, *, cwd=".", stdout="", **_):
        ran.append(os.path.normpath(cwd))
        Path(stdout).write_text(json.dumps(dead), encoding="utf-8")
        return 0

    monkeypatch.setattr(hygiene, "run", fake_run)
    cfg = {**vulture_cfg(tmp_path_factory.mktemp("work")), "excludes": ["archive/**"]}
    hy = hygiene.Hygiene(cfg, {"changed": ["main.go"], "base": base}, hygiene.languages.list_files(".", cfg["excludes"]))
    try:
        assert hy.deadcode()["status"] == "ran"
    finally:
        hy.close()
    assert ran and not any(c.endswith("archive") for c in ran)


def test_a_deptry_run_is_not_narrowed_by_the_callers_excludes(helper_in_root, monkeypatch, tmp_path_factory):
    helper_in_root.write("pyproject.toml", "[project]\nname='x'\n")
    helper_in_root.write("uv.lock", "")
    over = {"excludes": [".ci-workflows/**", "nested/**/*.gen.py", "archive/**"]}
    deptry = next(c for c in helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "deptry", **over) if "deptry" in c)
    assert [deptry[i + 1] for i, a in enumerate(deptry) if a == "--extend-exclude"] == [r"(^|/)\.ci\-workflows(/|$)"]


def fake_deptry(cmd, *, cwd: str = ".", env=None, **_):
    """deptry's DEP001 and DEP002 over the .py files under `cwd`, minus the `--extend-exclude` regexes, as deptry
    reads them. The dependencies are the project's `dependencies`, imported under their own name."""
    if "--json-output" not in cmd:
        return 0  # uv sync
    skip = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--extend-exclude"]
    imported: dict[str, str] = {}
    for p in sorted(Path(cwd).rglob("*.py")):
        rel = os.path.relpath(p, cwd)
        if any(re.search(rx, rel) for rx in skip):
            continue
        for m in re.finditer(r"^import (\w+)", p.read_text(encoding="utf-8"), re.MULTILINE):
            imported.setdefault(m[1], rel)
    declared = tomllib.loads(Path(cwd, "pyproject.toml").read_text(encoding="utf-8"))["project"].get("dependencies", [])
    rows = [{"error": {"code": "DEP002", "message": f"'{d}' defined as a dependency but not used"},
             "location": {"file": "pyproject.toml", "line": 1}} for d in declared if d not in imported]  # fmt: skip
    rows += [{"error": {"code": "DEP001", "message": f"'{n}' imported but missing"}, "location": {"file": f, "line": 1}}
             for n, f in imported.items() if n not in declared]  # fmt: skip
    Path(cmd[cmd.index("--json-output") + 1]).write_text(json.dumps(rows), encoding="utf-8")
    return 1 if rows else 0


def deptry_run(repo, monkeypatch, tmp_path_factory, excludes: list[str]):
    monkeypatch.setattr(hygiene, "run", fake_deptry)
    cfg = {"root": ".", "excludes": excludes, "helper": "", "work": str(tmp_path_factory.mktemp("work"))}
    hy = hygiene.Hygiene(cfg, {"changed": None, "policy": "legacy"}, hygiene.languages.list_files(".", excludes))
    return hy.deptry(), hy


@pytest.fixture
def requests_user(git_repo):
    """`requests` is declared; its only importer is archive/use.py, in the excluded tree."""
    git_repo.write("pyproject.toml", '[project]\nname = "x"\nversion = "0"\ndependencies = ["requests"]\n')
    git_repo.write("uv.lock", "")
    git_repo.write("src/app.py", "print(1)\n")
    git_repo.write("archive/use.py", "import requests\n")
    git_repo.write("nested/app/bad.gen.py", "import notarealdep\n")
    git_repo.commit()
    return git_repo


def test_a_dependency_imported_only_in_an_excluded_tree_is_not_reported_unused(requests_user, monkeypatch, tmp_path_factory):
    r, hy = deptry_run(requests_user, monkeypatch, tmp_path_factory, ["archive/**", "*.gen.py"])
    assert (r["status"], r["count"]) == ("ran", 0)
    assert hy.findings["deptry"] == []  # no DEP002 for requests; the DEP001 in bad.gen.py is dropped


def test_without_that_import_the_dependency_is_reported_unused(requests_user, monkeypatch, tmp_path_factory):
    requests_user.write("archive/use.py", "print(2)\n")
    requests_user.commit()
    r, hy = deptry_run(requests_user, monkeypatch, tmp_path_factory, ["archive/**", "*.gen.py"])
    assert [f["rule"] for f in hy.findings["deptry"]] == ["deptry/DEP002"]
    assert r["count"] == 1


def test_a_clone_is_dropped_when_either_endpoint_is_excluded():
    kept = hygiene.finding("jscpd/clone", "src/a.py", 1, "m", also="src/b.py")
    by_also = hygiene.finding("jscpd/clone", "src/a.py", 1, "m", also="archive/x.py")
    by_file = hygiene.finding("jscpd/clone", "archive/x.py", 1, "m", also="src/a.py")
    assert hygiene.drop_excluded([kept, by_also, by_file], ["archive/**"]) == [kept]
    sub = hygiene.finding("jscpd/clone", "a/first.py", 1, "m", also="b/zz_unique_second.py")
    assert hygiene.drop_excluded([sub], ["**/zz_unique_second.py"], "sub") == []


def jscpd_ignore(
    git_repo, monkeypatch, tmp_path_factory, root: str, excludes: list[str], files: list[str], untracked: tuple[str, ...] = ()
) -> list[str]:
    """The `ignore` list jscpd gets, from the --config file or the --ignore flag."""
    for f in files:
        git_repo.write(f, "x = 1\n")
    git_repo.commit()
    for f in untracked:
        git_repo.write(f, "x = 1\n")
    calls: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, stdout=None, **_):
        calls.append(cmd)
        return 1

    monkeypatch.setattr(hygiene, "run", fake_run)
    cfg = {"root": root, "excludes": excludes, "helper": "", "work": str(tmp_path_factory.mktemp("work")), "jscpd_min_tokens": 50}
    hygiene.Hygiene(cfg, {"changed": None}, hygiene.languages.list_files(root, excludes)).jscpd()
    (cmd,) = calls
    if "--ignore" in cmd:
        return [g for g in cmd[cmd.index("--ignore") + 1].split(",") if g not in hygiene.JSCPD_IGNORE]
    config = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
    return [g for g in config["ignore"] if g not in hygiene.JSCPD_IGNORE]


def test_a_repository_wide_glob_reaches_jscpd_under_a_nested_root(git_repo, monkeypatch, tmp_path_factory):
    got = jscpd_ignore(git_repo, monkeypatch, tmp_path_factory, "sub", ["**/zz_unique_second.py"],
                       ["sub/a/first_copy.py", "sub/b/zz_unique_second.py"])  # fmt: skip
    assert got == ["./b/zz_unique_second.py"]


def test_jscpd_gets_paths_anchored_to_the_scan_root(git_repo, monkeypatch, tmp_path_factory):
    """A bare `x.py` is a basename pattern to jscpd: it would also leave out `sub/x.py` (real jscpd 5.4.4)."""
    got = jscpd_ignore(git_repo, monkeypatch, tmp_path_factory, ".", ["x.py"], ["x.py", "sub/x.py", "sub/y.py"])
    assert got == ["./x.py"]


def test_jscpd_is_told_to_skip_an_excluded_file_git_does_not_track(git_repo, monkeypatch, tmp_path_factory):
    got = jscpd_ignore(git_repo, monkeypatch, tmp_path_factory, ".", ["*.gen.py"], ["one.py"], untracked=("noise.gen.py",))
    assert got == ["./noise.gen.py"]


@pytest.mark.parametrize("glob", ["[^a].py", "[!a].py", "[z-a].py", "[a-b].py", "*.py", "a?.py"])
def test_every_matcher_derived_from_a_glob_agrees_with_is_excluded(git_repo, monkeypatch, tmp_path_factory, glob):
    names = ["a.py", "b.py", "^.py", "c.py", "ab.py", "x/a.py", "x/b.py"]
    got = jscpd_ignore(git_repo, monkeypatch, tmp_path_factory, ".", [glob], names)
    assert sorted(g.removeprefix("./") for g in got) == sorted(n for n in names if hygiene.languages.is_excluded(n, [glob]))


def test_an_invalid_glob_is_a_plan_time_error_that_names_it(monkeypatch):
    real = hygiene.languages.fnmatch.translate

    def bad(pattern):
        if "z-a" in pattern:
            raise re.error("bad character range z-a")
        return real(pattern)

    monkeypatch.setattr(hygiene.languages.fnmatch, "translate", bad)
    monkeypatch.setenv("CIWF_EVENT", "push")
    monkeypatch.setenv("CIWF_EXCLUDE_PATHS", "src/**\n[z-a].py")
    with pytest.raises(CiwfError, match=r"exclude-paths: invalid glob '\[z-a\]\.py'"):
        hygiene.config_from_env()


@pytest.fixture
def forced_go(git_repo, monkeypatch, tmp_path):
    for k, v in {"CIWF_EVENT": "push", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "deadcode complexity", "CIWF_ENFORCE": "all",
                 "CIWF_LANGUAGES": '["go"]', "CIWF_EXCLUDE_PATHS": "archive/**", "RUNNER_TEMP": str(tmp_path)}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    git_repo.write("src/a.py", "x = 1\n")
    return git_repo


def test_a_forced_language_whose_only_manifest_is_excluded_is_skipped_with_a_reason(forced_go, capsys):
    forced_go.write("archive/go.mod", "module y\n")
    forced_go.commit()
    p, outputs = hygiene.make_plan(hygiene.config_from_env())
    assert p["checks"]["deadcode"] == {"run": False, "reason": "go: every file is excluded by exclude-paths"}
    assert outputs["languages"] == "[]" and outputs["go"] == "false"
    assert "::notice::" in capsys.readouterr().out


def test_a_forced_language_with_no_manifest_at_all_still_raises(forced_go):
    forced_go.commit()
    with pytest.raises(CiwfError, match="forced go but no matching files"):
        hygiene.make_plan(hygiene.config_from_env())


def test_the_ci_helper_exclude_replaces_the_project_exclude_as_it_did_in_v3_6_0(helper_in_root, monkeypatch, tmp_path_factory):
    """Default inputs: the helper checkout under the root makes ciwf pass --exclude, which replaces the project's
    `[tool.vulture] exclude`. A caller that passed on v3.6.0 must pass: the archive its config lists is read again."""
    helper_in_root.write("pyproject.toml", '[project]\nname = "x"\n\n[tool.vulture]\nexclude = ["*/archive/*"]\n')
    helper_in_root.write("src/keep.py", "def unused_func():\n    return 1\n")
    helper_in_root.write("src/archive/use.py", "from keep import unused_func\n\nprint(unused_func())\n")
    helper_in_root.commit()
    monkeypatch.setattr(hygiene, "run", semantic_vulture)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")
    cfg = {**vulture_cfg(tmp_path_factory.mktemp("work")), "excludes": [".ci-workflows/**"], "helper": ".ci-workflows"}
    hy = hygiene.Hygiene(cfg, {"changed": None}, hygiene.languages.list_files(".", cfg["excludes"]))
    assert hy.vulture()["count"] == 0


def test_the_whitelist_comes_after_every_option(helper_in_root, monkeypatch, tmp_path_factory):
    """vulture reads a positional before an option as the end of the options: `--exclude` after the paths and the
    whitelist failed with `unrecognized arguments`."""
    helper_in_root.write("pyproject.toml", "[project]\nname='x'\n")
    helper_in_root.write("whitelist.py", "used  # whitelist\n")
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "vulture", vulture_whitelist="whitelist.py")
    assert cmd[-2:] == [".", "whitelist.py"]
    assert max(cmd.index("--min-confidence"), cmd.index("--exclude")) < len(cmd) - 2


def test_vulture_is_given_no_exclude_when_nothing_asks_for_one(helper_in_root, monkeypatch, tmp_path_factory):
    helper_in_root.write("pyproject.toml", '[project]\nname = "x"\n\n[tool.vulture]\nexclude = ["*/hidden.py"]\n')
    (cmd,) = helper_cmds(helper_in_root, monkeypatch, tmp_path_factory, "vulture", excludes=["archive/**"], helper="")
    assert "--exclude" not in cmd


# --- the whitelist a pull request adds ---------------------------------------------------------------------------------


@pytest.fixture
def whitelist_pr(git_repo, monkeypatch, tmp_path_factory, request):
    """The base has a dead function and no whitelist file; the head adds `.ciwf/vulture-whitelist.py`. `request.param` is
    the root: `.` or a subdirectory."""
    root = request.param
    at = (lambda p: p) if root == "." else (lambda p: f"{root}/{p}")
    git_repo.write(at("pyproject.toml"), "[project]\nname = 'x'\n")
    git_repo.write(at("src/lib.py"), "def old():\n    return 2\n")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write(at(".ciwf/vulture-whitelist.py"), "_.unrelated  # whitelist\n")
    git_repo.commit()

    def vulture_that_reads_its_whitelist(cmd, *, cwd: str = ".", stdout: str = "", **kw):
        """As vulture does: a path argument is opened from the process's cwd, which the kernel reports physically, so a
        `..` chain climbs the physical tree even when `cwd` was given through a symlink."""
        arg = cmd[-1]
        if arg.endswith("whitelist.py") and not os.path.isfile(os.path.normpath(os.path.join(os.path.realpath(cwd), arg))):
            Path(stdout).write_text("", encoding="utf-8")
            return 1
        return semantic_vulture(cmd, cwd=cwd, stdout=stdout, **kw)

    monkeypatch.setattr(hygiene, "run", vulture_that_reads_its_whitelist)
    monkeypatch.setattr(hygiene.shutil, "which", lambda name: f"/bin/{name}")

    def run(whitelist: str = ".ciwf/vulture-whitelist.py", linked: bool = False):
        work = tmp_path_factory.mktemp("work")
        if linked:  # the work directory is reached through a symlink to a deeper directory, as /tmp is on macOS
            (work / "a" / "b" / "real").mkdir(parents=True)
            (work / "link").symlink_to(work / "a" / "b" / "real")
            work = work / "link"
        cfg = {**vulture_cfg(work), "root": root, "vulture_whitelist": whitelist}
        plan_ = {"changed": [at(".ciwf/vulture-whitelist.py")], "base": base}
        hy = hygiene.Hygiene(cfg, plan_, hygiene.languages.list_files(root, []))
        try:
            return hy.vulture(), hy
        finally:
            hy.close()

    return run


@pytest.mark.parametrize("whitelist_pr", [".", "sub"], indirect=True)
def test_a_whitelist_the_pull_request_adds_does_not_fail_the_base_run(whitelist_pr):
    """The adoption PR: the base has no whitelist file. The base run uses the head's, so both sides filter the same."""
    r, hy = whitelist_pr()
    assert (r["status"], r["count"]) == ("ran", 0)
    assert [f["message"] for f in hy.legacy["vulture"]] == ["unused function 'old' (60% confidence)"]


@pytest.mark.parametrize("whitelist_pr", [".", "sub"], indirect=True)
def test_the_base_run_finds_the_whitelist_when_the_work_directory_is_behind_a_symlink(whitelist_pr):
    """A relative path between a symlinked work directory and the repository climbs the wrong tree: the argument is
    absolute."""
    r, hy = whitelist_pr(linked=True)
    assert (r["status"], r["count"]) == ("ran", 0)
    assert len(hy.legacy["vulture"]) == 1


@pytest.mark.parametrize("whitelist_pr", ["."], indirect=True)
def test_a_whitelist_missing_at_the_head_is_still_an_error(whitelist_pr):
    r, _ = whitelist_pr(".ciwf/absent.py")
    assert r["status"] == "error" and "is not a file under root" in r["reason"]
