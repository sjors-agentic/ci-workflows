"""ciwf.affected (actions/affected): the path classes, the per-language selection and the fail-closed paths.

The tool outputs in tests/data/affected were captured from cargo 1.100, uv 0.14.0, pnpm 12.30, turbo 2.11.17
and gta 0.3.0 on a throwaway workspace (core <- mid <- app, a dev-dependent `tools` for Rust, and an
unrelated `solo`), with the workspace path replaced by /ws.
"""

import json
import shlex
from pathlib import Path

import pytest
from ciwf import affected
from ciwf.affected import Entry, Proc, ToolError
from ciwf.gha import CiwfError

DATA = Path(__file__).parent / "data" / "affected"


def fixture(name: str, root: Path) -> str:
    return (DATA / name).read_text(encoding="utf-8").replace("/ws", str(root))


class Tools:
    """A runner that answers by the first words of the command and records every command."""

    def __init__(self, root: Path, answers: dict[str, str | Proc]):
        self.root = root
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], cwd: str) -> Proc:
        self.calls.append(argv)
        line = " ".join(argv)
        for prefix, answer in self.answers.items():
            if line.startswith(prefix):
                return answer if isinstance(answer, Proc) else Proc(0, answer, "")
        return Proc(127, "", f"no answer for {line}")


def entry(language: str, **fields) -> Entry:
    spec = {"language": language, **fields}
    return affected.parse_languages(json.dumps([spec]))[0]


def run_plan(root: Path, tools: Tools, entries: list[Entry], mode: str, paths: list[str], **fields):
    options = {"ignore": affected.DEFAULT_IGNORE, "shared": affected.DEFAULT_SHARED, "shared_on": ("merge_group",)}
    options |= {"unmapped": "auto", **fields}
    return affected.plan(entries, mode, paths, run=tools, repo_root=str(root), **options)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**/*.md", "README.md", True),
        ("**/*.md", "a/b/c.md", True),
        ("**/*.md", "a/b/c.mdx", False),
        ("docs/**", "docs/a/b.txt", True),
        ("docs/**", "docs", False),
        ("*.lock", "a/b.lock", False),
        ("Cargo.lock", "crates/a/Cargo.lock", False),
        ("/conftest.py", "conftest.py", True),
        ("LICENSE*", "LICENSE-MIT", True),
        ("Taskfile.y*ml", "Taskfile.yaml", True),
        ("**/*.schema.json", "x/y.schema.json", True),
    ],
)
def test_glob(pattern, path, expected):
    assert affected.matches_any([pattern], path) is expected


def test_classify_orders_ignore_before_shared_and_keeps_shared_paths_when_not_forced():
    paths = [".github/ISSUE_TEMPLATE/bug.md", ".github/workflows/ci.yml", "Cargo.lock", "crates/a/src/lib.rs", "README.md"]
    kwargs = {"ignore": affected.DEFAULT_IGNORE, "shared": affected.DEFAULT_SHARED}
    queue = affected.classify(paths, shared_forces=True, **kwargs)
    assert queue.ignored == [".github/ISSUE_TEMPLATE/bug.md", "README.md"]
    assert queue.shared == [".github/workflows/ci.yml", "Cargo.lock"]
    assert queue.forced
    assert queue.rest == ["crates/a/src/lib.rs"]
    pr = affected.classify(paths, shared_forces=False, **kwargs)
    assert not pr.forced
    assert pr.rest == [".github/workflows/ci.yml", "Cargo.lock", "crates/a/src/lib.rs"]


@pytest.mark.parametrize(
    ("event", "requested", "mode"),
    [
        ("pull_request", "auto", "pr"),
        ("merge_group", "auto", "merge_group"),
        ("schedule", "auto", "full"),
        ("push", "", "full"),
        ("workflow_dispatch", "auto", "full"),
        ("push", "merge_group", "merge_group"),
    ],
)
def test_resolve_mode(event, requested, mode):
    assert affected.resolve_mode(event, requested) == mode


def test_resolve_mode_rejects_unknown():
    with pytest.raises(CiwfError, match="mode must be"):
        affected.resolve_mode("push", "queue")


