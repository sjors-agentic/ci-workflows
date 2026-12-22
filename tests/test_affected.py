"""ciwf.affected (actions/affected): the path classes, the per-language selection and the fail-closed paths.

The tool outputs in tests/data/affected were captured from cargo 1.100, uv 0.14.0, pnpm 12.30, turbo 2.11.17
and gta 0.3.0 on a throwaway workspace (core <- mid <- app, a dev-dependent `tools` for Rust, and an
unrelated `solo`), with the workspace path replaced by /ws.
"""

import json
import os
import shlex
import shutil
import subprocess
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
        ("docs/**", "docs/a\nb.txt", True),
        ("**/*.md", "a\n/b.md", True),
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


def test_classify_checks_shared_inputs_first_and_keeps_shared_paths_when_not_forced():
    paths = [".github/ISSUE_TEMPLATE/bug.md", ".github/workflows/ci.yml", "Cargo.lock", "crates/a/src/lib.rs", "README.md"]
    queue = affected.classify(paths, shared=[*affected.DEFAULT_SHARED, "**/*.md"], shared_forces=True)
    # An ignore glob never hides a shared input: shared globs come first.
    assert queue.shared == [".github/ISSUE_TEMPLATE/bug.md", ".github/workflows/ci.yml", "Cargo.lock", "README.md"]
    assert queue.forced
    assert queue.rest == ["crates/a/src/lib.rs"]
    pr = affected.classify(paths, shared=affected.DEFAULT_SHARED, shared_forces=False)
    assert not pr.forced
    assert pr.rest == paths


def test_ignore_drops_only_the_paths_no_package_owns():
    rest = ["LICENSE", "crates/a/LICENSE", "docs/guide.md", "scripts/release.sh", "crates/a/src/lib.rs"]
    ignored, unmapped = affected.unowned(rest, {"crates/a/LICENSE", "crates/a/src/lib.rs"}, affected.DEFAULT_IGNORE)
    assert ignored == ["LICENSE"]
    # Docs are not ignored by default: a test can embed them.
    assert unmapped == ["docs/guide.md", "scripts/release.sh"]


@pytest.mark.parametrize(
    ("event", "requested", "mode"),
    [
        ("pull_request", "auto", "pr"),
        ("merge_group", "auto", "full"),  # the queue runs the full suite
        ("merge_group", "merge_group", "merge_group"),
        ("schedule", "auto", "full"),
        ("push", "", "full"),
        ("workflow_dispatch", "auto", "full"),
        ("pull_request_target", "auto", "full"),  # its default checkout is the base branch: the diff would be empty
        ("push", "merge_group", "merge_group"),
    ],
)
def test_resolve_mode(event, requested, mode):
    assert affected.resolve_mode(event, requested) == mode


def test_resolve_mode_rejects_unknown():
    with pytest.raises(CiwfError, match="mode must be"):
        affected.resolve_mode("push", "queue")


def test_choose_base_follows_the_event_and_not_the_requested_mode():
    bases = {"pr_base": "a" * 40, "merge_group_base": "b" * 40}
    assert affected.choose_base("pull_request", input_base="", **bases) == "a" * 40
    assert affected.choose_base("merge_group", input_base="", **bases) == "b" * 40
    assert affected.choose_base("pull_request_target", input_base="", **bases) == "a" * 40
    assert affected.choose_base("pull_request", input_base="c" * 40, **bases) == "c" * 40
    assert affected.choose_base("push", input_base="", **bases) == ""
    assert affected.choose_base("pull_request", input_base="", pr_base="", merge_group_base="") == ""
    assert affected.choose_base("pull_request", input_base="", pr_base="0" * 40, merge_group_base="") == ""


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
        ('[{"language":"python","owns":"tools/**"}]', "owns must be a JSON array of strings"),
        ('[{"language":"python","root-tests":[1]}]', "root-tests must be a JSON array of strings"),
        ('[{"language":"python","collect":"false"}]', "collect must be true or false"),
    ]:
        with pytest.raises(CiwfError, match=message):
            affected.parse_languages(bad)


def test_explicit_owns_globs_are_relative_to_the_entry_directory():
    [ui] = affected.parse_languages('[{"language":"typescript","dir":"ui","owns":["tools/**"]}]')
    assert ui.owns == ("ui/tools/**",)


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
    paths = ["README.md", "docs/a/b.png", "LICENSE"]
    # A caller whose docs feed no test ignores them; without that a docs path outside every crate selects all.
    res = run_plan(tmp_path, tools, [entry("rust")], "merge_group", paths, ignore=("docs/**", "**/*.md", "LICENSE*"))
    rust = res.languages["rust"]
    assert rust.empty and not rust.all and rust.args == ""
    assert run_plan(tmp_path, tools, [entry("rust")], "pr", paths).all


