"""ciwf.mutation_scope: which sources a pull request puts under mutation."""

from __future__ import annotations

import pytest
from ciwf import mutation_scope as scope


def test_only_this_tools_sources_under_root_are_mutated():
    changed = ["ui/src/a.py", "ui/tests/b.py", "ui/README.md", "api/src/c.py", "ui/src/d.py", "ui/src/a.py"]
    assert scope.changed_sources(changed, "mutmut", "ui") == ["src/a.py", "src/d.py"]
    assert scope.changed_sources(["src/a.py", "tests/test_a.py", "src/conftest.py", "src/b_test.py", "x.rs"], "mutmut", ".") == [
        "src/a.py"
    ]
    assert scope.changed_sources(["src/lib.rs", "src/a.py", "src/tests.rs", "src/util_test.rs"], "cargo-mutants", ".") == [
        "src/lib.rs"
    ]


@pytest.fixture
def project(tmp_path):
    def write(rel: str, text: str = "") -> None:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    write.root = tmp_path  # type: ignore[attr-defined]
    return write


def covered(tool: str, project, tests: dict[str, str]) -> list[str]:
    return scope.covered_sources(tool, {rel: [text] for rel, text in tests.items()}, project.root)


def test_a_python_test_covers_the_modules_it_imports(project):
    for rel in ("pkg/__init__.py", "pkg/mod.py", "pkg/sub/__init__.py", "pkg/sub/deep.py", "pkg/unused.py", "other.py"):
        project(rel)
    text = "import pkg.mod\nfrom pkg.sub import deep\nfrom pkg import sub as s\nimport os, json\nimport other\n"
    assert covered("mutmut", project, {"tests/test_a.py": text}) == [
        "other.py",
        "pkg/__init__.py",
        "pkg/mod.py",
        "pkg/sub/__init__.py",
        "pkg/sub/deep.py",
    ]


def test_a_python_test_finds_modules_under_src_and_through_relative_imports(project):
    for rel in ("src/pkg/__init__.py", "src/pkg/mod.py", "tests/helpers.py", "tests/unit/helper2.py", "tests/unit/peer.py"):
        project(rel)
    text = "from pkg.mod import f\nfrom .. import helpers\nfrom ..helpers import g\nfrom . import peer\n"
    # helpers.py and peer.py lie under tests/, so they are test files and not sources
    assert covered("mutmut", project, {"tests/unit/test_a.py": text}) == ["src/pkg/mod.py"]
    project("tests/unit/shared.py")
    assert scope.python_sources("tests/unit/test_a.py", "from . import shared", project.root) == {"tests/unit/shared.py"}


def test_a_python_import_that_leaves_the_project_or_does_not_parse_covers_nothing(project):
    project("pkg/mod.py")
    assert covered("mutmut", project, {"tests/test_a.py": "from ... import x", "tests/test_b.py": "def ("}) == []
    assert covered("mutmut", project, {"tests/test_a.py": "from pkg.mod import f"}) == ["pkg/mod.py"]


def test_a_rust_integration_test_covers_every_source_of_its_crate(project):
    for rel in (
        "crates/a/Cargo.toml",
        "crates/a/src/lib.rs",
        "crates/a/src/util.rs",
        "crates/a/src/util_test.rs",
        "crates/b/src/lib.rs",
    ):
        project(rel)
    assert covered("cargo-mutants", project, {"crates/a/tests/it.rs": ""}) == ["crates/a/src/lib.rs", "crates/a/src/util.rs"]
    # no Cargo.toml above the test: no crate
    assert covered("cargo-mutants", project, {"crates/b/tests/it.rs": ""}) == []


def test_a_rust_test_module_covers_the_module_that_owns_it(project):
    for rel in ("Cargo.toml", "src/lib.rs", "src/net.rs", "src/db/mod.rs", "src/db/tests.rs", "src/other.rs"):
        project(rel)
    assert scope.rust_sources("src/db/tests.rs", project.root) == {"src/db/mod.rs"}
    assert scope.rust_sources("src/net_tests.rs", project.root) == {"src/net.rs"}
    assert scope.rust_sources("src/tests.rs", project.root) == {"src/lib.rs"}
    assert scope.rust_sources("src/tests/cases.rs", project.root) == {"src/lib.rs"}
    assert scope.rust_sources("benches/x.rs", project.root) == set()


