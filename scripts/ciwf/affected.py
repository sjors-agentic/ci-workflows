"""actions/affected: the packages a change touches, and the packages that depend on them (docs/affected.md).

`python -m ciwf.affected` reads the event and the inputs from CIWF_* variables. It computes one three-dot
diff, maps each changed path to a package of every configured language, and writes one JSON object per
language entry: `all`, `empty`, `changed`, `packages`, `args`, `reason`.

The decisions are made here, not by the tools:

- a path is checked against the shared inputs, then mapped to a package. A path no package owns is ignored
  when an `ignore` glob matches it, and is unmapped otherwise; an unmapped path selects everything. So a
  README or a fixture inside a package selects that package. The mapping is the same for every language, so
  a deleted or renamed path behaves alike;
- the tools supply the package list and the dependents: `cargo metadata --no-deps` (Rust), `uv tree --invert`
  (Python), `pnpm --filter ...{dir}` or `turbo ls --filter` (TypeScript) and gta (Go);
- `pr` selects the modified packages; `merge_group` selects them plus every transitive dependent; `full` selects all;
- a tool error, a missing tool, a missing base commit or an output the code does not understand makes that language
  `all`, with the reason, and prints an error annotation. The selection never narrows after an error, and a failed
  language does not claim any path: the unmapped rule still applies to it;
- a file a package owns that is not source (a fixture, a README, a data file) selects that language in full: its
  readers are unknown. Go is exempt, because gta reports the packages that embed a file or read it as testdata.
"""

from __future__ import annotations

import functools
import html
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ciwf import gha
from ciwf.changed_base import is_unset
from ciwf.gha import CiwfError

LANGUAGES = ("rust", "python", "typescript", "go")
MODES = ("pr", "merge_group", "full")

# A match drops a path that no package owns. Every other unowned path is unmapped and selects everything. Docs,
# Markdown and root config such as renovate.json are not on the list: a test can embed or read them
# (include_str!, a contract doc, a pin check), so a repository whose tests read none of them lists them in
# `ignore` itself.
DEFAULT_IGNORE = (
    "LICENSE*",
    "CODEOWNERS",
    ".gitignore",
    ".editorconfig",
    ".copier-answers.yml",
)
# Evaluated first: a match selects everything when the mode is in shared-inputs-on (default: pr and merge_group).
# Globs are anchored at the repository root.
DEFAULT_SHARED = (
    "Cargo.lock",
    "Cargo.toml",
    "rust-toolchain.toml",
    "rust-toolchain",
    ".cargo/**",
    "uv.lock",
    "pyproject.toml",
    "conftest.py",
    "tests/conftest.py",
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "bun.lock",
    "bun.lockb",
    "package-lock.json",
    "yarn.lock",
    "turbo.json",
    "go.mod",
    "go.sum",
    "go.work",
    "go.work.sum",
    "mise.toml",
    "mise.lock",
    ".tool-versions",
    "contracts/**",
    "schemas/**",
    "**/*.schema.json",
    "**/*.proto",
    "**/*.tsp",
    # A test can read any .github file (an issue form it regenerates), and a workflow change can change any run.
    ".github/**",
    # Line endings and filters change the bytes a test reads.
    ".gitattributes",
    "Taskfile.yml",
    "Taskfile.yaml",
    "taskfiles/**",
)
DEFAULT_SHARED_ON = ("pr", "merge_group")
DEFAULT_OWNS = {"python": ("tests/**", "tools/**")}
UV_TREE = [
    *("uv", "tree", "--locked", "--universal", "--all-groups", "--invert"),
    *("--preview-features", "json-output", "--format", "json"),
]
PYTEST_NO_TESTS = 5
CARGO_METADATA = ["cargo", "metadata", "--no-deps", "--format-version", "1"]
GO_TEMPLATE = (
    "{{.ImportPath}}\t{{.Dir}}\t{{if or .GoFiles .CgoFiles}}code{{else}}tests{{end}}"
    '\t{{join .Imports " "}}\t{{join .TestImports " "}}\t{{join .XTestImports " "}}'
    "\t{{range .EmbedFiles}}{{.}}|{{end}}{{range .TestEmbedFiles}}{{.}}|{{end}}{{range .XTestEmbedFiles}}{{.}}|{{end}}"
    "\t{{if or .Error .Incomplete}}error{{else}}ok{{end}}"
)
GO_LIST = ["go", "list", "-e", "-f", GO_TEMPLATE, "./..."]


class ToolError(Exception):
    """A tool failed or printed something this code does not understand. The language falls back to `all`."""


@dataclass(frozen=True)
class Proc:
    rc: int
    out: str
    err: str


Runner = Callable[[list[str], str], Proc]


def run_tool(argv: list[str], cwd: str) -> Proc:
    """Run a tool. Anything that keeps it from giving a usable answer is a failed Proc, which the caller turns into a
    ToolError: a missing or non-executable file, and output that is not UTF-8 (a name cannot be matched)."""
    try:
        done = subprocess.run(argv, cwd=cwd, capture_output=True, check=False)
    except FileNotFoundError:
        return Proc(127, "", f"{argv[0]}: command not found")
    except OSError as exc:
        return Proc(126, "", f"{argv[0]}: cannot run: {exc.strerror or exc}")
    try:
        out = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return Proc(65, "", f"{argv[0]}: printed output that is not UTF-8")
    return Proc(done.returncode, out, done.stderr.decode("utf-8", "replace"))


def tool_json(run: Runner, argv: list[str], cwd: str) -> Any:
    proc = run(argv, cwd)
    if proc.rc != 0:
        detail = proc.err.strip().splitlines()[-1] if proc.err.strip() else "no error output"
        raise ToolError(f"`{' '.join(argv)}` exited {proc.rc}: {detail}")
    try:
        return json.loads(proc.out)
    except ValueError as exc:
        raise ToolError(f"`{' '.join(argv)}` printed no JSON: {exc}") from exc