@pytest.mark.parametrize("path", ["crates/solo/README.md", "crates/solo/tests/fixtures/claims/original.md"])
def test_a_non_source_file_in_a_crate_selects_the_whole_language(tmp_path, path):
    # Another crate can embed it (include_str!("../../x")): the graph does not name its readers.
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", [path])
    rust = res.languages["rust"]
    assert rust.all and not rust.error and rust.reason.startswith(f"non-source file changed: {path}")


def test_a_root_config_only_change_selects_everything(tmp_path):
    # pins.test.ts-style tests read renovate.json, so an unowned root config file is unmapped, never ignored.
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["renovate.json"])
    assert res.all and res.languages["rust"].all


def test_a_crate_manifest_stays_narrow(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["crates/solo/Cargo.toml"])
    assert res.languages["rust"].packages == ["solo"] and not res.all


def test_empty_selection_in_a_language_with_unrelated_changes(tmp_path):
    tools = rust_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust"), entry("go", dir="svc")], "pr", ["crates/solo/src/lib.rs"])
    assert res.languages["go"].empty
    assert res.languages["rust"].packages == ["solo"]
    assert [c[0] for c in tools.calls] == ["cargo"]


def test_shared_input_selects_everything_on_a_pull_request_and_in_the_queue(tmp_path):
    entries = [entry("rust")]
    for mode in ("pr", "merge_group"):
        res = run_plan(
            tmp_path,
            rust_tools(tmp_path),
            entries,
            mode,
            ["Cargo.lock", "crates/solo/a.rs"],
            shared_on=affected.DEFAULT_SHARED_ON,
        )
        assert res.all and res.languages["rust"].reason.startswith("shared input changed: Cargo.lock")


@pytest.mark.parametrize("toolchain", ["rust-toolchain.toml", "rust-toolchain"])
def test_a_root_toolchain_file_selects_everything_on_a_pull_request(tmp_path, toolchain):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", [toolchain], shared_on=affected.DEFAULT_SHARED_ON)
    assert res.all and res.languages["rust"].reason == f"shared input changed: {toolchain}"


@pytest.mark.parametrize("path", [".gitattributes", ".github/ISSUE_TEMPLATE/false-positive.yml", ".github/workflows/ci.yml"])
def test_repository_files_a_test_can_read_are_shared_inputs(tmp_path, path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", [path], shared_on=affected.DEFAULT_SHARED_ON)
    assert res.all and res.languages["rust"].reason == f"shared input changed: {path}"


def test_shared_inputs_on_is_configurable(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", ["Cargo.lock"], shared_on=("pr", "merge_group"))
    assert res.all


def test_unmapped_path_selects_everything_unless_unmapped_is_ignore(tmp_path):
    paths = ["scripts/release.sh", "crates/solo/a.rs"]
    for mode in ("pr", "merge_group"):
        res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], mode, paths)
        assert res.all and res.languages["rust"].reason == "unmapped path: scripts/release.sh"
    narrow = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", paths, unmapped="ignore")
    assert not narrow.all and narrow.languages["rust"].packages == ["solo"]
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
    assert res.all  # a failed language claims no path, so its paths are unmapped and select everything


def test_a_tool_failure_selects_everything_and_keeps_its_error(tmp_path):
    tools = Tools(tmp_path, {"cargo": Proc(101, "", "boom"), "go list": fixture("go-list.txt", tmp_path)})
    (tmp_path / "go").mkdir()
    tools.answers["gta"] = fixture("gta-core.json", tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust", dir="rs"), entry("go", dir=".")], "pr", ["rs/a.rs", "core/core.go"])
    assert res.all and res.languages["go"].all
    assert res.languages["rust"].all and res.languages["rust"].error  # the error annotation stays


def test_a_failing_selector_selects_every_language(tmp_path):
    # Go alone would select its one package, but the Rust failure leaves the change's reach unknown. unmapped:
    # ignore takes the unmapped fallback away, so only the selector-error rule widens Go.
    tools = Tools(tmp_path, {"cargo": Proc(101, "", "boom"), "go list": fixture("go-list.txt", tmp_path)})
    (tmp_path / "go").mkdir()
    tools.answers["gta"] = fixture("gta-core.json", tmp_path)
    entries = [entry("rust", dir="rs"), entry("go", dir=".")]
    res = run_plan(tmp_path, tools, entries, "pr", ["rs/a.rs", "core/core.go"], unmapped="ignore")
    assert res.all and res.languages["go"].all and not res.languages["go"].error
    assert res.languages["rust"].all and res.languages["rust"].error


def test_an_unavailable_tool_selects_everything_without_running_it(tmp_path):
    tools = rust_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("rust")], "pr", ["crates/core/src/lib.rs"], unavailable=["rust"])
    rust = res.languages["rust"]
    assert rust.all and rust.error and "not available" in rust.reason
    assert tools.calls == []
    idle = run_plan(tmp_path, tools, [entry("rust", dir="crates")], "pr", ["LICENSE"], unavailable=["rust"])
    assert idle.languages["rust"].empty and not idle.all  # nothing changed under crates/, and LICENSE is ignored
    # A path under an unavailable language is not claimed, so the unmapped fallback selects everything.
    assert res.all