def test_the_base_of_a_pull_request_is_its_merge_base_so_the_diff_is_three_dot(git_repo):
    git_repo.write("a.txt", "1\n")
    git_repo.commit("fork point")
    fork = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "-b", "pr")
    git_repo.write("pr.txt", "pr\n")
    git_repo.commit("pr change")
    git_repo.git("checkout", "-q", "main")
    git_repo.write("main.txt", "main\n")
    git_repo.commit("target moved on")
    target_tip = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "pr")
    base = scope.diff_base("pull_request", target_tip, "")
    assert base == fork
    assert git_repo.git("diff", "--name-only", base, "HEAD").split() == ["pr.txt"]  # not main.txt, which the target added


def test_a_base_with_no_common_history_is_an_error_not_a_two_dot_diff(git_repo):
    git_repo.write("a.txt", "1\n")
    git_repo.commit("target")
    target_tip = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("checkout", "-q", "--orphan", "unrelated")
    git_repo.write("b.txt", "2\n")
    git_repo.commit("unrelated root")
    with pytest.raises(scope.RunError, match="share no history"):
        scope.diff_base("pull_request", target_tip, "")


def test_a_push_that_creates_its_branch_diffs_against_the_empty_tree(git_repo):
    """The pushed commits have no known parent: a change in the first of two must stay in the diff."""
    git_repo.write("src/lib.rs", "pub fn f() -> i32 { 1 }\n")
    git_repo.commit("root")
    git_repo.write("src/lib.rs", "pub fn f() -> i32 { 2 }\n")
    git_repo.commit("first pushed commit")
    git_repo.write("README.md", "docs\n")
    git_repo.commit("second pushed commit")
    base = scope.diff_base("push", "", "0" * 40)
    assert set(git_repo.git("diff", "--name-only", base, "HEAD").split()) == {"src/lib.rs", "README.md"}


def test_without_an_event_base_the_diff_starts_at_the_parent_or_the_empty_tree(git_repo):
    git_repo.write("src/lib.rs", "pub fn f() {}\n")
    git_repo.commit("root")
    root_base = scope.diff_base("workflow_dispatch", "", "")
    assert git_repo.git("diff", "--name-only", root_base, "HEAD").split() == ["src/lib.rs"]  # a root commit has no parent
    git_repo.write("src/lib.rs", "pub fn g() {}\n")
    git_repo.write("other.txt", "x\n")
    git_repo.commit("next")
    parent = scope.diff_base("workflow_dispatch", "", "")
    assert parent == git_repo.git("rev-parse", "HEAD~1").strip()


def test_deleted_and_renamed_away_files_are_listed_and_a_deleted_test_is_read_from_the_base(git_repo):
    git_repo.write("tests/test_a.py", "import pkg\n")
    git_repo.write("tests/test_b.py", "import pkg.b\n")
    git_repo.write("keep.py", "")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("rm", "-q", "tests/test_a.py")
    git_repo.git("mv", "tests/test_b.py", "tests/test_c.py")
    git_repo.commit("delete one, rename one")
    assert sorted(scope.deleted_files(base)) == ["tests/test_a.py", "tests/test_b.py"]
    texts = scope.read_tests(["tests/test_a.py", "tests/test_c.py", "tests/test_gone.py"], ".", base)
    assert texts == {"tests/test_a.py": ["import pkg\n"], "tests/test_c.py": ["import pkg.b\n"], "tests/test_gone.py": []}