def expect(doc: Any, key: str, kind: type, what: str) -> Any:
    value = doc.get(key) if isinstance(doc, dict) else None
    if not isinstance(value, kind):
        raise ToolError(f"{what}: `{key}` is missing or not a {kind.__name__}")
    return value


# ---- globs and the path classes ----------------------------------------------------------------


@functools.cache
def glob_regex(pattern: str) -> re.Pattern[str]:
    """Gitignore-like glob over a repository-relative path: `*` and `?` stay inside one directory,
    `**/` matches zero or more directories, a trailing `/**` or any other `**` crosses directories."""
    pattern = pattern.removeprefix("/")
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out), re.DOTALL)  # a file name may contain a line break


def matches_any(patterns: Iterable[str], path: str) -> bool:
    return any(glob_regex(p).fullmatch(path) for p in patterns)


def under(path: str, directory: str) -> bool:
    return directory == "." or path == directory or path.startswith(directory + "/")


def relative_to(path: str, directory: str) -> str:
    return path if directory == "." else os.path.relpath(path, directory).replace(os.sep, "/")


@dataclass(frozen=True)
class Classified:
    shared: list[str]  # paths that matched a shared glob
    forced: bool  # the shared match selects everything in this mode
    rest: list[str]  # paths that are mapped to packages; `ignore` applies to the ones no package owns


def classify(paths: Iterable[str], *, shared: Iterable[str], shared_forces: bool) -> Classified:
    """Shared inputs come first, so an `ignore` glob never hides one (a shared `**/*.md` input still counts)."""
    shared = tuple(shared)
    shared_hits, rest = [], []
    for path in paths:
        if matches_any(shared, path):
            shared_hits.append(path)
            if not shared_forces:
                rest.append(path)
        else:
            rest.append(path)
    return Classified(shared_hits, shared_forces and bool(shared_hits), rest)


# The files a language's own graph accounts for. Any other file a package owns selects the language in full. Go is
# not listed: gta reports the packages that embed a file or read it as testdata.
SOURCE_SUFFIXES = {
    "rust": (".rs",),
    "python": (".py", ".pyi"),
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
}
SOURCE_NAMES = {
    "rust": ("Cargo.toml",),
    "python": ("pyproject.toml",),
    "typescript": ("package.json",),
}


def is_source(language: str, path: str) -> bool:
    if language not in SOURCE_SUFFIXES:
        return True
    name = posixpath.basename(path)
    return name.endswith(SOURCE_SUFFIXES[language]) or name in SOURCE_NAMES[language]


def unowned(rest: Iterable[str], claimed: set[str], ignore: Iterable[str]) -> tuple[list[str], list[str]]:
    """The paths no package claimed, split into (ignored, unmapped): an `ignore` glob drops a path only when no
    package owns it, so a README a crate compiles or a fixture a package reads still selects that package."""
    ignore = tuple(ignore)
    ignored, unmapped = [], []
    for path in rest:
        if path in claimed:
            continue
        (ignored if matches_any(ignore, path) else unmapped).append(path)
    return ignored, unmapped


def owner(path: str, dirs: dict[str, str]) -> str | None:
    """The package whose directory is the longest prefix of path."""
    best, best_len = None, -1
    for name, directory in dirs.items():
        if under(path, directory) and len(directory.rstrip(".")) > best_len:
            best, best_len = name, len(directory.rstrip("."))
    return best


def map_files(files: Iterable[str], dirs: dict[str, str]) -> tuple[dict[str, list[str]], list[str]]:
    """Files per package, and the files no package owns."""
    mapped: dict[str, list[str]] = {}
    unowned = []
    for path in files:
        name = owner(path, dirs)
        if name is None:
            unowned.append(path)
        else:
            mapped.setdefault(name, []).append(path)
    return mapped, unowned


def reverse_closure(seeds: Iterable[str], dependents: dict[str, set[str]]) -> list[str]:
    """The seeds and every package that depends on one of them, transitively."""
    seen, todo = set(), list(seeds)
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(dependents.get(name, ()))
    return sorted(seen)


# ---- inputs ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    id: str
    language: str
    dir: str
    owns: tuple[str, ...]
    root_tests: tuple[str, ...]  # python: the tests that belong to the workspace root, not to a member
    collect: bool  # python: run pytest --collect-only on the selection
    collect_args: str  # python: pytest arguments the collect run needs, such as -m 'not slow'
    manager: str  # typescript: auto, pnpm or turbo


ENTRY_KEYS = {"id", "language", "dir", "owns", "root-tests", "collect", "collect-args", "manager"}


def string_list(spec: dict[str, Any], key: str, entry_id: str) -> list[str] | None:
    value = spec.get(key)
    if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
        raise CiwfError(f"languages entry {entry_id}: {key} must be a JSON array of strings")
    return value