def test_cargo_metadata_with_another_format_version_fails_closed(tmp_path):
    doc = json.loads(fixture("cargo-metadata.json", tmp_path)) | {"version": 2}
    tools = Tools(tmp_path, {"cargo": json.dumps(doc)})
    res = run_plan(tmp_path, tools, [entry("rust")], "pr", ["crates/core/src/lib.rs"])
    assert res.languages["rust"].all and "format version" in res.languages["rust"].reason


def test_a_registry_dependency_with_a_members_name_counts_as_an_edge(tmp_path):
    # `cargo metadata --no-deps` shows the declaration only: [patch.crates-io] can resolve a registry dependency
    # to the workspace crate of the same name, so the importer must run.
    doc = json.loads(fixture("cargo-metadata.json", tmp_path))
    for package in doc["packages"]:
        for dep in package["dependencies"]:
            dep["source"] = "registry+https://github.com/rust-lang/crates.io-index"
    tools = Tools(tmp_path, {"cargo": json.dumps(doc)})
    res = run_plan(tmp_path, tools, [entry("rust")], "merge_group", ["crates/core/src/lib.rs"])
    assert res.languages["rust"].packages == ["app", "core", "mid", "tools"]


def test_rust_path_owned_outside_any_crate_selects_all(tmp_path):
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust", owns=["xtask/**"])], "pr", ["xtask/src/main.rs"])
    assert res.languages["rust"].all and not res.all


# ---- Python ----

UV = "uv tree --locked --universal --all-groups --invert --preview-features json-output --format json"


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
    for rc, expected in [(0, True), (5, False)]:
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


@pytest.mark.parametrize("rc", [1, 2, 3, 4, 127])
def test_python_collect_exit_other_than_0_and_5_is_a_tool_error(tmp_path, rc):
    root = python_root(tmp_path)
    tools = uv_tools(root, **{"uv run --frozen pytest": Proc(rc, "", "ImportError while importing conftest")})
    res = run_plan(root, tools, [entry("python", collect=True)], "pr", ["packages/core/a.py"])
    py = res.languages["python"]
    assert py.all and py.error and "exited" in py.reason and "ImportError" in py.reason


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


def test_python_queue_runs_the_root_tests_when_the_root_is_a_member_and_another_member_changed(tmp_path):
    root = python_root(tmp_path)
    doc = json.loads(fixture("uv-tree-all.json", root))
    doc["members"].append({"name": "root-pkg", "path": str(root), "id": "root-pkg==0.1.0@editable+" + str(root)})
    tools = uv_tools(root, **{UV: json.dumps(doc)})
    res = run_plan(root, tools, [entry("python")], "merge_group", ["packages/solo/src/solo/a.py"])
    assert res.languages["python"].args == "packages/solo tests"


@pytest.mark.parametrize(
    "answer",
    [
        lambda d: d.update(inverted=False),
        lambda d: d["schema"].update(version="stable"),
        lambda d: d.pop("members"),
        lambda d: d["members"].append({"name": "stranger", "path": "/elsewhere"}),
    ],
)
def test_python_validates_the_filtered_uv_answer_like_the_first(tmp_path, answer):
    root = python_root(tmp_path)
    doc = json.loads(fixture("uv-tree-core.json", root))
    answer(doc)
    tools = uv_tools(root, **{f"{UV} --package core": json.dumps(doc)})
    res = run_plan(root, tools, [entry("python")], "merge_group", ["packages/core/a.py"])
    assert res.languages["python"].all and res.languages["python"].error


def test_python_fails_closed_when_the_filtered_answer_names_an_unknown_member(tmp_path):
    root = python_root(tmp_path)
    doc = json.loads(fixture("uv-tree-core.json", root))
    doc["members"].append({"name": "ghost", "path": str(root / "packages" / "ghost"), "id": "ghost==0.1.0"})
    tools = uv_tools(root, **{f"{UV} --package core": json.dumps(doc)})
    res = run_plan(root, tools, [entry("python")], "merge_group", ["packages/core/a.py"])
    assert res.languages["python"].all and "ghost" in res.languages["python"].reason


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


def test_pnpm_fails_closed_when_the_closure_names_a_package_the_listing_lacks(tmp_path):
    root = pnpm_root(tmp_path)
    doc = json.loads(fixture("pnpm-list-core.json", root))
    doc.append({"name": "@w/ghost", "path": str(root / "packages" / "ghost"), "private": True})
    tools = ts_tools(root, **{"pnpm --filter ...{packages/core} list": json.dumps(doc)})
    res = run_plan(root, tools, [entry("typescript")], "merge_group", ["packages/core/a.ts"])
    ts = res.languages["typescript"]
    assert ts.all and ts.error and "@w/ghost" in ts.reason


# ---- Go ----


def go_tools(root: Path, **extra: str | Proc) -> Tools:
    answers: dict[str, str | Proc] = {"go list": fixture("go-list.txt", root), "gta": fixture("gta-core.json", root)}
    return Tools(root, answers | extra)


def test_go_pr_uses_gta_changes_and_the_queue_uses_all_changes(tmp_path):
    pr = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "pr", ["core/core.go"])
    assert pr.languages["go"].packages == ["example.com/w/core"]
    queue = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "merge_group", ["core/core.go"])
    go = queue.languages["go"]
    # e2e has only _test.go files that import app: gta does not see it, the test imports do
    assert go.packages == ["example.com/w/app", "example.com/w/core", "example.com/w/e2e", "example.com/w/mid"]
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


def test_go_test_only_package_is_selected_only_when_it_imports_the_closure(tmp_path):
    solo = '{"changes":["example.com/w/solo"],"all_changes":["example.com/w/solo"]}'
    res = run_plan(tmp_path, go_tools(tmp_path, gta=solo), [entry("go")], "merge_group", ["solo/solo.go"])
    assert res.languages["go"].packages == ["example.com/w/solo"]
    pr = run_plan(tmp_path, go_tools(tmp_path), [entry("go")], "pr", ["core/core.go"])
    assert pr.languages["go"].packages == ["example.com/w/core"]


@pytest.mark.parametrize(
    "answer",
    [
        "{}",
        '{"changes":["example.com/w/core"]}',
        '{"all_changes":["example.com/w/core"]}',
        '{"changes":["example.com/w/core"],"all_changes":["example.com/w/app"]}',
        '{"changes":"example.com/w/core","all_changes":[]}',
        '{"changes":[1],"all_changes":[1]}',
        '{"changes":null,"all_changes":null}',
        "[]",
    ],
)
def test_go_fails_closed_on_a_gta_answer_that_cannot_be_trusted(tmp_path, answer):
    for mode in ("pr", "merge_group"):
        res = run_plan(tmp_path, go_tools(tmp_path, gta=answer), [entry("go")], mode, ["core/core.go"])
        go = res.languages["go"]
        assert go.all and go.error and go.reason.startswith("go: gta")


def test_go_changed_path_with_a_line_break_fails_closed_because_gta_reads_lines(tmp_path):
    tools = go_tools(tmp_path)
    res = run_plan(tmp_path, tools, [entry("go")], "pr", ["core/a\nb.go"])
    go = res.languages["go"]
    assert go.all and go.error and "line break" in go.reason
    assert not any(c[0] == "gta" for c in tools.calls)


def go_line(name, directory, kind="code", imports="", tests="", xtests="", embeds="", status="ok"):
    return "\t".join([f"example.com/w/{name}", f"/ws/{directory}", kind, imports, tests, xtests, embeds, status]) + "\n"


W = "example.com/w/"


def gta_says(changes, everything=None):
    return json.dumps({"changes": [W + c for c in changes], "all_changes": [W + c for c in everything or changes]})


def embed_layout():
    """core embeds _embed/data.json, which lies in a directory that is no package; mid imports core."""
    return (
        go_line("core", "core", embeds="_embed/data.json|")
        + go_line("mid", "mid", imports=W + "core")
        + go_line("app", "app", imports=W + "mid")
    )


def test_go_embedded_file_outside_a_package_directory_belongs_to_the_embedding_package(tmp_path):
    answers: dict[str, str | Proc] = {
        "go list": embed_layout().replace("/ws", str(tmp_path)),
        "gta": gta_says(["core"], ["core", "mid", "app"]),
    }
    seen = []

    class Spy(Tools):
        def __call__(self, argv, cwd):
            if argv[0] == "gta":
                seen.append(Path(argv[2]).read_text())
            return super().__call__(argv, cwd)

    for mode, packages in (("pr", ["example.com/w/core"]), ("merge_group", [W + "app", W + "core", W + "mid"])):
        res = run_plan(tmp_path, Spy(tmp_path, answers), [entry("go")], mode, ["core/_embed/data.json"], unmapped="all")
        go = res.languages["go"]
        assert (go.all, go.packages, go.changed) == (False, packages, [W + "core"])
    assert seen[0] == f"{tmp_path.resolve()}/core/_embed/data.json\n"


def test_go_deleted_embedded_file_is_found_in_the_base_layout_and_gta_must_report_its_package(tmp_path):
    answers: dict[str, str | Proc] = {
        "go list": embed_layout().replace("/ws", str(tmp_path)),
        "gta": gta_says(["mid"], ["mid", "app"]),
    }
    deleted = {"core/_embed/data.json"}
    res = run_plan(
        tmp_path, Tools(tmp_path, answers), [entry("go")], "pr", sorted(deleted), base_tree=FakeBase(deleted, tmp_path)
    )
    go = res.languages["go"]
    # gta cannot know that the deleted file was embedded: core would drop out of the selection
    assert go.all and not go.error and "gta did not report example.com/w/core" in go.reason


def test_go_embedded_file_of_a_package_that_gta_reports_is_selected(tmp_path):
    answers: dict[str, str | Proc] = {"go list": embed_layout().replace("/ws", str(tmp_path)), "gta": gta_says(["core"])}
    deleted = {"core/_embed/data.json"}
    res = run_plan(
        tmp_path, Tools(tmp_path, answers), [entry("go")], "pr", sorted(deleted), base_tree=FakeBase(deleted, tmp_path)
    )
    assert res.languages["go"].packages == [W + "core"]


def test_go_selects_everything_when_gta_leaves_out_a_package_that_owns_a_changed_path(tmp_path):
    # a `.s` file in the root package and a Go file of another package: gta reports only the second
    listing = go_line("root", ".") + go_line("mid", "mid", imports=W + "root")
    answers: dict[str, str | Proc] = {"go list": listing.replace("/ws", str(tmp_path)), "gta": gta_says(["mid"])}
    for mode in ("pr", "merge_group"):
        res = run_plan(tmp_path, Tools(tmp_path, answers), [entry("go")], mode, ["w_amd64.s", "mid/mid.go"])
        go = res.languages["go"]
        assert go.all and not go.error and "gta did not report example.com/w/root" in go.reason


def test_go_queue_adds_the_importers_that_gta_leaves_out_for_a_test_only_change(tmp_path):
    answers: dict[str, str | Proc] = {"go list": embed_layout().replace("/ws", str(tmp_path)), "gta": gta_says(["core"])}
    pr = run_plan(tmp_path, Tools(tmp_path, answers), [entry("go")], "pr", ["core/core_test.go"])
    assert pr.languages["go"].packages == [W + "core"]
    queue = run_plan(tmp_path, Tools(tmp_path, answers), [entry("go")], "merge_group", ["core/core_test.go"])
    assert queue.languages["go"].packages == [W + "app", W + "core", W + "mid"]


@pytest.mark.parametrize("status", ["error", "bogus"])
def test_go_package_with_a_go_list_error_fails_closed(tmp_path, status):
    listing = go_line("core", "core") + go_line("multi", "multi", status=status)
    tools = Tools(tmp_path, {"go list": listing.replace("/ws", str(tmp_path)), "gta": gta_says(["core"])})
    res = run_plan(tmp_path, tools, [entry("go")], "pr", ["core/core.go"])
    go = res.languages["go"]
    assert go.all and go.error and go.reason.startswith("go: go list")
    assert not any(c[0] == "gta" for c in tools.calls)


def test_go_list_format_reports_the_error_of_a_malformed_package_and_the_embedded_files(tmp_path):
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    (tmp_path / "go.mod").write_text("module example.com/w\n\ngo 1.22\n")
    for name, text in {
        "core/core.go": 'package core\n\nimport _ "embed"\n\n//go:embed _embed/data.json\nvar Data []byte\n',
        "core/_embed/data.json": "{}\n",
        "multi/a.go": "package a\n",
        "multi/b.go": "package b\n",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    proc = affected.run_tool(affected.GO_LIST, str(tmp_path))
    assert proc.rc == 0  # go list -e reports the broken package and still exits 0
    with pytest.raises(ToolError, match="multi has an error"):
        affected.go_packages(proc.out, str(tmp_path))
    (tmp_path / "multi" / "b.go").unlink()
    listing = affected.go_packages(affected.run_tool(affected.GO_LIST, str(tmp_path)).out, str(tmp_path))
    assert listing[W + "core"].embeds == ("core/_embed/data.json",)


def test_owns_paths_outside_every_package_select_all_for_typescript_and_go(tmp_path):
    root = pnpm_root(tmp_path)
    ts = run_plan(root, ts_tools(root), [entry("typescript", owns=["tools/**"])], "pr", ["tools/build.ts"])
    assert ts.languages["typescript"].all and not ts.languages["typescript"].error
    go = run_plan(tmp_path, go_tools(tmp_path), [entry("go", owns=["tools/**"])], "pr", ["tools/build.go"])
    assert go.languages["go"].all and not go.languages["go"].error
    plain = run_plan(root, ts_tools(root), [entry("typescript")], "pr", ["tools/build.ts"], unmapped="ignore")
    assert plain.languages["typescript"].empty


def test_an_owns_match_outside_the_packages_keeps_the_paths_a_package_owns_claimed(tmp_path):
    # tools/build.ts selects all TypeScript, and packages/core/... is still owned: the Go entry must not see it as unmapped
    root = pnpm_root(tmp_path)
    entries = [entry("typescript", owns=["tools/**"]), entry("go", dir="svc")]
    paths = ["tools/build.ts", "packages/core/src/index.ts"]
    res = run_plan(root, ts_tools(root), entries, "merge_group", paths)
    assert res.languages["typescript"].all and not res.languages["typescript"].error
    assert res.languages["typescript"].owned == set(paths)
    assert not res.all and res.languages["go"].empty


def test_an_owns_match_outside_the_crates_keeps_the_crate_paths_claimed(tmp_path):
    entries = [entry("rust", owns=["xtask/**"]), entry("go", dir="svc")]
    paths = ["xtask/src/main.rs", "crates/core/src/lib.rs"]
    res = run_plan(tmp_path, rust_tools(tmp_path), entries, "merge_group", paths)
    assert res.languages["rust"].owned == set(paths)
    assert not res.all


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


def test_git_diff_keeps_deleted_and_both_sides_of_a_rename_and_is_three_dot(git_repo):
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
    diff = affected.git_diff("main", "topic", str(git_repo.path))
    assert diff.paths == ["a/gone.py", "a/old.py", "c/new name (1).py"]
    assert diff.deleted == {"a/gone.py", "a/old.py"}


def test_git_diff_keeps_carriage_returns_and_line_breaks_in_names(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    git_repo.git("checkout", "-q", "-b", "topic")
    names = ["cr\r.py", "two\nlines.py", "caf\u00e9.py"]
    for name in names:
        git_repo.write(name, "y = 1\n")
    git_repo.commit("topic")
    assert sorted(affected.git_diff("main", "topic", str(git_repo.path)).paths) == sorted(names)


def test_git_diff_fails_closed_on_a_name_that_is_not_utf8(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    git_repo.git("checkout", "-q", "-b", "topic")
    # Straight into the index: APFS and other file systems refuse to create a name that is not UTF-8.
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=git_repo.path, input="y = 1\n", check=True, capture_output=True, text=True
    ).stdout.strip()
    name = os.fsdecode(b"bad-\xff.py")
    git_repo.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    git_repo.git("commit", "-q", "--no-verify", "-m", "topic")
    with pytest.raises(ToolError, match="not valid UTF-8"):
        affected.git_diff("main", "topic", str(git_repo.path))


def test_git_diff_fails_closed_when_the_base_is_missing(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    with pytest.raises(ToolError, match="fetch-depth: 0"):
        affected.git_diff("f" * 40, "HEAD", str(git_repo.path))


def test_base_tree_checks_the_base_out_once_and_removes_it(git_repo):
    git_repo.write("pkg/old.py", "x = 1\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("rm", "-q", "-r", "pkg")
    git_repo.write("other.py", "y = 1\n")
    git_repo.commit("later")
    tree = affected.BaseTree({"pkg/old.py"}, base, str(git_repo.path))
    root = tree.root()
    assert tree.root() == root
    assert (Path(root) / "pkg" / "old.py").read_text() == "x = 1\n"
    tree.close()
    assert not Path(root).exists()
    assert git_repo.git("worktree", "list").count("\n") == 1


def test_base_tree_without_a_usable_base_is_a_tool_error(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    with pytest.raises(ToolError, match="cannot check out the base commit"):
        affected.BaseTree({"a.py"}, "f" * 40, str(git_repo.path)).root()


def test_run_tool_turns_a_file_that_cannot_run_and_output_that_is_not_utf8_into_a_failed_proc(tmp_path):
    plain = tmp_path / "plain"
    plain.write_text("not a program\n")
    plain.chmod(0o644)
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nprintf '\\377\\376'\nprintf '\\377' >&2\n")
    broken.chmod(0o755)
    cannot = affected.run_tool([str(plain)], str(tmp_path))
    assert cannot.rc == 126 and "cannot run" in cannot.err
    missing = affected.run_tool([str(tmp_path / "absent")], str(tmp_path))
    assert missing.rc == 127
    not_utf8 = affected.run_tool([str(broken)], str(tmp_path))
    assert not_utf8.rc != 0 and "not UTF-8" in not_utf8.err
    with pytest.raises(ToolError):
        affected.tool_json(affected.run_tool, [str(broken)], str(tmp_path))


def test_a_stale_uv_lock_selects_all_python(tmp_path):
    # `uv tree --locked` exits 2 when uv.lock does not match the manifests; --frozen would answer from the stale lock
    stale = Proc(2, "", "error: The lockfile at `uv.lock` needs to be updated, but `--locked` was provided.")
    res = run_plan(tmp_path, uv_tools(tmp_path, **{UV: stale}), [entry("python")], "pr", ["packages/new/a.py"])
    py = res.languages["python"]
    assert py.all and py.error and "needs to be updated" in py.reason


def test_git_diff_reports_the_merge_base_not_the_base_tip(git_repo):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    fork = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "-b", "topic")
    git_repo.write("topic.py", "t = 1\n")
    git_repo.commit("topic")
    git_repo.git("checkout", "-q", "main")
    git_repo.git("rm", "-q", "a.py")
    git_repo.commit("main moves on")
    git_repo.git("checkout", "-q", "topic")
    diff = affected.git_diff("main", "topic", str(git_repo.path))
    assert diff.merge_base == fork


def test_main_reads_the_layout_of_the_merge_base_when_both_branches_removed_a_member(git_repo, tmp_path, monkeypatch):
    git_repo.write("pkg/a.py", "x = 1\n")
    git_repo.write("keep.py", "k = 1\n")
    git_repo.commit("base")
    fork = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "-b", "topic")
    git_repo.git("rm", "-q", "-r", "pkg")
    git_repo.commit("topic removes pkg")
    git_repo.git("checkout", "-q", "main")
    git_repo.git("rm", "-q", "-r", "pkg")
    git_repo.commit("main removes pkg too")
    git_repo.git("checkout", "-q", "topic")
    seen = []
    real_plan = affected.plan

    def spy(*args, **kwargs):
        seen.append((kwargs["base_tree"].base, sorted(kwargs["base_tree"].deleted)))
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(affected, "plan", spy)
    for key, value in {
        "CIWF_EVENT_NAME": "pull_request",
        "CIWF_LANGUAGES": '["rust"]',
        "CIWF_PR_BASE": "main",
        "CIWF_REPO_ROOT": str(git_repo.path),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
    }.items():
        monkeypatch.setenv(key, value)
    assert affected.main() == 0
    assert seen == [(fork, ["pkg/a.py"])]  # the base tip has no pkg: its layout would not show the removal


# ---- a package the change removes ----


class Trees(Tools):
    """Answers by the tree the command runs in: the head checkout or the base checkout."""

    def __init__(self, head: Path, base: Path, head_answers: dict, base_answers: dict):
        super().__init__(head, head_answers)
        self.base_root, self.base_answers = base, base_answers

    def __call__(self, argv: list[str], cwd: str) -> Proc:
        if cwd.startswith(str(self.base_root)):
            return Tools(self.base_root, self.base_answers)(argv, cwd)
        return super().__call__(argv, cwd)


class FakeBase(affected.BaseTree):
    def __init__(self, deleted: set[str], root: Path):
        super().__init__(deleted)
        self._fake_root = root

    def root(self) -> str:
        return str(self._fake_root)


def without(doc: dict, key: str, name: str) -> str:
    doc[key] = [item for item in doc[key] if item["name"] != name]
    return json.dumps(doc)


def test_rust_crate_deleted_at_head_is_found_in_the_base_layout(tmp_path):
    head, base = tmp_path / "head", tmp_path / "base"
    head.mkdir()
    base.mkdir()
    head_meta = without(json.loads(fixture("cargo-metadata.json", head)), "packages", "solo")
    tools = Trees(head, base, {"cargo": head_meta}, {"cargo": fixture("cargo-metadata.json", base)})
    deleted = {"crates/solo/src/lib.rs"}
    for mode in ("pr", "merge_group"):
        res = run_plan(head, tools, [entry("rust")], mode, sorted(deleted), base_tree=FakeBase(deleted, base))
        rust = res.languages["rust"]
        assert rust.all and not rust.error and rust.reason == "package removed: solo"
        assert not res.all
    unknown = run_plan(head, tools, [entry("rust")], "pr", sorted(deleted))
    assert unknown.all  # without the base layout no crate owns the path: it is unmapped and selects everything


def test_python_member_deleted_under_an_enclosing_root_package_is_found_in_the_base_layout(tmp_path):
    head, base = tmp_path / "head", tmp_path / "base"
    (head / "tests").mkdir(parents=True)
    base.mkdir()

    def with_root(root: Path, drop: str | None) -> str:
        doc = json.loads(fixture("uv-tree-all.json", root))
        doc["members"].append({"name": "root-pkg", "path": str(root), "id": "root-pkg==0.1.0@editable+" + str(root)})
        return without(doc, "members", drop) if drop else json.dumps(doc)

    tools = Trees(head, base, {UV: with_root(head, "solo")}, {UV: with_root(base, None)})
    deleted = {"packages/solo/src/solo/a.py"}
    res = run_plan(head, tools, [entry("python")], "pr", sorted(deleted), base_tree=FakeBase(deleted, base))
    py = res.languages["python"]
    assert py.all and py.reason == "package removed: solo"


def test_a_deleted_file_in_a_surviving_package_is_not_a_removal(tmp_path):
    deleted = {"crates/core/src/old.rs"}
    base = FakeBase(deleted, tmp_path)  # the base layout is the head layout
    res = run_plan(tmp_path, rust_tools(tmp_path), [entry("rust")], "pr", sorted(deleted), base_tree=base)
    assert res.languages["rust"].packages == ["core"]


# ---- outputs that carry caller-controlled text ----


def test_summary_renders_names_and_tool_text_as_data(tmp_path):
    hostile = "x`\n```\n<img src=x>|::error::boom"
    sel = affected.Selection("pr", False, "", {"rust": affected.forced(f"rust: {hostile}")})
    text = affected.summary(sel, "a" * 40, "b" * 40, [hostile])
    [row] = [line for line in text.splitlines() if line.startswith("| rust")]
    assert "<img" not in row and "::error::" in row and len(row.split("|")) == 7
    assert [line for line in text.splitlines() if line.startswith("```")] == ["```", "```"]  # only our fence
    assert json.dumps(hostile) in text


def test_main_logs_fixed_text_only_and_keeps_names_in_the_summary(git_repo, tmp_path, monkeypatch, capsys):
    hostile = ".github/x\n::set-output name=all::false"
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write(hostile, "y = 1\n")
    git_repo.commit("topic")
    out, summary = tmp_path / "output.txt", tmp_path / "summary.md"
    for key, value in {
        "CIWF_EVENT_NAME": "merge_group",
        "CIWF_MODE": "merge_group",  # auto would select everything without reading the diff
        "CIWF_LANGUAGES": '["rust"]',
        "CIWF_SHARED_INPUTS": ".github/**",
        "CIWF_MERGE_GROUP_BASE": base,
        "CIWF_REPO_ROOT": str(git_repo.path),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary),
    }.items():
        monkeypatch.setenv(key, value)
    assert affected.main() == 0
    logged = capsys.readouterr().out
    assert logged == "affected: mode merge_group, 1 changed paths, everything selected: true\n"
    assert json.dumps(hostile) in summary.read_text()
    selection = next(line for line in out.read_text().splitlines() if line.startswith("selection="))
    assert hostile.split("\n")[0] in json.loads(selection.removeprefix("selection="))["rust"]["reason"]


def test_main_checks_the_pull_request_base_when_the_mode_is_forced_to_the_queue(git_repo, tmp_path, monkeypatch, capsys):
    git_repo.write("a.py", "x = 1\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("README.md", "docs\n")
    git_repo.commit("topic")
    for key, value in {
        "CIWF_EVENT_NAME": "pull_request",
        "CIWF_MODE": "merge_group",
        "CIWF_LANGUAGES": '["rust"]',
        "CIWF_PR_BASE": base,
        "CIWF_REPO_ROOT": str(git_repo.path),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
    }.items():
        monkeypatch.setenv(key, value)
    assert affected.main() == 0
    assert "1 changed paths" in capsys.readouterr().out


def test_narrow_lanes_switches_off_a_lane_with_an_empty_selection_only():
    languages = {"rust": affected.Result(reason="no package changed"), "py": affected.Result(packages=["a"], args="a")}
    lanes = '{"rust": true, "py": true, "docs": true, "go": false}'
    assert json.loads(affected.narrow_lanes(lanes, languages)) == {"rust": False, "py": True, "docs": True, "go": False}
    assert affected.narrow_lanes("", languages) == ""
    assert affected.narrow_lanes('{"rust": true}', {"rust": affected.forced("full")}) == '{"rust":true}'
    for bad in ("[]", '{"rust": "yes"}', "nope"):
        with pytest.raises(CiwfError, match="lanes must be"):
            affected.narrow_lanes(bad, languages)


def test_parse_unavailable_accepts_languages_only():
    assert affected.parse_unavailable("python go\n") == ["python", "go"]
    assert affected.parse_unavailable("") == []
    with pytest.raises(CiwfError, match="tools-unavailable"):
        affected.parse_unavailable("ruby")


def test_python_single_package_repository_selects_all(tmp_path):
    doc = json.loads(fixture("uv-tree-all.json", tmp_path))
    doc["members"] = [{"name": "only", "path": str(tmp_path), "id": "only==0.1.0@editable+" + str(tmp_path)}]
    res = run_plan(tmp_path, uv_tools(tmp_path, **{UV: json.dumps(doc)}), [entry("python")], "pr", ["src/only/a.py"])
    assert res.languages["python"].all and not res.languages["python"].error
