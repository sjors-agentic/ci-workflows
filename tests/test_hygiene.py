"""hygiene.yml: the plan, the diff filter, the parsers and the verdict (scripts/ciwf/hygiene.py).

The tools themselves run in fixtures/hygiene, through self-test-hygiene.yml.
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from ciwf import gha, hygiene
from ciwf.gha import CiwfError

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "hygiene.yml"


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
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture", "deptry", "jscpd", "lizard"}
    assert reasons(p)["shear"] == "rust not selected"


def test_no_language_and_no_source_runs_no_check():
    p = hygiene.plan(cfg(mode="full"), [], None)
    assert not any(c["run"] for c in p["checks"].values())
    assert reasons(p)["jscpd"] == "no source file"


def test_the_cross_language_checks_need_a_source_file_not_a_language():
    """A Java-only or Ruby-only repository still gets jscpd and lizard."""
    p = hygiene.plan(cfg(mode="full"), [], None, has_source=True)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"jscpd", "lizard"}


def test_checks_input_narrows_the_plan():
    p = hygiene.plan(cfg(mode="full", checks={"vulture"}), ALL, None)
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture"}
    assert reasons(p)["knip"] == "knip not in checks"


def test_a_pull_request_runs_a_check_when_the_diff_touches_its_files():
    p = hygiene.plan(cfg(), ALL, ["src/app.py", "README.md"])
    assert p["mode"] == "pr"
    assert {n for n, c in p["checks"].items() if c["run"]} == {"vulture", "deptry", "jscpd", "lizard"}
    assert reasons(p)["shear"] == "no file it reads changed"
    assert reasons(p)["deadcode"] == "full mode only"


@pytest.mark.parametrize(
    ("changed", "runs"),
    [
        (["crates/a/Cargo.toml"], {"shear"}),
        (["Cargo.lock"], {"shear"}),
        (["crates/a/src/lib.rs"], {"shear", "jscpd", "lizard"}),
        (["uv.lock"], {"deptry"}),
        (["pyproject.toml"], {"deptry"}),
        (["web/package.json"], {"knip"}),
        (["web/pnpm-lock.yaml"], {"knip"}),
        (["web/src/app.tsx"], {"knip", "jscpd", "lizard"}),
        (["main.go"], {"jscpd", "lizard"}),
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


def test_lizard_reports_functions_over_the_cognitive_limit(tmp_path):
    out = tmp_path / "l.csv"
    out.write_text(
        '2,1,9,1,2,"ok@1-2@lz/ok.py","lz/ok.py","ok","ok( a )",1,2,0\n'
        '18,10,72,2,18,"hard@1-18@lz/hard.py","lz/hard.py","hard","hard( xs , ys )",1,18,26\n'
        '5,1,9,1,5,"edge@1-5@lz/e.py","lz/e.py","edge","edge()",1,5,15\n',
        encoding="utf-8",
    )
    found = hygiene.parse_lizard(str(out), 15, lambda p: p)
    assert [(x["file"], x["line"]) for x in found] == [("lz/hard.py", 1)]
    assert "cognitive complexity 26 (limit 15)" in found[0]["message"]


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


def test_a_pull_request_keeps_only_vulture_findings_in_changed_files(hy):
    hy.tools["vulture"] = (
        3,
        "src/a.py:2: unused variable 'x' (100% confidence)\nsrc/b.py:2: unused variable 'y' (100% confidence)\n",
    )
    r = hy(changed=["py/src/b.py"]).vulture()
    assert r["count"] == 1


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


# --- the workflow --------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def step(workflow: dict, name: str) -> dict:
    return next(s for s in workflow["jobs"]["check"]["steps"] if s.get("name") == name)


def test_every_variable_the_module_reads_is_set_by_the_step_that_runs_it(workflow):
    source = (REPO / "scripts" / "ciwf" / "hygiene.py").read_text(encoding="utf-8")
    read = set(re.findall(r'"(CIWF_[A-Z_]+)"', source)) - {"CIWF_SARIF_DIR"}
    for name in ("Plan", "Check"):
        env = step(workflow, name)["env"]
        # the plan reads the selection and the event, the run also reads the knobs and the outputs
        assert set(env) <= read, (name, set(env) - read)
    assert read <= set(step(workflow, "Check")["env"]) | {"CIWF_SARIF_DIR"}


def test_every_input_reaches_the_job(workflow):
    inputs = set(workflow[True]["workflow_call"]["inputs"])
    text = WORKFLOW.read_text(encoding="utf-8")
    used = set(re.findall(r"inputs\.([a-z-]+)", text))
    assert inputs == used


def test_binaries_are_pinned_by_sha256_and_the_tools_by_exact_version(workflow):
    env = workflow["env"]
    assert re.fullmatch(r"[0-9a-f]{64}", str(env["CARGO_SHEAR_SHA256_X64"]))
    assert re.fullmatch(r"[0-9a-f]{64}", str(env["CARGO_SHEAR_SHA256_ARM64"]))
    for name in ("CARGO_SHEAR", "VULTURE", "DEPTRY", "LIZARD", "KNIP", "JSCPD", "DEADCODE"):
        assert re.fullmatch(r"v?\d+\.\d+(\.\d+)?", str(env[f"{name}_VERSION"])), name
    assert "UV_EXCLUDE_NEWER" in env and "NPM_BEFORE" in env


def test_the_job_asks_for_no_permission_beyond_reading_and_installs_no_script(workflow):
    assert workflow["permissions"] == {}
    assert workflow["jobs"]["check"]["permissions"] == {"contents": "read"}
    text = WORKFLOW.read_text(encoding="utf-8")
    for name in ("Install knip", "Install jscpd"):
        assert "npm install" in step(workflow, name)["run"] and "--ignore-scripts" in step(workflow, name)["run"]
    for name in ("Install vulture", "Install lizard", "Install knip", "Install jscpd", "Install cargo-shear"):
        assert step(workflow, name)["continue-on-error"] is True, "a failed install fails only its own check"
    assert "secrets" not in text.split("jobs:", 1)[1]


def test_the_checkout_does_not_persist_credentials(workflow):
    steps = workflow["jobs"]["check"]["steps"]
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts and all(c["with"]["persist-credentials"] is False for c in checkouts)


def test_the_ignore_list_for_generated_code_is_a_glob_list():
    assert "**/node_modules/**" in hygiene.JSCPD_IGNORE
    assert "**/*.pb.go" in hygiene.JSCPD_IGNORE
    assert all(g.startswith("**/") for g in hygiene.JSCPD_IGNORE)


def test_the_module_writes_outputs_the_workflow_reads(workflow, monkeypatch, tmp_path):
    outputs = {k for k in workflow["jobs"]["check"]["outputs"] if k != "cache"}
    declared = {
        k.split("steps.run.outputs.")[1].split(" ")[0]
        for k in map(str, workflow["jobs"]["check"]["outputs"].values())
        if "steps.run" in k
    }
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    gha.write_outputs({k: "x" for k in declared})
    assert declared == outputs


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