def test_choose_base_uses_the_events_base_not_head_parent():
    pr = {"pr_base": "a" * 40, "merge_group_base": "b" * 40}
    assert affected.choose_base("pr", input_base="", **pr) == "a" * 40
    assert affected.choose_base("merge_group", input_base="", **pr) == "b" * 40
    assert affected.choose_base("pr", input_base="c" * 40, **pr) == "c" * 40
    assert affected.choose_base("pr", input_base="", pr_base="", merge_group_base="") == ""
    assert affected.choose_base("pr", input_base="", pr_base="0" * 40, merge_group_base="") == ""


def test_parse_languages_defaults_and_errors():
    [py] = affected.parse_languages('["python"]')
    assert (py.id, py.dir, py.owns, py.root_tests) == ("python", ".", ("tests/**", "tools/**"), ("tests",))
    [ui] = affected.parse_languages('[{"id":"ui","language":"typescript","dir":"ui/"}]')
    assert (ui.id, ui.dir) == ("ui", "ui")
    for bad, message in [
        ("[]", "non-empty"),
        ('["ruby"]', "is not one of"),
        ('[{"language":"rust","tests":1}]', "unknown key"),
        ('["rust","rust"]', "unique"),
        ('[{"language":"rust","dir":".."}]', "inside the repository"),
    ]:
        with pytest.raises(CiwfError, match=message):
            affected.parse_languages(bad)


def rust_tools(root: Path) -> Tools:
    return Tools(root, {"cargo metadata --no-deps": fixture("cargo-metadata.json", root)})


def test_rust_pr_selects_only_the_changed_crate(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["crates/core/src/lib.rs"])
    rust = res.languages["rust"]
    assert (rust.changed, rust.packages, rust.args, rust.reason) == (["core"], ["core"], "-p core", "modified")


def test_rust_queue_adds_transitive_and_dev_dependents(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "merge_group", ["crates/core/src/lib.rs"])
    rust = res.languages["rust"]
    assert rust.changed == ["core"]
    assert rust.packages == ["app", "core", "mid", "tools"]
    assert shlex.split(rust.args) == ["-p", "app", "-p", "core", "-p", "mid", "-p", "tools"]
    assert rust.reason == "affected"


def test_rust_leaf_change_has_no_dependents_and_deleted_files_count(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "merge_group", ["crates/app/src/old.rs"])
    assert res.languages["rust"].packages == ["app"]


def test_docs_only_change_selects_nothing_and_runs_no_tool(tmp_path):
    tools = rust_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust")], "merge_group", ["README.md", "docs/a/b.png", "LICENSE"])
    rust = res.languages["rust"]
    assert rust.empty and not rust.all and rust.args == ""
    assert tools.calls == []


def test_empty_selection_in_a_language_with_unrelated_changes(tmp_path):
    tools = rust_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust"), entry("go", dir="svc")], "pr", ["crates/solo/src/lib.rs"])
    assert res.languages["go"].empty
    assert res.languages["rust"].packages == ["solo"]
    assert [c[0] for c in tools.calls] == ["cargo"]


def test_shared_input_selects_everything_in_the_queue_only(tmp_path):
    entries = [entry("rust")]
    queue = run_plan(tmp_path, rust_tools(tmp_path), entries, "merge_group", ["Cargo.lock", "crates/solo/a.rs"])
    assert queue.all and queue.languages["rust"].all
    assert queue.languages["rust"].reason.startswith("shared input changed: Cargo.lock")
    pr = run_plan(tmp_path, rust_tools(tmp_path), entries, "pr", ["Cargo.lock", "crates/solo/a.rs"])
    assert not pr.all and pr.languages["rust"].packages == ["solo"]


def test_shared_inputs_on_is_configurable(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["Cargo.lock"], shared_on=("pr", "merge_group"))
    assert res.all


def test_unmapped_path_forces_all_in_the_queue_and_is_ignored_on_a_pull_request(tmp_path):
    paths = ["scripts/release.sh", "crates/solo/a.rs"]
    queue = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "merge_group", paths)
    assert queue.all and queue.languages["rust"].reason == "unmapped path: scripts/release.sh"
    pr = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", paths)
    assert not pr.all and pr.languages["rust"].packages == ["solo"]
    strict = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", paths, unmapped="all")
    assert strict.all
    lax = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "merge_group", paths, unmapped="ignore")
    assert not lax.all