def test_an_edited_test_covers_the_imports_of_its_base_and_its_head(git_repo):
    """Removing a test and its import of module a leaves a covered, but only the base text names it."""
    for rel in ("a.py", "b.py"):
        git_repo.write(rel, "")
    git_repo.write("tests/test_x.py", "import a\nimport b\n\n\ndef test_a():\n    a\n\n\ndef test_b():\n    b\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("tests/test_x.py", "import b\n\n\ndef test_b():\n    b\n")
    git_repo.commit("drop the test of a")
    tests = scope.read_tests(["tests/test_x.py"], ".", base)
    assert len(tests["tests/test_x.py"]) == 2
    assert scope.covered_sources("mutmut", tests, git_repo.path) == ["a.py", "b.py"]
    head_only = {"tests/test_x.py": tests["tests/test_x.py"][:1]}
    assert scope.covered_sources("mutmut", head_only, git_repo.path) == ["b.py"]


def test_a_module_the_edited_test_no_longer_imports_is_not_covered_once_the_module_is_gone(git_repo):
    git_repo.write("a.py", "")
    git_repo.write("tests/test_x.py", "import a\n")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.git("rm", "-q", "a.py")
    git_repo.write("tests/test_x.py", "x = 1\n")
    git_repo.commit("remove the module and the import")
    tests = scope.read_tests(["tests/test_x.py"], ".", base)
    assert scope.covered_sources("mutmut", tests, git_repo.path) == []


RUST_WITH_TESTS = """\
pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

#[cfg(test)]
mod tests {
    use super::*;
    // } a brace in a comment
    const S: &str = "} {";

    #[test]
    fn adds() {
        assert_eq!(add(1, 2), 3);
    }
}

pub fn sub(a: i32, b: i32) -> i32 {
    a - b
}
"""


def test_the_inline_test_module_of_a_rust_source_is_found_past_braces_in_comments_and_strings():
    assert scope.inline_test_regions(RUST_WITH_TESTS) == [(5, 15)]
    assert scope.inline_test_regions("fn f<'a>(x: &'a str) { let c = '}'; }\n#[cfg(test)]\nmod t { fn g() {} }\n") == [(2, 3)]
    assert scope.inline_test_regions("#[cfg(test)]\n#[allow(dead_code)]\npub(crate) mod t {\n}\n") == [(1, 4)]
    assert scope.inline_test_regions("// #[cfg(test)]\n// mod t {}\nfn f() {}\n") == []


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (("assert_eq!(add(1, 2), 3);", "assert_eq!(add(1, 2), 4);"), True),  # an assertion only
        (("    #[test]\n    fn adds() {\n        assert_eq!(add(1, 2), 3);\n    }\n", ""), True),  # a test removed
        (("    a + b\n", "    a + b + 0\n"), False),  # production code
        (("#[cfg(test)]\nmod tests {", "#[cfg(test)]\nmod tests {\n    // note"), True),
    ],
)
def test_an_edit_inside_an_inline_rust_test_module_is_a_test_edit_and_one_outside_is_not(git_repo, edit, expected):
    git_repo.write("src/lib.rs", RUST_WITH_TESTS)
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    old, new = edit
    assert old in RUST_WITH_TESTS
    git_repo.write("src/lib.rs", RUST_WITH_TESTS.replace(old, new))
    git_repo.commit("edit")
    assert scope.inline_tested_sources(["src/lib.rs"], ".", base) == (["src/lib.rs"] if expected else [])


def test_removing_the_whole_inline_test_module_is_a_test_edit(git_repo):
    git_repo.write("src/lib.rs", RUST_WITH_TESTS)
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("src/lib.rs", RUST_WITH_TESTS[: RUST_WITH_TESTS.index("#[cfg(test)]")])
    git_repo.commit("remove the tests")
    assert scope.inline_tested_sources(["src/lib.rs"], ".", base) == ["src/lib.rs"]


def test_hunks_give_the_head_lines_they_touch_and_a_deletion_touches_the_lines_around_the_gap():
    diff = "@@ -3,2 +3,3 @@\n@@ -10 +11,0 @@\n@@ -0,0 +1 @@\n"
    hunks = scope.parse_hunks(diff)
    assert [h.new_touched() for h in hunks] == [(3, 5), (11, 12), (1, 1)]