def parse_languages(raw: str) -> list[Entry]:
    try:
        items = json.loads(raw or "[]")
    except ValueError as exc:
        raise CiwfError(f"languages must be a JSON array: {exc}") from exc
    if not isinstance(items, list) or not items:
        raise CiwfError("languages must be a non-empty JSON array of language names or objects")
    entries, seen = [], set()
    for item in items:
        spec = {"language": item} if isinstance(item, str) else item
        if not isinstance(spec, dict) or not isinstance(spec.get("language"), str):
            raise CiwfError(f"languages entry {item!r} needs a language: one of {', '.join(LANGUAGES)}")
        unknown = sorted(set(spec) - ENTRY_KEYS)
        if unknown:
            raise CiwfError(f"languages entry {spec['language']}: unknown key {', '.join(unknown)}")
        language = spec["language"]
        if language not in LANGUAGES:
            raise CiwfError(f"languages entry '{language}' is not one of {', '.join(LANGUAGES)}")
        entry_id = str(spec.get("id") or language)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", entry_id) or entry_id in seen:
            raise CiwfError(f"languages entry id '{entry_id}' must be unique and use letters, digits, - or _")
        seen.add(entry_id)
        directory = gha.normalize_root(str(spec.get("dir") or "."))
        owns = string_list(spec, "owns", entry_id)
        if owns is None:
            owns = [gha.from_root(g, directory) for g in DEFAULT_OWNS.get(language, ())]
        else:
            owns = [gha.from_root(g, directory) for g in owns]
        root_tests = string_list(spec, "root-tests", entry_id)
        if root_tests is None:
            root_tests = ["tests"]
        collect = spec.get("collect", False)
        if not isinstance(collect, bool):
            raise CiwfError(f"languages entry {entry_id}: collect must be true or false")
        manager = str(spec.get("manager") or "auto")
        if manager not in ("auto", "pnpm", "turbo"):
            raise CiwfError(f"languages entry {entry_id}: manager must be auto, pnpm or turbo")
        entries.append(
            Entry(
                entry_id,
                language,
                directory,
                tuple(owns),
                tuple(gha.from_root(p, directory) for p in root_tests),
                collect,
                str(spec.get("collect-args") or ""),
                manager,
            )
        )
    return entries


def resolve_mode(event: str, requested: str) -> str:
    if requested in MODES:
        return requested
    if requested not in ("", "auto"):
        raise CiwfError(f"mode must be auto, pr, merge_group or full, not '{requested}'")
    # pull_request_target stays in full mode: its default checkout is the base branch, so a diff to HEAD is empty.
    # The merge queue runs the full suite (docs/affected.md#modes); mode: merge_group keeps the dependents walk.
    return {"pull_request": "pr"}.get(event, "full")


def choose_base(event: str, *, input_base: str, pr_base: str, merge_group_base: str) -> str:
    """The base commit of the comparison, chosen by the event and not by the requested mode, so a pull request
    forced to merge_group still compares with its own base. Never HEAD^1: the checkout need not be the merge
    commit. A stale base only widens the selection."""
    if not is_unset(input_base):
        return input_base
    candidate = {"pull_request": pr_base, "pull_request_target": pr_base, "merge_group": merge_group_base}.get(event, "")
    return "" if is_unset(candidate) else candidate


def lines(raw: str) -> list[str]:
    return [line.strip() for line in raw.splitlines() if line.strip()]


# ---- selection results -------------------------------------------------------------------------


@dataclass
class Result:
    all: bool = False
    reason: str = ""
    changed: list[str] = field(default_factory=list)  # the modified packages
    packages: list[str] = field(default_factory=list)  # the selected packages
    args: str = ""  # runner arguments for test.yml's `args`
    owned: set[str] = field(default_factory=set)  # changed paths this language maps to a package
    error: bool = False
    tests_expected: bool | None = None

    @property
    def empty(self) -> bool:
        return not self.all and not self.packages and not self.args

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "all": self.all,
            "empty": self.empty,
            "changed": self.changed,
            "packages": self.packages,
            "args": self.args,
            "reason": self.reason,
        }
        if self.tests_expected is not None:
            out["tests-expected"] = self.tests_expected
        return out


def forced(reason: str, *, error: bool = False, owned: Iterable[str] = ()) -> Result:
    return Result(all=True, reason=reason, owned=set(owned), error=error)


def finish(mode: str, changed: list[str], dependents: Callable[[list[str]], list[str]]) -> tuple[list[str], str]:
    """The selected packages and the reason: modified on a pull request, plus dependents in the queue."""
    if not changed:
        return [], "no package changed"
    if mode == "pr":
        return sorted(changed), "modified"
    return dependents(sorted(changed)), "affected"


class BaseTree:
    """The merge base of the comparison (the commit the three-dot diff starts from), checked out on first use. `deleted` lists the paths the change removes. The base layout
    tells which package owned a deleted path, once the head layout no longer has that package."""

    def __init__(self, deleted: Iterable[str] = (), base: str = "", repo_root: str = "."):
        self.deleted = frozenset(deleted)
        self.base = base
        self.repo_root = repo_root
        self._parent: str | None = None

    def root(self) -> str:
        if self._parent is None:
            parent = tempfile.mkdtemp(prefix="ciwf-affected-base-")
            tree = os.path.join(parent, "tree")
            done = subprocess.run(
                ["git", "worktree", "add", "--detach", tree, self.base],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                shutil.rmtree(parent, ignore_errors=True)
                raise ToolError(f"cannot check out the base commit {self.base}: {done.stderr.strip()[-200:]}")
            self._parent = parent
        return os.path.join(self._parent, "tree")

    def close(self) -> None:
        if self._parent is None:
            return
        subprocess.run(
            ["git", "worktree", "remove", "--force", os.path.join(self._parent, "tree")],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
        )
        shutil.rmtree(self._parent, ignore_errors=True)
        self._parent = None


def removal(
    files: list[str],
    owned: set[str],
    head_dirs: dict[str, str],
    base: BaseTree,
    layout: Callable[[str], dict[str, str]],
) -> Result | None:
    """`all` when the change deletes paths of a package that the comparison base has and the head does not. The
    head layout cannot own those paths: they would be unmapped, or belong to an enclosing package."""
    deleted = [p for p in files if p in base.deleted]
    if not deleted:
        return None
    at_head = set(head_dirs.values())
    gone = {n: d for n, d in layout(base.root()).items() if d not in at_head and any(under(p, d) for p in deleted)}
    if not gone:
        return None
    claimed = {p for p in deleted if any(under(p, d) for d in gone.values())}
    return forced(f"package removed: {', '.join(sorted(gone))}", owned=owned | claimed)


def owned_outside(entry: Entry, unowned: list[str], noun: str, owned: set[str]) -> Result | None:
    """The `owns` paths that lie outside every package: nothing narrows them, so the language selects everything.
    It still claims the paths a package owns, or another language would call them unmapped."""
    outside = {p for p in unowned if matches_any(entry.owns, p)}
    if not outside:
        return None
    return forced(f"a path owned by this entry lies outside every {noun}: {min(outside)}", owned=owned | outside)


# ---- Rust --------------------------------------------------------------------------------------


def repo_relative(path: str, repo_root: str) -> str:
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(repo_root)).replace(os.sep, "/")
    if rel == ".." or rel.startswith("../"):
        raise ToolError(f"package directory {path} lies outside the repository")
    return rel