def test_a_path_owned_by_another_language_is_not_unmapped(tmp_path):
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "pnpm-workspace.yaml").write_text("packages: []\n")

    def under_ui(name: str) -> str:
        return fixture(name, tmp_path).replace(str(tmp_path), str(tmp_path / "ui"))

    tools = Tools(
        tmp_path,
        {
            "cargo metadata": fixture("cargo-metadata.json", tmp_path),
            "pnpm --filter ...{packages/solo} list": under_ui("pnpm-list-solo.json"),
            "pnpm list": under_ui("pnpm-list.json"),
        },
    )
    entries = [entry("rust"), entry("typescript", id="ui", dir="ui")]
    res = run_plan(tmp_path, tools, entries, "merge_group", ["crates/solo/a.rs", "ui/packages/solo/a.ts"])
    assert not res.all
    assert res.languages["rust"].packages == ["solo"]
    assert res.languages["ui"].packages == ["@w/solo"]
    assert res.languages["ui"].args == "packages/solo/"


@pytest.mark.parametrize(
    "answer",
    [Proc(101, "", "error: could not find Cargo.toml"), Proc(127, "", "cargo: command not found"), Proc(0, "not json", "")],
)
def test_a_tool_failure_makes_that_language_all_with_the_reason(tmp_path, answer):
    tools = Tools(tmp_path, {"cargo": answer})
    res = run_plan(tmp_path, tools, [entry("rust")], "pr", ["crates/core/src/lib.rs"])
    rust = res.languages["rust"]
    assert rust.all and rust.error and rust.reason.startswith("rust: ")
    assert not res.all


