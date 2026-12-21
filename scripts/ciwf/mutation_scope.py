"""mutation.yml, pr mode: which sources a pull request puts under mutation (docs/mutation.md).

A pull request mutates the sources it changed and the sources covered by a test it changed or deleted.
A test covers the sources it imports directly: its imports in Python and TypeScript, the crate or the
module that owns it in Rust. Imports of imports are not followed.
"""

from __future__ import annotations

import ast
import posixpath
import re
import subprocess
from pathlib import Path

from ciwf import changed_base, gha
from ciwf.gha import CiwfError

SOURCE_SUFFIXES = {
    "cargo-mutants": (".rs",),
    "stryker": (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte"),
    "mutmut": (".py",),
}
TEST_FILE = re.compile(
    r"(^|/)(tests?|__tests__|__mocks__)/|(^|/)(test_[^/]*\.py|conftest\.py)$|_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$"
    r"|(^|/)(tests?|[^/]*_tests?)\.rs$"
)
# What TypeScript maps a `./x.js` import to: the file a build step emits it from.
TS_EMITTED_FROM = {".js": (".ts", ".tsx"), ".mjs": (".mts",), ".cjs": (".cts",), ".jsx": (".tsx",)}
TS_IMPORT = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*["'](\.[^"'\n]*)["']""")
# Where an absolute Python import is looked up, relative to the project root.
PYTHON_SOURCE_DIRS = (".", "src")


class RunError(Exception):
    """A step failed for a reason outside the caller's inputs: the run's verdict is error."""


def changed_sources(changed: list[str], tool: str, root: str) -> list[str]:
    """Changed files this tool mutates, relative to root: its source suffixes, no test files, no other directory."""
    out = []
    for path in changed:
        rel = gha.to_root(path, root)
        if rel is not None and is_source(rel, tool):
            out.append(rel)
    return sorted(set(out))


def is_source(rel: str, tool: str) -> bool:
    return rel.endswith(SOURCE_SUFFIXES[tool]) and not TEST_FILE.search(rel)


def is_test(rel: str, tool: str) -> bool:
    return rel.endswith(SOURCE_SUFFIXES[tool]) and TEST_FILE.search(rel) is not None


def _git_out(*args: str) -> str | None:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else None


def empty_tree() -> str:
    """The id of the empty tree, which git diff accepts as a base without the object being stored."""
    return subprocess.run(
        ["git", "hash-object", "-t", "tree", "--stdin"], input="", capture_output=True, text=True, check=True
    ).stdout.strip()


def diff_base(event: str, pr_base: str, push_before: str) -> str:
    """The commit or tree the pull request's own changes start from. The comparison base is the one
    actions/changed-files uses (ciwf.changed_base: the base commit of the event, the empty tree for a push that
    creates its branch, else the parent of HEAD), so the file list and the diff name the same changes. With a
    common ancestor the base is the merge base, which makes `git diff <base> HEAD` the three-dot diff
    `base...HEAD`: what the pull request changed, not what its target did since."""
    choice = changed_base.choose(event, input_base="", pr_base=pr_base, merge_group_base="", push_before=push_before)
    try:
        base = changed_base.resolve(choice, "HEAD")
    except CiwfError as exc:
        raise RunError(str(exc)) from exc
    return _git_out("merge-base", base, "HEAD") or base


def deleted_files(base: str) -> list[str]:
    """Repository-relative paths the change deletes or renames away. actions/changed-files leaves them out."""
    done = subprocess.run(
        ["git", "diff", "-z", "--name-only", "--no-renames", "--diff-filter=D", base, "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise RunError(f"git diff against {base} failed: {' '.join(done.stderr.split())}")
    return [p for p in done.stdout.split("\0") if p]


def read_tests(tests: list[str], root: str, base: str) -> dict[str, str]:
    """Root-relative test path -> its text: from the checkout, or from `base` for a test the change deleted."""
    texts = {}
    for rel in tests:
        path = Path(gha.from_root(rel, root))
        if path.is_file():
            texts[rel] = path.read_text(encoding="utf-8", errors="replace")
            continue
        shown = subprocess.run(["git", "show", f"{base}:{gha.from_root(rel, root)}"], capture_output=True, check=False)
        texts[rel] = shown.stdout.decode("utf-8", errors="replace") if shown.returncode == 0 else ""
    return texts


def _exists(project: Path, rel: str) -> bool:
    return not rel.startswith("../") and rel != ".." and (project / rel).is_file()


def python_sources(rel: str, text: str, project: Path) -> set[str]:
    """Repository modules a test imports, resolved to files under the project. `import a.b` and `from a.b import c`
    name a/b.py or a/b/__init__.py, and `c` when it is a module; a relative import starts at the test's package."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    here = posixpath.dirname(rel) or "."
    found: set[str] = set()

    def look(base: str, parts: list[str]) -> None:
        path = posixpath.normpath(posixpath.join(base, *parts))
        for candidate in [f"{path}.py", f"{path}/__init__.py"] if parts else [f"{path}/__init__.py"]:
            if _exists(project, candidate):
                found.add(candidate)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for base in PYTHON_SOURCE_DIRS:
                    look(base, alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            parts = node.module.split(".") if node.module else []
            if node.level:
                up = here
                for _ in range(node.level - 1):
                    up = posixpath.dirname(up) or "."
                bases = [up]
            else:
                bases = list(PYTHON_SOURCE_DIRS)
            for base in bases:
                look(base, parts)
                for alias in node.names:
                    if alias.name != "*":
                        look(base, [*parts, alias.name])
    return found


def typescript_sources(rel: str, text: str, project: Path) -> set[str]:
    """Files a test imports by a relative specifier, resolved like a bundler: the exact file, `./x.js` as the
    TypeScript file it is emitted from, then the specifier plus a suffix, then its index file."""
    suffixes = SOURCE_SUFFIXES["stryker"]
    here = posixpath.dirname(rel) or "."
    found: set[str] = set()
    for spec in TS_IMPORT.findall(text):
        target = posixpath.normpath(posixpath.join(here, spec))
        stem, ext = posixpath.splitext(target)
        candidates = [target] if ext in suffixes else []
        candidates += [stem + other for other in TS_EMITTED_FROM.get(ext, ())]
        candidates += [target + s for s in suffixes] + [f"{target}/index{s}" for s in suffixes]
        hit = next((c for c in candidates if _exists(project, c)), None)
        if hit:
            found.add(hit)
    return found


def rust_sources(rel: str, project: Path) -> set[str]:
    """The sources a Rust test covers. An integration test (`<crate>/tests/...`) covers the crate: every file under
    its src. A test module in src (`foo/tests.rs`, `foo_tests.rs`, `src/tests/x.rs`) covers the module that owns it.
    The crate is the nearest directory up to the project that holds a Cargo.toml."""
    parts = rel.split("/")
    crate = next((d for d in range(len(parts) - 1, -1, -1) if (project / "/".join(parts[:d]) / "Cargo.toml").is_file()), None)
    if crate is None:
        return set()
    crate_dir = "/".join(parts[:crate])
    inside = parts[crate:]
    src_dir = posixpath.join(crate_dir, "src") if crate_dir else "src"
    if inside[0] == "tests":
        return {
            p.relative_to(project).as_posix() for p in (project / src_dir).rglob("*.rs") if not TEST_FILE.search(p.as_posix())
        }
    if inside[0] != "src":
        return set()
    name = inside[-1]
    if "tests" in inside[1:-1]:
        owner_dir = "/".join(parts[: crate + 1 + inside[1:].index("tests")])
        owner_file = ""
    elif name in ("tests.rs", "test.rs"):
        owner_dir, owner_file = posixpath.dirname(rel), ""
    else:
        owner_dir, owner_file = posixpath.dirname(rel), re.sub(r"_tests?\.rs$", "", name)
    # `foo/tests.rs` belongs to module foo: foo.rs or foo/mod.rs; in the crate's src, to lib.rs or main.rs.
    base = posixpath.join(owner_dir, owner_file) if owner_file else owner_dir
    candidates = [f"{base}.rs", f"{base}/mod.rs"] if base != src_dir else [f"{src_dir}/lib.rs", f"{src_dir}/main.rs"]
    return {c for c in candidates if _exists(project, c)}


def covered_sources(tool: str, tests: dict[str, str], project: Path) -> list[str]:
    """Sources the given tests (root-relative path -> text) cover, relative to the project."""
    found: set[str] = set()
    for rel, text in tests.items():
        if tool == "mutmut":
            found |= python_sources(rel, text, project)
        elif tool == "stryker":
            found |= typescript_sources(rel, text, project)
        else:
            found |= rust_sources(rel, project)
    return sorted(s for s in found if is_source(s, tool))