def rust_workspace(meta: Any, repo_root: str) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Package directories and the dependents of each member, from `cargo metadata --no-deps`."""
    if expect(meta, "version", int, "cargo metadata") != 1:
        raise ToolError("cargo metadata: format version is not 1")
    dirs: dict[str, str] = {}
    declared: dict[str, list[Any]] = {}
    for package in expect(meta, "packages", list, "cargo metadata"):
        name = expect(package, "name", str, "cargo metadata package")
        manifest = expect(package, "manifest_path", str, f"cargo metadata package {name}")
        dirs[name] = repo_relative(os.path.dirname(manifest), repo_root)
        declared[name] = expect(package, "dependencies", list, f"cargo metadata package {name}")
    dependents: dict[str, set[str]] = {}
    for name, dependencies in declared.items():
        for dep in dependencies:
            dep_name = expect(dep, "name", str, f"cargo metadata dependency of {name}")
            # `--no-deps` reports the declaration, not the resolved package. A registry dependency that shares a
            # member's name can still resolve to that member through [patch] or [replace], so it counts as an edge.
            if dep_name in dirs:
                dependents.setdefault(dep_name, set()).add(name)
    return dirs, dependents


def rust_layout(entry: Entry, run: Runner, root: str) -> tuple[dict[str, str], dict[str, set[str]]]:
    return rust_workspace(tool_json(run, CARGO_METADATA, os.path.join(root, entry.dir)), root)


def select_rust(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str, base: BaseTree) -> Result:
    dirs, dependents = rust_layout(entry, run, repo_root)
    mapped, unowned = map_files(files, dirs)
    owned = {p for paths in mapped.values() for p in paths}
    early = removal(files, owned, dirs, base, lambda root: rust_layout(entry, run, root)[0])
    early = early or owned_outside(entry, unowned, "crate", owned)
    if early:
        return early
    result = Result(owned=owned, changed=sorted(mapped))
    result.packages, result.reason = finish(mode, result.changed, lambda names: reverse_closure(names, dependents))
    result.args = shlex.join(arg for name in result.packages for arg in ("-p", name))
    return result


# ---- Python ------------------------------------------------------------------------------------


def uv_members(doc: Any, repo_root: str, cwd: str) -> dict[str, str]:
    """Workspace members and their directories from `uv tree --format json` (a preview schema: checked)."""
    schema = expect(doc, "schema", dict, "uv tree")
    if schema.get("version") != "preview":
        raise ToolError(f"uv tree: schema version is {schema.get('version')!r}, expected 'preview'")
    if doc.get("inverted") is not True:
        raise ToolError("uv tree: output is not inverted")
    members = {}
    for member in expect(doc, "members", list, "uv tree"):
        name = expect(member, "name", str, "uv tree member")
        path = expect(member, "path", str, f"uv tree member {name}")
        members[name] = repo_relative(path if os.path.isabs(path) else os.path.join(cwd, path), repo_root)
    return members


def uv_layout(entry: Entry, run: Runner, root: str) -> dict[str, str]:
    cwd = os.path.join(root, entry.dir)
    return uv_members(tool_json(run, [*UV_TREE], cwd), root, cwd)


def uv_dependents(run: Runner, cwd: str, repo_root: str, known: dict[str, str], names: list[str]) -> list[str]:
    """The members in the closure of `names`. The answer gets the same checks as the workspace listing, and must
    name only members of that workspace."""
    argv = [*UV_TREE, *(arg for name in names for arg in ("--package", name))]
    got = uv_members(tool_json(run, argv, cwd), repo_root, cwd)
    if not set(names) <= set(got):
        raise ToolError(f"uv tree: the closure of {', '.join(names)} does not contain them")
    unknown = sorted(set(got) - set(known))
    if unknown:
        raise ToolError(f"uv tree: the closure of {', '.join(names)} names {', '.join(unknown)}, not a workspace member")
    return sorted(got)


def pytest_has_tests(run: Runner, entry: Entry, repo_root: str, paths: list[str]) -> bool:
    """True when pytest collects at least one test, False on its exit 5 (no tests). Any other exit is a tool error:
    the selection cannot say what runs."""
    cwd = os.path.join(repo_root, entry.dir)
    argv = ["uv", "run", "--frozen", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    proc = run([*argv, *shlex.split(entry.collect_args), *paths], cwd)
    if proc.rc == 0:
        return True
    if proc.rc == PYTEST_NO_TESTS:
        return False
    detail = proc.err.strip().splitlines()[-1] if proc.err.strip() else "no error output"
    raise ToolError(f"`pytest --collect-only` exited {proc.rc}: {detail}")


def select_python(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str, base: BaseTree) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    members = uv_layout(entry, run, repo_root)
    mapped, unowned = map_files(files, members)
    root_package = next((n for n, d in members.items() if d == entry.dir), None)
    root_owned = [p for p in unowned if matches_any(entry.owns, p)]
    owned = {p for paths in mapped.values() for p in paths} | set(root_owned)
    gone = removal(files, owned, members, base, lambda root: uv_layout(entry, run, root))
    if gone:
        return gone
    result = Result(owned=owned, changed=sorted(mapped))
    if root_package is not None and len(members) == 1:
        # One package is the whole repository: there is no import graph (grimp is not used), so nothing narrows.
        return forced("a single package has nothing to narrow", owned=result.owned)
    selected, result.reason = finish(mode, result.changed, lambda names: uv_dependents(run, cwd, repo_root, members, names))
    result.packages = selected
    # The root tests are a dependent of every member in the queue, whether or not the root is itself a member and
    # whatever edges it declares; on a pull request they run when the root is selected or a root-owned path changed.
    root_selected = root_package in selected or bool(root_owned) or (mode == "merge_group" and bool(selected))
    test_paths = [relative_to(members[n], entry.dir) for n in selected if n != root_package]
    if root_selected:
        root_tests = [t for t in entry.root_tests if os.path.isdir(os.path.join(repo_root, t))]
        if not root_tests:
            return forced("the workspace root is selected and has no test directory", owned=result.owned)
        test_paths += [relative_to(t, entry.dir) for t in root_tests]
        result.reason = "modified" if mode == "pr" else "affected"
    result.args = shlex.join(test_paths)
    if entry.collect and test_paths:
        result.tests_expected = pytest_has_tests(run, entry, repo_root, test_paths)
    return result


# ---- TypeScript --------------------------------------------------------------------------------


def detect_manager(entry: Entry, repo_root: str) -> str:
    if entry.manager != "auto":
        return entry.manager
    base = os.path.join(repo_root, entry.dir)
    if os.path.isfile(os.path.join(base, "pnpm-workspace.yaml")):
        return "pnpm"
    if os.path.isfile(os.path.join(base, "turbo.json")):
        return "turbo"
    raise ToolError(f"{entry.dir}: needs pnpm-workspace.yaml (pnpm) or turbo.json (bun, npm, yarn)")


def ts_packages(doc: Any, manager: str, repo_root: str, cwd: str) -> dict[str, str]:
    """name -> repository-relative directory, from `pnpm list -r --json` or `turbo ls --output json`.
    pnpm lists the workspace root as a project; it is not a package."""
    items = expect(expect(doc, "packages", dict, "turbo ls"), "items", list, "turbo ls") if manager == "turbo" else doc
    if not isinstance(items, list):
        raise ToolError("pnpm list: output is not a list")
    out = {}
    for item in items:
        name = expect(item, "name", str, "workspace package")
        path = expect(item, "path", str, f"workspace package {name}")
        directory = repo_relative(path if os.path.isabs(path) else os.path.join(cwd, path), repo_root)
        if directory != relative_to(cwd, repo_root):
            out[name] = directory
    return out


def ts_commands(manager: str, selectors: list[str]) -> list[str]:
    if manager == "pnpm":
        return ["pnpm", *(a for s in selectors for a in ("--filter", s)), "list", "-r", "--depth", "-1", "--json"]
    return ["turbo", "ls", *(a for s in selectors for a in ("--filter", s)), "--output", "json"]


def ts_layout(entry: Entry, run: Runner, root: str) -> dict[str, str]:
    cwd = os.path.join(root, entry.dir)
    manager = detect_manager(entry, root)
    return ts_packages(tool_json(run, ts_commands(manager, []), cwd), manager, root, cwd)


def select_typescript(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str, base: BaseTree) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    manager = detect_manager(entry, repo_root)
    packages = ts_layout(entry, run, repo_root)
    mapped, unowned = map_files(files, packages)
    owned = {p for paths in mapped.values() for p in paths}
    early = removal(files, owned, packages, base, lambda root: ts_layout(entry, run, root))
    early = early or owned_outside(entry, unowned, "package", owned)
    if early:
        return early
    result = Result(owned=owned, changed=sorted(mapped))

    def dependents(names: list[str]) -> list[str]:
        selectors = [f"...{{{relative_to(packages[n], entry.dir)}}}" for n in names]
        got = ts_packages(tool_json(run, ts_commands(manager, selectors), cwd), manager, repo_root, cwd)
        if not set(names) <= set(got):
            raise ToolError(f"{manager}: the dependents of {', '.join(names)} do not contain them")
        unknown = sorted(set(got) - set(packages))
        if unknown:
            raise ToolError(f"{manager}: the dependents of {', '.join(names)} name {', '.join(unknown)}, not a workspace package")
        return sorted(got)

    result.packages, result.reason = finish(mode, result.changed, dependents)
    result.args = shlex.join(relative_to(packages[n], entry.dir) + "/" for n in result.packages)
    return result


# ---- Go ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GoPackage:
    dir: str
    test_only: bool  # no non-test Go file: gta cannot see what such a package imports
    imports: tuple[str, ...]  # imports of its non-test files
    test_imports: tuple[str, ...]  # imports of its _test.go files, in-package and external
    embeds: tuple[str, ...]  # repository paths of the files its go:embed lines match, tests included


def go_packages(out: str, repo_root: str) -> dict[str, GoPackage]:
    """import path -> package, from `go list -e` with the format GO_LIST has: import path, directory, `code` or
    `tests`, the imports, the test imports, the external test imports, the embedded files (each followed by `|`),
    and `ok` or `error`; tab-separated. A package with an error, or a dependency with one, fails closed: the import
    graph and the embedded files are not known."""
    packages = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if (
            len(fields) != 8
            or not fields[0]
            or not fields[1]
            or fields[2] not in ("code", "tests")
            or fields[7] not in ("ok", "error")
        ):
            raise ToolError(f"go list: cannot read the line {line!r}")
        if fields[7] == "error":
            raise ToolError(f"go list: package {fields[0]} has an error, so its imports are not known")
        directory = repo_relative(fields[1], repo_root)
        embeds = tuple(posixpath.normpath(posixpath.join(directory, e)) for e in fields[6].split("|") if e)
        imports = tuple(fields[3].split())
        test_imports = tuple(fields[4].split() + fields[5].split())
        packages[fields[0]] = GoPackage(directory, fields[2] == "tests", imports, test_imports, embeds)
    return packages


def go_layout(entry: Entry, run: Runner, root: str) -> dict[str, GoPackage]:
    proc = run(GO_LIST, os.path.join(root, entry.dir))
    if proc.rc != 0:
        detail = proc.err.strip().splitlines()[-1] if proc.err.strip() else "no error output"
        raise ToolError(f"`go list ./...` exited {proc.rc}: {detail}")
    return go_packages(proc.out, root)


def go_embedders(packages: dict[str, GoPackage]) -> dict[str, list[str]]:
    """Embedded file -> the packages that embed it: a file under a directory that is no package belongs to them."""
    out: dict[str, list[str]] = {}
    for name, pkg in packages.items():
        for path in pkg.embeds:
            out.setdefault(path, []).append(name)
    return out


def go_owners(path: str, dirs: dict[str, str], embedders: dict[str, list[str]]) -> list[str]:
    """The packages a file belongs to: the package in its own directory (testdata directories belong to their
    package) and every package that embeds it."""
    parts = path.split("/")
    cut = parts.index("testdata") if "testdata" in parts else len(parts) - 1
    directory = "/".join(parts[:cut]) or "."
    return sorted({*(n for n, d in dirs.items() if d == directory), *embedders.get(path, ())})


def gta_result(doc: Any) -> tuple[list[str], list[str]]:
    """`changes` and `all_changes` of gta's JSON. Both must be present lists of strings, and the closure must
    hold every changed package: a partial answer would narrow the selection."""
    if not isinstance(doc, dict):
        raise ToolError("gta: output is not an object")
    lists = []
    for key in ("changes", "all_changes"):
        value = doc.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ToolError(f"gta: `{key}` is missing or not a list of strings")
        lists.append(sorted(value))
    changes, everything = lists
    if not set(changes) <= set(everything):
        raise ToolError("gta: `all_changes` does not contain every package in `changes`")
    return changes, everything


def gta_input(paths: list[str]) -> bytes:
    """gta reads absolute paths, one per line: a name with a line break cannot be passed losslessly."""
    if any("\n" in p or "\r" in p for p in paths):
        raise ToolError("gta reads one path per line and cannot take a changed path that contains a line break")
    return "".join(f"{p}\n" for p in paths).encode("utf-8")


def select_go(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str, base: BaseTree) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    layout_at = functools.cache(lambda root: go_layout(entry, run, root))
    packages = layout_at(repo_root)
    dirs = {name: pkg.dir for name, pkg in packages.items()}
    embedders = go_embedders(packages)
    owners = {p: go_owners(p, dirs, embedders) for p in files}
    deleted = [p for p in files if p in base.deleted]
    if deleted:
        # The head layout no longer lists a deleted asset: the comparison base says which package embedded it.
        was = go_embedders(layout_at(base.root()))
        for path in deleted:
            owners[path] = sorted({*owners[path], *(n for n in was.get(path, ()) if n in packages)})
    owned = [p for p in files if owners[p]]
    early = removal(files, set(owned), dirs, base, lambda root: {n: p.dir for n, p in layout_at(root).items()})
    early = early or owned_outside(entry, [p for p in files if p not in owned], "package", set(owned))
    if early:
        return early
    result = Result(owned=set(owned))
    if not owned:
        result.reason = "no package changed"
        return result
    real_root = os.path.realpath(repo_root)
    absolute = gta_input([os.path.join(real_root, p) for p in owned])
    with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as handle:
        handle.write(absolute)
    try:
        doc = tool_json(run, ["gta", "-changed-files", handle.name, "-json", "-buildable-only=false"], cwd)
    finally:
        os.unlink(handle.name)
    changes, everything = gta_result(doc)
    changes, everything = [c for c in changes if c in packages], [c for c in everything if c in packages]
    if not changes:
        return forced("gta found no package for the changed files", owned=owned)
    # gta reports a package only for a Go file, an embedded file or testdata: a package it leaves out (a `.s` file,
    # an asset deleted from a package that survives) would drop out of the selection.
    omitted = sorted({n for p in owned for n in owners[p]} - set(changes))
    if omitted:
        return forced(f"gta did not report {', '.join(omitted[:3])} for the changed files", owned=owned)
    result.changed = changes
    importers: dict[str, set[str]] = {}
    for name, pkg in packages.items():
        for imported in pkg.imports:
            importers.setdefault(imported, set()).add(name)

    def dependents(_: list[str]) -> list[str]:
        # gta leaves the importers out when only a test file of a package changed: the queue wants them.
        closure = {*everything, *reverse_closure(changes, importers)}
        # gta does not see a package with only _test.go files: it may import a changed package and run in the queue.
        test_only = sorted(n for n, p in packages.items() if p.test_only and n not in closure)
        return sorted({*closure, *go_test_importers(test_only, packages, sorted(closure))})

    result.packages, result.reason = finish(mode, changes, dependents)
    return result


def go_test_importers(test_only: list[str], packages: dict[str, GoPackage], closure: list[str]) -> list[str]:
    """The test-only packages that import a package of the closure."""
    return [n for n in test_only if set(packages[n].test_imports) & set(closure)]


HANDLERS: dict[str, Callable[[Entry, str, list[str], Runner, str, BaseTree], Result]] = {
    "rust": select_rust,
    "python": select_python,
    "typescript": select_typescript,
    "go": select_go,
}


# ---- the plan ----------------------------------------------------------------------------------


@dataclass
class Selection:
    mode: str
    all: bool
    reason: str
    languages: dict[str, Result]


def all_selection(entries: list[Entry], mode: str, reason: str, *, error: bool = False) -> Selection:
    return Selection(mode, True, reason, {e.id: forced(reason, error=error) for e in entries})


def plan(
    entries: list[Entry],
    mode: str,
    paths: list[str],
    *,
    ignore: Iterable[str],
    shared: Iterable[str],
    shared_on: Iterable[str],
    unmapped: str,
    run: Runner,
    repo_root: str,
    base_tree: BaseTree | None = None,
    unavailable: Iterable[str] = (),
) -> Selection:
    """`unavailable` names the languages whose tool could not be installed or verified: they select everything
    when a path changed under them, and their tool never runs."""
    if mode == "full":
        return all_selection(entries, mode, "full run: every package")
    cls = classify(paths, shared=shared, shared_forces=mode in tuple(shared_on))
    if cls.forced:
        return all_selection(entries, mode, f"shared input changed: {', '.join(cls.shared[:3])}")
    base_tree = base_tree or BaseTree()
    missing = set(unavailable)
    results: dict[str, Result] = {}
    for entry in entries:
        files = [p for p in cls.rest if under(p, entry.dir)]
        if not files:
            results[entry.id] = Result(reason="nothing changed under " + entry.dir)
        elif entry.language in missing:
            # A missing tool claims no path: it cannot say what it owns, so the unmapped rule still applies.
            results[entry.id] = forced(f"{entry.language}: its tool is not available", error=True)
        else:
            try:
                results[entry.id] = HANDLERS[entry.language](entry, mode, files, run, repo_root, base_tree)
            except ToolError as exc:
                # A failed language claims no path: it cannot say what it owns, so the unmapped rule still applies.
                results[entry.id] = forced(f"{entry.language}: {exc}", error=True)
        res = results[entry.id]
        asset = next((p for p in files if p in res.owned and not is_source(entry.language, p)), None)
        if asset is not None and not res.all:
            # A fixture, a README or a data file can be read by any package (include_str!("../../x"), a test that
            # opens a path): the graph does not name its readers, so the language runs in full.
            results[entry.id] = forced(f"non-source file changed: {asset}; its readers are unknown", owned=res.owned)
    failed = [key for key, res in results.items() if res.error]
    if failed:
        # A failed selector cannot say what its change feeds in the other languages (a generated client, a shared
        # fixture), so every language runs in full. The failed ones keep their error annotation.
        everything = all_selection(entries, mode, f"selector error in {', '.join(failed)}: every language runs")
        everything.languages |= {key: results[key] for key in failed}
        return everything
    claimed = set().union(*(r.owned for r in results.values())) if results else set()
    _, unmapped_paths = unowned(cls.rest, claimed, ignore)
    # auto selects everything for an unmapped path in every mode: nobody knows what it feeds, so the selection
    # fails safe. `ignore` (globs, or unmapped: ignore) is how a repository says a path feeds no test.
    if unmapped_paths and unmapped in ("auto", "all"):
        everything = all_selection(entries, mode, f"unmapped path: {', '.join(unmapped_paths[:3])}")
        everything.languages |= {key: res for key, res in results.items() if res.error}  # keep the error annotation
        return everything
    return Selection(mode, False, "", results)


@dataclass(frozen=True)
class Diff:
    paths: list[str]
    deleted: frozenset[str]
    merge_base: str  # the commit the paths are compared with: the layout that owned a deleted path is read there


def git_diff(base: str, head: str, cwd: str) -> Diff:
    """`git diff --no-renames --name-status -z base...head`: a rename counts as a delete and an add. The output is
    read as bytes, so a carriage return or an invalid encoding in a name changes nothing; a name that is not UTF-8
    cannot be matched, so it fails closed."""
    have = subprocess.run(["git", "cat-file", "-e", f"{base}^{{commit}}"], cwd=cwd, capture_output=True, check=False)
    if have.returncode != 0:
        raise ToolError(f"the base commit {base} is not in the checkout; check out with fetch-depth: 0")
    found = subprocess.run(["git", "merge-base", base, head], cwd=cwd, capture_output=True, text=True, check=False)
    if found.returncode != 0 or not found.stdout.strip():
        raise ToolError(f"{base} and {head} have no merge base; check out with fetch-depth: 0")
    merge_base = found.stdout.strip()
    done = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "--no-renames", "--name-status", "-z", f"{base}...{head}"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        raise ToolError(f"git diff {base}...{head} failed: {done.stderr.decode('utf-8', 'replace').strip()}")
    fields = done.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise ToolError("git diff printed a name-status list this code cannot read")
    paths, deleted = [], set()
    for status, raw in zip(fields[::2], fields[1::2], strict=True):
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError("a changed path is not valid UTF-8, so it cannot be matched to a package") from exc
        paths.append(path)
        if status == b"D":
            deleted.add(path)
    return Diff(paths, frozenset(deleted), merge_base)


def cell(text: str) -> str:
    """Text from tools and file names, safe in a Markdown table cell."""
    clean = html.escape(text, quote=True).replace("|", "&#124;").replace("`", "&#96;").replace("*", "&#42;")
    return clean.replace("\r", " ").replace("\n", " ")


def summary(sel: Selection, base: str, head: str, paths: list[str]) -> str:
    rows = ["| Entry | All | Empty | Selected | Reason |", "|---|---|---|---|---|"]
    for key, res in sel.languages.items():
        names = ", ".join(res.packages[:8]) + (" ..." if len(res.packages) > 8 else "")
        rows.append(f"| {cell(key)} | {str(res.all).lower()} | {str(res.empty).lower()} | {cell(names)} | {cell(res.reason)} |")
    # One JSON string per path: no line break or backtick fence can come from a file name.
    shown = "\n".join(json.dumps(p) for p in paths[:50]) + ("\n..." if len(paths) > 50 else "")
    return "\n".join(
        [
            f"### affected: mode {sel.mode}",
            "",
            f"Base `{base or 'none'}`, head `{head or 'none'}`, {len(paths)} changed paths. Everything selected: {str(sel.all).lower()}.",
            "",
            *rows,
            "",
            f"<details><summary>Changed paths</summary>\n\n```\n{shown}\n```\n\n</details>" if paths else "",
        ]
    )


def narrow_lanes(raw: str, languages: dict[str, Result]) -> str:
    """The plan's `lanes` with each lane that names an entry and has an empty selection switched off."""
    if not raw.strip():
        return ""
    try:
        lanes = json.loads(raw)
    except ValueError as exc:
        raise CiwfError(f"lanes must be the plan's JSON object: {exc}") from exc
    if not isinstance(lanes, dict) or not all(isinstance(v, bool) for v in lanes.values()):
        raise CiwfError("lanes must be a JSON object with one boolean per lane")
    narrowed = {name: value and not (name in languages and languages[name].empty) for name, value in lanes.items()}
    return json.dumps(narrowed, separators=(",", ":"))


