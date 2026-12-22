"""mutation.yml, pr mode: which sources a pull request puts under mutation (docs/mutation.md).

A pull request mutates the sources it changed and the sources covered by a test it changed or deleted.
A test covers the sources it imports directly: its imports in Python, the crate or the
module that owns it in Rust. Imports of imports are not followed. An edited test covers what its
base and its head both import. An edit inside a `#[cfg(test)] mod` of a Rust source is a test edit,
and the file that holds it is the module it covers.
"""

from __future__ import annotations

import ast
import posixpath
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ciwf import changed_base, gha
from ciwf.gha import CiwfError

SOURCE_SUFFIXES = {
    "cargo-mutants": (".rs",),
    "mutmut": (".py",),
}
TEST_FILE = re.compile(r"(^|/)(tests?)/|(^|/)(test_[^/]*\.py|conftest\.py)$|_test\.py$|(^|/)(tests?|[^/]*_tests?)\.rs$")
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
    `base...HEAD`: what the pull request changed, not what its target did since. A base commit with no common
    ancestor (a force push of unrelated history) is an error: the diff would be two-dot."""
    choice = changed_base.choose(event, input_base="", pr_base=pr_base, merge_group_base="", push_before=push_before)
    try:
        base = changed_base.resolve(choice, "HEAD")
    except CiwfError as exc:
        raise RunError(str(exc)) from exc
    if base == changed_base.empty_tree_commit():
        return base  # no history to share: every file is in the change
    done = subprocess.run(["git", "merge-base", base, "HEAD"], capture_output=True, text=True, check=False)
    if done.returncode != 0 or not done.stdout.strip():
        why = " ".join(done.stderr.split()) or "no common ancestor"
        raise RunError(f"HEAD and the base {base} share no history ({why}), so the change is unknown")
    return done.stdout.strip()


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


def base_text(base: str, path: str) -> str | None:
    """The text of the repository-relative `path` at `base`, or None when it does not exist there."""
    shown = subprocess.run(["git", "show", f"{base}:{path}"], capture_output=True, check=False)
    return shown.stdout.decode("utf-8", errors="replace") if shown.returncode == 0 else None


def read_tests(tests: list[str], root: str, base: str) -> dict[str, list[str]]:
    """Root-relative test path -> the texts whose imports it covers: its text in the checkout and its text at
    `base`, each when it exists. A test the change deleted has only the base text; an added one only the head
    text. Both sides count, because an edit that drops an import leaves the module it imported under test."""
    texts: dict[str, list[str]] = {}
    for rel in tests:
        path = Path(gha.from_root(rel, root))
        versions = [path.read_text(encoding="utf-8", errors="replace")] if path.is_file() else []
        old = base_text(base, gha.from_root(rel, root))
        if old is not None:
            versions.append(old)
        texts[rel] = versions
    return texts


@dataclass(frozen=True)
class Hunk:
    """One hunk of `git diff -U0`: the base lines it replaces and the head lines that replace them, each as
    (first, last), inclusive. An empty side has last < first and `first` is the line before the gap."""

    old: tuple[int, int]
    new: tuple[int, int]

    def new_touched(self) -> tuple[int, int]:
        """The head lines the hunk touches. A pure deletion touches the two lines around the gap."""
        first, last = self.new
        return (max(first, 1), first + 1) if last < first else (first, last)


HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def parse_hunks(diff: str) -> list[Hunk]:
    hunks = []
    for m in HUNK_HEADER.finditer(diff):
        old_start, old_len, new_start, new_len = int(m[1]), int(m[2] or 1), int(m[3]), int(m[4] or 1)
        hunks.append(Hunk((old_start, old_start + old_len - 1), (new_start, new_start + new_len - 1)))
    return hunks


def file_hunks(base: str, path: str) -> list[Hunk]:
    """The hunks of the repository-relative `path` between `base` and HEAD."""
    done = subprocess.run(
        ["git", "diff", "--no-color", "-U0", "--no-renames", base, "HEAD", "--", f":(literal){path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise RunError(f"git diff of {path} against {base} failed: {' '.join(done.stderr.split())}")
    return parse_hunks(done.stdout)


def mask_rust(text: str) -> str:
    """`text` with comments and the insides of string and character literals blanked, newlines kept, so braces
    and attributes can be found without being fooled by them."""
    out = list(text)
    n, i = len(text), 0

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        two = text[i : i + 2]
        if two == "//":
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif two == "/*":
            depth, j = 1, i + 2
            while j < n and depth:
                if text[j : j + 2] == "/*":
                    depth, j = depth + 1, j + 2
                elif text[j : j + 2] == "*/":
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif text[i] == "r" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")) and re.match(r'r#*"', text[i:]):
            hashes = len(re.match(r"r(#*)", text[i:])[1])  # type: ignore[index]
            close = text.find('"' + "#" * hashes, i + 2 + hashes)
            end = n if close < 0 else close + 1 + hashes
            blank(i + 1, end)
            i = end
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            blank(i + 1, j)
            i = j + 1
        elif text[i] == "'":
            if text[i + 1 : i + 2] == "\\":
                close = text.find("'", i + 3)
                end = n if close < 0 else close
            elif text[i + 2 : i + 3] == "'":
                end = i + 2
            else:
                i += 1  # a lifetime
                continue
            blank(i + 1, end)
            i = end + 1
        else:
            i += 1
    return "".join(out)


CFG_TEST_MOD = re.compile(r"#\[cfg\(test\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*\{")


def inline_test_regions(text: str) -> list[tuple[int, int]]:
    """(first, last) line of each `#[cfg(test)] mod name { ... }` in a Rust source, attribute line to closing brace."""
    masked = mask_rust(text)
    regions = []
    for m in CFG_TEST_MOD.finditer(masked):
        depth, j = 0, m.end() - 1
        while j < len(masked):
            depth += masked[j] == "{"
            depth -= masked[j] == "}"
            if depth == 0:
                break
            j += 1
        regions.append((masked.count("\n", 0, m.start()) + 1, masked.count("\n", 0, j) + 1))
    return regions


def overlaps(span: tuple[int, int], other: tuple[int, int]) -> bool:
    return span[0] <= other[1] and other[0] <= span[1]


def edits_inline_rust_tests(old: str | None, new: str, hunks: list[Hunk]) -> bool:
    """True when a hunk adds, changes or removes lines of a `#[cfg(test)] mod`: its new side lies in one of the
    head's, or its old side in one of the base's. `old` is None for a file the change adds."""
    head = inline_test_regions(new)
    base = inline_test_regions(old) if old is not None else []
    for h in hunks:
        if h.new[1] >= h.new[0] and any(overlaps(h.new, r) for r in head):
            return True
        if h.old[1] >= h.old[0] and any(overlaps(h.old, r) for r in base):
            return True
    return False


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


def covered_sources(tool: str, tests: dict[str, list[str]], project: Path) -> list[str]:
    """Sources the given tests (root-relative path -> its texts, base and head) cover, relative to the project."""
    found: set[str] = set()
    for rel, texts in tests.items():
        if tool == "mutmut":
            for text in texts:
                found |= python_sources(rel, text, project)
        else:
            found |= rust_sources(rel, project)
    return sorted(s for s in found if is_source(s, tool))


def inline_tested_sources(sources: list[str], root: str, base: str) -> list[str]:
    """The Rust sources (root-relative) whose `#[cfg(test)] mod` the change edits or removes lines of. cargo-mutants
    skips a test body, so such an edit mutates nothing by line: the source is the module the test covers."""
    found = []
    for rel in sources:
        path = gha.from_root(rel, root)
        head = Path(path)
        text = head.read_text(encoding="utf-8", errors="replace") if head.is_file() else ""
        if edits_inline_rust_tests(base_text(base, path), text, file_hunks(base, path)):
            found.append(rel)
    return found