def test_a_tool_failure_does_not_all_the_other_languages(tmp_path):
    tools = Tools(tmp_path, {"cargo": Proc(101, "", "boom"), "go list": fixture("go-list.txt", tmp_path)})
    (tmp_path / "go").mkdir()
    tools.answers["gta"] = fixture("gta-core.json", tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust", dir="rs"), entry("go", dir=".")], "pr", ["rs/a.rs", "core/core.go"])
    assert res.languages["rust"].all
    assert res.languages["go"].packages == ["example.com/w/core"]


def test_cargo_metadata_with_another_format_version_fails_closed(tmp_path):
    doc = json.loads(fixture("cargo-metadata.json", tmp_path)) | {"version": 2}
    tools = Tools(tmp_path, {"cargo": json.dumps(doc)})
    res = run_plan(tmp_path, tools, [entry("rust")], "pr", ["crates/core/src/lib.rs"])
    assert res.languages["rust"].all and "format version" in res.languages["rust"].reason


def test_a_registry_crate_with_a_members_name_is_not_an_edge(tmp_path):
    doc = json.loads(fixture("cargo-metadata.json", tmp_path))
    for package in doc["packages"]:
        for dep in package["dependencies"]:
            dep["source"] = "registry+https://github.com/rust-lang/crates.io-index"
    tools = Tools(tmp_path, {"cargo": json.dumps(doc)})
    res = run_plan(tmp_path, tools, [entry("rust")], "merge_group", ["crates/core/src/lib.rs"])
    assert res.languages["rust"].packages == ["core"]


def test_rust_path_owned_outside_any_crate_selects_all(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust", owns=["xtask/**"])], "pr", ["xtask/src/main.rs"])
    assert res.languages["rust"].all and not res.all


# ---- Python ----

UV = "uv tree --frozen --universal --all-groups --invert --preview-features json-output --format json"


def uv_tools(root: Path, **extra: str | Proc) -> Tools:
    answers: dict[str, str | Proc] = {
        f"{UV} --package core": fixture("uv-tree-core.json", root),
        f"{UV} --package solo": fixture("uv-tree-solo.json", root),
        UV: fixture("uv-tree-all.json", root),
    }
    return Tools(root, answers | extra)


def python_root(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    return tmp_path


def test_python_pr_runs_the_changed_member_and_not_the_root_tests(tmp_path):
    root = python_root(tmp_path)
    tools = uv_tools(root)
    res = run_plan(root, tools, [entry("python")], "pr", ["packages/core/src/core/__init__.py"])
    py = res.languages["python"]
    assert (py.changed, py.packages, py.args) == (["core"], ["core"], "packages/core")
    assert len(tools.calls) == 1  # the member list; no dependents on a pull request


def test_python_queue_adds_dependents_through_uv_tree_and_the_root_tests(tmp_path):
    root = python_root(tmp_path)
    tools = uv_tools(root)
    res = run_plan(root, tools, [entry("python")], "merge_group", ["packages/core/tests/test_core.py"])
    py = res.languages["python"]
    assert py.packages == ["app", "core", "mid"]
    assert shlex.split(py.args) == ["packages/app", "packages/core", "packages/mid", "tests"]
    assert any(c[-2:] == ["--package", "core"] for c in tools.calls)


def test_python_root_owned_path_runs_only_the_root_tests_on_a_pull_request(tmp_path):
    root = python_root(tmp_path)
    res = run_plan(root, uv_tools(root), [entry("python")], "pr", ["tests/test_cli.py", "tools/gen.py"])
    py = res.languages["python"]
    assert py.packages == [] and py.args == "tests" and not py.empty and py.reason == "modified"


def test_python_root_owned_path_without_a_test_directory_selects_all(tmp_path):
    res = run_plan(tmp_path, uv_tools(tmp_path), [entry("python")], "pr", ["tools/gen.py"])
    assert res.languages["python"].all


def test_python_unrelated_member_in_the_queue_still_runs_the_root_tests(tmp_path):
    root = python_root(tmp_path)
    res = run_plan(root, uv_tools(root), [entry("python")], "merge_group", ["packages/solo/src/solo/a.py"])
    assert res.languages["python"].args == "packages/solo tests"


def test_python_collect_reports_whether_tests_are_expected(tmp_path):
    root = python_root(tmp_path)
    for rc, expected in [(0, True), (5, False), (2, True)]:
        tools = uv_tools(root, **{"uv run --frozen pytest": Proc(rc, "", "")})
        res = run_plan(
            root,
            tools,
            [entry("python", collect=True, **{"collect-args": "-m 'not slow'"})],
            "pr",
            ["packages/core/a.py"],
        )
        assert res.languages["python"].tests_expected is expected
        collect = next(c for c in tools.calls if c[:3] == ["uv", "run", "--frozen"])
        assert collect[-3:] == ["-m", "not slow", "packages/core"]


def test_python_without_collect_leaves_tests_expected_unset(tmp_path):
    res = run_plan(tmp_path, uv_tools(tmp_path), [entry("python")], "pr", ["packages/core/a.py"])
    assert res.languages["python"].tests_expected is None
    assert "tests-expected" not in res.languages["python"].as_json()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["schema"].update(version="stable"), "schema version"),
        (lambda d: d.update(inverted=False), "not inverted"),
        (lambda d: d.pop("members"), "members"),
        (lambda d: d["members"][0].pop("path"), "path"),
    ],
)
def test_python_fails_closed_when_uv_tree_changes_shape(tmp_path, change, message):
    doc = json.loads(fixture("uv-tree-all.json", tmp_path))
    change(doc)
    tools = uv_tools(tmp_path, **{UV: json.dumps(doc)})
    res = run_plan(tmp_path, tools, [entry("python")], "pr", ["packages/core/a.py"])
    assert res.languages["python"].all and message in res.languages["python"].reason


def test_python_fails_closed_when_the_closure_lacks_the_changed_member(tmp_path):
    root = python_root(tmp_path)
    tools = uv_tools(root, **{f"{UV} --package core": fixture("uv-tree-solo.json", root)})
    res = run_plan(root, tools, [entry("python")], "merge_group", ["packages/core/a.py"])
    assert res.languages["python"].all and "does not contain" in res.languages["python"].reason


def test_python_root_package_runs_the_root_tests(tmp_path):
    root = python_root(tmp_path)
    doc = json.loads(fixture("uv-tree-all.json", root))
    doc["members"].append({"name": "root-pkg", "path": str(root), "id": "root-pkg==0.1.0@editable+" + str(root)})
    tools = uv_tools(root, **{UV: json.dumps(doc)})
    res = run_plan(root, tools, [entry("python")], "pr", ["tests/test_x.py"])
    py = res.languages["python"]
    assert py.changed == ["root-pkg"] and py.args == "tests"


# ---- TypeScript ----


def ts_tools(root: Path, **extra: str | Proc) -> Tools:
    answers: dict[str, str | Proc] = {
        "pnpm --filter ...{packages/core} list": fixture("pnpm-list-core.json", root),
        "pnpm --filter ...{packages/solo} list": fixture("pnpm-list-solo.json", root),
        "pnpm list": fixture("pnpm-list.json", root),
    }
    return Tools(root, answers | extra)


def pnpm_root(tmp_path: Path) -> Path:
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - packages/*\n")
    return tmp_path


def test_pnpm_pr_selects_the_changed_package_directory(tmp_path):
    root = pnpm_root(tmp_path)
    res = run_plan(root, ts_tools(root), [entry("typescript")], "pr", ["packages/core/src/index.ts"])
    ts = res.languages["typescript"]
    assert (ts.changed, ts.packages, ts.args) == (["@w/core"], ["@w/core"], "packages/core/")


def test_pnpm_queue_uses_a_directory_selector_for_the_dependents(tmp_path):
    root = pnpm_root(tmp_path)
    tools = ts_tools(root)
    res = run_plan(root, tools, [entry("typescript")], "merge_group", ["packages/core/src/index.ts"])
    ts = res.languages["typescript"]
    assert ts.packages == ["@w/app", "@w/core", "@w/mid"]
    assert ts.args == "packages/app/ packages/core/ packages/mid/"
    assert ["pnpm", "--filter", "...{packages/core}", "list", "-r", "--depth", "-1", "--json"] in tools.calls


def test_pnpm_workspace_root_is_not_a_package(tmp_path):
    root = pnpm_root(tmp_path)
    res = run_plan(root, ts_tools(root), [entry("typescript")], "merge_group", ["src/root.ts", "packages/solo/a.ts"])
    # src/root.ts belongs to no package: unmapped in the queue, so everything runs.
    assert res.all and res.languages["typescript"].reason == "unmapped path: src/root.ts"


def test_turbo_is_used_without_a_pnpm_workspace_and_needs_turbo_json(tmp_path):
    (tmp_path / "turbo.json").write_text("{}")
    tools = Tools(
        tmp_path,
        {
            "turbo ls --filter ...{packages/core}": fixture("turbo-ls-core.json", tmp_path),
            "turbo ls": fixture("turbo-ls.json", tmp_path),
        },
    )
    res = run_plan(tmp_path, tools, [entry("typescript")], "merge_group", ["packages/core/a.ts"])
    assert res.languages["typescript"].args == "packages/app/ packages/core/ packages/mid/"
    bare = tmp_path / "bare"
    bare.mkdir()
    res = run_plan(bare, tools, [entry("typescript")], "pr", ["packages/core/a.ts"])
    assert res.languages["typescript"].all and "pnpm-workspace.yaml" in res.languages["typescript"].reason


def test_pnpm_fails_closed_on_an_unexpected_shape(tmp_path):
    root = pnpm_root(tmp_path)
    tools = ts_tools(root, **{"pnpm list": '{"not": "a list"}'})
    res = run_plan(root, tools, [entry("typescript")], "pr", ["packages/core/a.ts"])
    assert res.languages["typescript"].all


# ---- Go ----


def go_tools(root: Path, **extra: str | Proc) -> Tools:
    answers: dict[str, str | Proc] = {"go list": fixture("go-list.txt", root), "gta": fixture("gta-core.json", root)}
    return Tools(root, answers | extra)


def test_go_pr_uses_gta_changes_and_the_queue_uses_all_changes(tmp_path):
    pr = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "pr", ["core/core.go"])
    assert pr.languages["go"].packages == ["example.com/w/core"]
    queue = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "merge_group", ["core/core.go"])
    go = queue.languages["go"]
    assert go.packages == ["example.com/w/app", "example.com/w/core", "example.com/w/mid"]
    assert go.args == "" and not go.empty


def test_go_passes_absolute_paths_to_gta(tmp_path):
    seen = []

    class Spy(Tools):
        def __call__(self, argv, cwd):
            if argv[0] == "gta":
                seen.append(Path(argv[2]).read_text())
            return super().__call__(argv, cwd)

    tools = Spy(tmp_path, go_tools(tmp_path).answers)
    run_plan(tmp_path, tools, [entry("go")], "pr", ["core/core.go", "core/testdata/x.txt"])
    assert seen == [f"{tmp_path.resolve()}/core/core.go\n{tmp_path.resolve()}/core/testdata/x.txt\n"]


def test_go_file_outside_a_package_directory_is_unmapped(tmp_path):
    res = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "merge_group", ["core/assets/logo.txt"])
    assert res.all and "unmapped path" in res.languages["go"].reason


def test_go_package_missing_from_go_list_is_dropped_and_empty_gta_fails_closed(tmp_path):
    tools = go_tools(tmp_path, gta='{"changes":["example.com/w/gone"],"all_changes":["example.com/w/gone"]}')
    res = run_plan(tmp_path, tools, [entry("go")], "pr", ["core/core.go"])
    assert res.languages["go"].all and "no package" in res.languages["go"].reason


def test_go_fails_closed_without_the_gta_fields(tmp_path):
    res = run_plan(tmp_path, go_tools(tmp_path, gta="{}"), [entry("go")], "pr", ["core/core.go"])
    assert res.languages["go"].all and "gta" in res.languages["go"].reason


# ---- modes, outputs, git ----


def test_full_mode_selects_everything_without_a_diff(tmp_path):
    tools = rust_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust"), entry("go")], "full", [])
    assert res.all and all(r.all for r in res.languages.values())
    assert tools.calls == []


def test_result_json_has_the_documented_fields(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["crates/core/src/lib.rs"])
    assert res.languages["rust"].as_json() == {
        "all": False,
        "empty": False,
        "changed": ["core"],
        "packages": ["core"],
        "args": "-p core",
        "reason": "modified",
    }


def test_reverse_closure_follows_chains_and_cycles():
    deps = {"a": {"b"}, "b": {"c", "a"}, "c": set()}
    assert affected.reverse_closure(["a"], deps) == ["a", "b", "c"]
    assert affected.reverse_closure([], deps) == []


def test_git_paths_keeps_deleted_and_both_sides_of_a_rename_and_is_three_dot(git_repo):
    git_repo.write("a/old.py", "x = 1\n" * 20)
    git_repo.write("a/gone.py", "y = 1\n")
    git_repo.write("b/keep.py", "z = 1\n")
    git_repo.commit("base")
    git_repo.git("checkout", "-q", "-b", "topic")
    (git_repo.path / "c").mkdir()
    git_repo.git("mv", "a/old.py", "c/new name (1).py")
    git_repo.git("rm", "-q", "a/gone.py")
    git_repo.commit("topic")
    git_repo.git("checkout", "-q", "main")
    git_repo.write("b/main_only.py", "m = 1\n")
    git_repo.commit("main moves on")
    git_repo.git("checkout", "-q", "topic")
    assert affected.git_paths("main", "topic", str(git_repo.path)) == ["a/gone.py", "a/old.py", "c/new name (1).py"]


def test_git_paths_fails_closed_when_the_base_is_missing(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    with pytest.raises(ToolError, match="fetch-depth: 0"):
        affected.git_paths("f" * 40, "HEAD", str(git_repo.path))


def test_python_single_package_repository_selects_all(tmp_path):
    doc = json.loads(fixture("uv-tree-all.json", tmp_path))
    doc["members"] = [{"name": "only", "path": str(tmp_path), "id": "only==0.1.0@editable+" + str(tmp_path)}]
    res = run_plan(tmp_path, uv_tools(tmp_path, **{UV: json.dumps(doc)}), [entry("python")], "pr", ["src/only/a.py"])
    assert res.languages["python"].all and not res.languages["python"].error