def parse_unavailable(raw: str) -> list[str]:
    names = raw.split()
    unknown = sorted(set(names) - set(LANGUAGES))
    if unknown:
        raise CiwfError(f"tools-unavailable must name languages of {', '.join(LANGUAGES)}, not {', '.join(unknown)}")
    return names


def main() -> int:
    event = gha.env("CIWF_EVENT_NAME")
    mode = resolve_mode(event, gha.env("CIWF_MODE", "auto"))
    entries = parse_languages(gha.env("CIWF_LANGUAGES"))
    ignore = lines(os.environ.get("CIWF_IGNORE", "")) or list(DEFAULT_IGNORE)
    shared = lines(os.environ.get("CIWF_SHARED_INPUTS", "")) or list(DEFAULT_SHARED)
    try:
        shared_on = json.loads(gha.env("CIWF_SHARED_INPUTS_ON") or json.dumps(DEFAULT_SHARED_ON))
    except ValueError as exc:
        raise CiwfError(f"shared-inputs-on must be a JSON array of modes: {exc}") from exc
    if not isinstance(shared_on, list) or not set(shared_on) <= set(MODES):
        raise CiwfError(f"shared-inputs-on must be a JSON array of {', '.join(MODES)}")
    unmapped = gha.env("CIWF_UNMAPPED", "auto")
    if unmapped not in ("auto", "ignore", "all"):
        raise CiwfError(f"unmapped must be auto, ignore or all, not '{unmapped}'")
    unavailable = parse_unavailable(gha.env("CIWF_TOOLS_UNAVAILABLE"))
    lanes_in = gha.env("CIWF_LANES")
    repo_root = os.path.realpath(gha.env("CIWF_REPO_ROOT", os.getcwd()))

    base = head = ""
    paths: list[str] = []
    base_tree = BaseTree()
    try:
        if mode == "full":
            sel = all_selection(entries, mode, "full run: every package")
        else:
            base = choose_base(
                event,
                input_base=gha.env("CIWF_BASE_REF"),
                pr_base=gha.env("CIWF_PR_BASE"),
                merge_group_base=gha.env("CIWF_MERGE_GROUP_BASE"),
            )
            if not base:
                raise ToolError(f"no base commit for mode {mode} on event {event}; pass base-ref")
            head_done = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_root, capture_output=True, text=True, check=False
            )
            if head_done.returncode != 0:
                raise ToolError("the checkout has no HEAD commit")
            head = head_done.stdout.strip()
            diff = git_diff(base, head, repo_root)
            paths = diff.paths
            base_tree = BaseTree(diff.deleted, diff.merge_base, repo_root)
            sel = plan(
                entries,
                mode,
                paths,
                ignore=ignore,
                shared=shared,
                shared_on=shared_on,
                unmapped=unmapped,
                run=run_tool,
                repo_root=repo_root,
                base_tree=base_tree,
                unavailable=unavailable,
            )
    except ToolError as exc:
        sel = all_selection(entries, mode, str(exc), error=True)
    finally:
        base_tree.close()

    for key, res in sel.languages.items():
        if res.error:
            gha.annotate("error", f"affected {key}: {res.reason}; selecting everything")
    outputs = {
        "all": str(sel.all or any(r.all for r in sel.languages.values())).lower(),
        "mode": mode,
        "base": base,
        "head": head,
        "changed-count": str(len(paths)),
        "selection": json.dumps({k: r.as_json() for k, r in sel.languages.items()}, separators=(",", ":")),
        "lanes": narrow_lanes(lanes_in, sel.languages),
    }
    for language in LANGUAGES:
        res = sel.languages.get(language)
        outputs[language] = json.dumps(res.as_json(), separators=(",", ":")) if res else ""
    gha.write_outputs(outputs)
    # Runner stdout is parsed for workflow commands, and file names and tool text are not ours: they go to the
    # step summary only, and the log gets fixed text.
    gha.write_summary(summary(sel, base, head, paths))
    print(f"affected: mode {mode}, {len(paths)} changed paths, everything selected: {outputs['all']}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
