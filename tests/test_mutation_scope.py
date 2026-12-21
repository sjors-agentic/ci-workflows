"""ciwf.mutation_scope: which sources a pull request puts under mutation."""

from __future__ import annotations

import pytest
from ciwf import mutation_scope as scope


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
    assert scope.changed_sources(changed, "stryker", "ui") == ["src/a.ts", "src/d.vue"]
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
    return scope.covered_sources(tool, tests, project.root)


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


def test_a_typescript_test_covers_the_files_it_imports_by_a_relative_path(project):
    for rel in ("src/a.ts", "src/b.tsx", "src/c/index.ts", "src/d.js", "src/e.mts", "src/util/f.ts", "src/unused.ts"):
        project(rel)
    text = """
import { a } from './a';
import B from "./b.js";
import('./c');
const d = require('./d');
export * from './e.mjs';
import f from './util/f.ts';
import react from 'react';
import '../../outside';
"""
    assert covered("stryker", project, {"src/x.test.ts": text}) == [
        "src/a.ts",
        "src/b.tsx",
        "src/c/index.ts",
        "src/d.js",
        "src/e.mts",
        "src/util/f.ts",
    ]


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
    assert texts == {"tests/test_a.py": "import pkg\n", "tests/test_c.py": "import pkg.b\n", "tests/test_gone.py": ""}
