"""actions/affected: the packages a change touches, and the packages that depend on them (docs/affected.md).

`python -m ciwf.affected` reads the event and the inputs from CIWF_* variables. It computes one three-dot
diff, maps each changed path to a package of every configured language, and writes one JSON object per
language entry: `all`, `empty`, `changed`, `packages`, `args`, `reason`.

The decisions are made here, not by the tools:

- a path is ignored, then checked against the shared inputs, then mapped to a package, then reported as
  unmapped. The mapping is the same for every language, so a deleted or renamed path behaves alike;
- the tools supply the package list and the dependents: `cargo metadata --no-deps` (Rust), `uv tree --invert`
  (Python), `pnpm --filter ...{dir}` or `turbo ls --filter` (TypeScript) and gta (Go);
- `pr` selects the modified packages; `merge_group` selects them plus every transitive dependent; `full` selects all;
- a tool error, a missing base commit or an output the code does not understand makes that language `all`,
  with the reason, and prints an error annotation. The selection never narrows after an error.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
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

# Evaluated first: a match drops the path.
DEFAULT_IGNORE = ("docs/**", "**/*.md", ".github/ISSUE_TEMPLATE/**", "LICENSE*")
# A match selects everything when the mode is in shared-inputs-on. Globs are anchored at the repository root.
DEFAULT_SHARED = (
    "Cargo.lock",
    "Cargo.toml",
    "rust-toolchain.toml",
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
    ".github/**",
    "Taskfile.yml",
    "Taskfile.yaml",
    "taskfiles/**",
)
DEFAULT_SHARED_ON = ("merge_group",)
DEFAULT_OWNS = {"python": ("tests/**", "tools/**")}
UV_TREE = [
    *("uv", "tree", "--frozen", "--universal", "--all-groups", "--invert"),
    *("--preview-features", "json-output", "--format", "json"),
]
PYTEST_NO_TESTS = 5


class ToolError(Exception):
    """A tool failed or printed something this code does not understand. The language falls back to `all`."""


@dataclass(frozen=True)
class Proc:
    rc: int
    out: str
    err: str


Runner = Callable[[list[str], str], Proc]


def run_tool(argv: list[str], cwd: str) -> Proc:
    try:
        done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return Proc(127, "", f"{argv[0]}: command not found")
    return Proc(done.returncode, done.stdout, done.stderr)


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
    return re.compile("".join(out))


def matches_any(patterns: Iterable[str], path: str) -> bool:
    return any(glob_regex(p).fullmatch(path) for p in patterns)


def under(path: str, directory: str) -> bool:
    return directory == "." or path == directory or path.startswith(directory + "/")


def relative_to(path: str, directory: str) -> str:
    return path if directory == "." else os.path.relpath(path, directory).replace(os.sep, "/")


@dataclass(frozen=True)
class Classified:
    ignored: list[str]
    shared: list[str]  # paths that matched a shared glob
    forced: bool  # the shared match selects everything in this mode
    rest: list[str]  # paths that are mapped to packages


def classify(paths: Iterable[str], *, ignore: Iterable[str], shared: Iterable[str], shared_forces: bool) -> Classified:
    ignore, shared = tuple(ignore), tuple(shared)
    ignored, shared_hits, rest = [], [], []
    for path in paths:
        if matches_any(ignore, path):
            ignored.append(path)
        elif matches_any(shared, path):
            shared_hits.append(path)
            if not shared_forces:
                rest.append(path)
        else:
            rest.append(path)
    return Classified(ignored, shared_hits, shared_forces and bool(shared_hits), rest)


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
        owns = spec.get("owns")
        if owns is None:
            owns = [gha.from_root(g, directory) for g in DEFAULT_OWNS.get(language, ())]
        root_tests = spec.get("root-tests")
        if root_tests is None:
            root_tests = ["tests"]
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
                bool(spec.get("collect", False)),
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
    return {"pull_request": "pr", "pull_request_target": "pr", "merge_group": "merge_group"}.get(event, "full")


def choose_base(mode: str, *, input_base: str, pr_base: str, merge_group_base: str) -> str:
    """The base commit of the comparison. The pull request's own base, never HEAD^1: the checkout need not be
    the merge commit. A stale base only widens the selection."""
    if not is_unset(input_base):
        return input_base
    candidate = {"pr": pr_base, "merge_group": merge_group_base}.get(mode, "")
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
            # A path dependency has no source; a registry crate that shares a member's name has one.
            if dep.get("source") is None and dep_name in dirs:
                dependents.setdefault(dep_name, set()).add(name)
    return dirs, dependents


def select_rust(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    meta = tool_json(run, ["cargo", "metadata", "--no-deps", "--format-version", "1"], cwd)
    dirs, dependents = rust_workspace(meta, repo_root)
    mapped, unowned = map_files(files, dirs)
    owned = {p for paths in mapped.values() for p in paths}
    result = Result(owned=owned, changed=sorted(mapped))
    if any(matches_any(entry.owns, p) for p in unowned):
        result.owned |= {p for p in unowned if matches_any(entry.owns, p)}
        return forced("a path owned by this entry lies outside every crate", owned=result.owned)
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


def uv_dependents(run: Runner, cwd: str, names: list[str]) -> list[str]:
    argv = [*UV_TREE, *(arg for name in names for arg in ("--package", name))]
    doc = tool_json(run, argv, cwd)
    got = {m.get("name") for m in expect(doc, "members", list, "uv tree") if isinstance(m, dict)}
    if not set(names) <= got:
        raise ToolError(f"uv tree: the closure of {', '.join(names)} does not contain them")
    return sorted(n for n in got if isinstance(n, str))


def pytest_has_tests(run: Runner, entry: Entry, repo_root: str, paths: list[str]) -> bool | None:
    """True when pytest collects at least one test, False on its exit 5 (no tests), None when it could not run."""
    cwd = os.path.join(repo_root, entry.dir)
    argv = ["uv", "run", "--frozen", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    proc = run([*argv, *shlex.split(entry.collect_args), *paths], cwd)
    if proc.rc == 0:
        return True
    if proc.rc == PYTEST_NO_TESTS:
        return False
    return None


def select_python(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    members = uv_members(tool_json(run, [*UV_TREE], cwd), repo_root, cwd)
    mapped, unowned = map_files(files, members)
    root_package = next((n for n, d in members.items() if d == entry.dir), None)
    root_owned = [p for p in unowned if matches_any(entry.owns, p)]
    result = Result(owned={p for paths in mapped.values() for p in paths} | set(root_owned), changed=sorted(mapped))
    if root_package is not None and len(members) == 1:
        # One package is the whole repository: there is no import graph (grimp is not used), so nothing narrows.
        return forced("a single package has nothing to narrow", owned=result.owned)
    selected, result.reason = finish(mode, result.changed, lambda names: uv_dependents(run, cwd, names))
    result.packages = selected
    # The root tests are a dependent of every member in the queue; on a pull request they run when a root-owned path changed.
    root_selected = (
        root_package in selected or bool(root_owned) or (mode == "merge_group" and bool(selected) and root_package is None)
    )
    test_paths = [relative_to(members[n], entry.dir) for n in selected if n != root_package]
    if root_selected:
        root_tests = [t for t in entry.root_tests if os.path.isdir(os.path.join(repo_root, t))]
        if not root_tests:
            return forced("the workspace root is selected and has no test directory", owned=result.owned)
        test_paths += [relative_to(t, entry.dir) for t in root_tests]
        result.reason = "modified" if mode == "pr" else "affected"
    result.args = shlex.join(test_paths)
    if entry.collect and test_paths:
        result.tests_expected = pytest_has_tests(run, entry, repo_root, test_paths) is not False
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


def select_typescript(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    manager = detect_manager(entry, repo_root)
    packages = ts_packages(tool_json(run, ts_commands(manager, []), cwd), manager, repo_root, cwd)
    mapped, _ = map_files(files, packages)
    result = Result(owned={p for paths in mapped.values() for p in paths}, changed=sorted(mapped))

    def dependents(names: list[str]) -> list[str]:
        selectors = [f"...{{{relative_to(packages[n], entry.dir)}}}" for n in names]
        got = ts_packages(tool_json(run, ts_commands(manager, selectors), cwd), manager, repo_root, cwd)
        if not set(names) <= set(got):
            raise ToolError(f"{manager}: the dependents of {', '.join(names)} do not contain them")
        return sorted(got)

    result.packages, result.reason = finish(mode, result.changed, dependents)
    result.args = shlex.join(relative_to(packages[n], entry.dir) + "/" for n in result.packages)
    return result


# ---- Go ----------------------------------------------------------------------------------------


def go_packages(out: str, repo_root: str) -> dict[str, str]:
    """import path -> repository-relative directory, from `go list -e -f '{{.ImportPath}}\\t{{.Dir}}' ./...`."""
    packages = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        import_path, sep, directory = line.partition("\t")
        if not sep or not directory:
            raise ToolError(f"go list: cannot read the line {line!r}")
        packages[import_path] = repo_relative(directory, repo_root)
    return packages


def go_owner(path: str, dirs: dict[str, str]) -> str | None:
    """A file belongs to the package in its own directory; testdata directories belong to their package."""
    parts = path.split("/")
    cut = parts.index("testdata") if "testdata" in parts else len(parts) - 1
    directory = "/".join(parts[:cut]) or "."
    for name, d in dirs.items():
        if d == directory:
            return name
    return None


def gta_result(doc: Any) -> tuple[list[str], list[str]]:
    changes = doc.get("changes", []) if isinstance(doc, dict) else None
    everything = doc.get("all_changes", []) if isinstance(doc, dict) else None
    if not isinstance(changes, list) or not isinstance(everything, list):
        raise ToolError("gta: `changes` and `all_changes` must be lists")
    return sorted(str(c) for c in changes), sorted(str(c) for c in everything)


def select_go(entry: Entry, mode: str, files: list[str], run: Runner, repo_root: str) -> Result:
    cwd = os.path.join(repo_root, entry.dir)
    proc = run(["go", "list", "-e", "-f", "{{.ImportPath}}\t{{.Dir}}", "./..."], cwd)
    if proc.rc != 0:
        raise ToolError(f"`go list ./...` exited {proc.rc}: {proc.err.strip().splitlines()[-1:] or ['no output']}")
    packages = go_packages(proc.out, repo_root)
    owned = [p for p in files if go_owner(p, packages)]
    result = Result(owned=set(owned))
    if not owned:
        result.reason = "no package changed"
        return result
    # gta reads absolute paths, one per line.
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
        handle.write("".join(f"{os.path.join(os.path.realpath(repo_root), p)}\n" for p in owned))
    try:
        doc = tool_json(run, ["gta", "-changed-files", handle.name, "-json", "-buildable-only=false"], cwd)
    finally:
        os.unlink(handle.name)
    changes, everything = gta_result(doc)
    known = set(packages)
    changes, everything = [c for c in changes if c in known], [c for c in everything if c in known]
    if not changes:
        return forced("gta found no package for the changed files", owned=owned)
    result.changed = changes
    result.packages, result.reason = finish(mode, changes, lambda _: everything)
    return result


HANDLERS: dict[str, Callable[[Entry, str, list[str], Runner, str], Result]] = {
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
) -> Selection:
    if mode == "full":
        return all_selection(entries, mode, "full run: every package")
    cls = classify(paths, ignore=ignore, shared=shared, shared_forces=mode in tuple(shared_on))
    if cls.forced:
        return all_selection(entries, mode, f"shared input changed: {', '.join(cls.shared[:3])}")
    results: dict[str, Result] = {}
    for entry in entries:
        files = [p for p in cls.rest if under(p, entry.dir)]
        if not files:
            results[entry.id] = Result(reason="nothing changed under " + entry.dir)
            continue
        try:
            results[entry.id] = HANDLERS[entry.language](entry, mode, files, run, repo_root)
        except ToolError as exc:
            results[entry.id] = forced(f"{entry.language}: {exc}", error=True, owned=files)
    claimed = set().union(*(r.owned for r in results.values())) if results else set()
    unmapped_paths = [p for p in cls.rest if p not in claimed]
    if unmapped_paths and (unmapped == "all" or (unmapped == "auto" and mode == "merge_group")):
        return all_selection(entries, mode, f"unmapped path: {', '.join(unmapped_paths[:3])}")
    return Selection(mode, False, "", results)


def git_paths(base: str, head: str, cwd: str) -> list[str]:
    """Paths of `git diff --no-renames --name-only -z base...head`: a rename counts as a delete and an add."""
    have = subprocess.run(["git", "cat-file", "-e", f"{base}^{{commit}}"], cwd=cwd, capture_output=True, check=False)
    if have.returncode != 0:
        raise ToolError(f"the base commit {base} is not in the checkout; check out with fetch-depth: 0")
    done = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "--no-renames", "--name-only", "-z", f"{base}...{head}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise ToolError(f"git diff {base}...{head} failed: {done.stderr.strip()}")
    return [p for p in done.stdout.split("\0") if p]


def summary(sel: Selection, base: str, head: str, paths: list[str]) -> str:
    rows = ["| Entry | All | Empty | Selected | Reason |", "|---|---|---|---|---|"]
    for key, res in sel.languages.items():
        names = ", ".join(res.packages[:8]) + (" ..." if len(res.packages) > 8 else "")
        rows.append(f"| {key} | {str(res.all).lower()} | {str(res.empty).lower()} | {names} | {res.reason} |")
    shown = "\n".join(f"- `{p}`" for p in paths[:50]) + ("\n- ..." if len(paths) > 50 else "")
    return "\n".join(
        [
            f"### affected: mode {sel.mode}",
            "",
            f"Base `{base or 'none'}`, head `{head or 'none'}`, {len(paths)} changed paths. Everything selected: {str(sel.all).lower()}.",
            "",
            *rows,
            "",
            f"<details><summary>Changed paths</summary>\n\n{shown}\n\n</details>" if paths else "",
        ]
    )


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
    repo_root = os.path.realpath(gha.env("CIWF_REPO_ROOT", os.getcwd()))

    base = head = ""
    paths: list[str] = []
    try:
        if mode == "full":
            sel = all_selection(entries, mode, "full run: every package")
        else:
            base = choose_base(
                mode,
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
            paths = git_paths(base, head, repo_root)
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
            )
    except ToolError as exc:
        sel = all_selection(entries, mode, str(exc), error=True)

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
    }
    for language in LANGUAGES:
        res = sel.languages.get(language)
        outputs[language] = json.dumps(res.as_json(), separators=(",", ":")) if res else ""
    gha.write_outputs(outputs)
    gha.write_summary(summary(sel, base, head, paths))
    print(summary(sel, base, head, paths))
    return 0


if __name__ == "__main__":
    gha.run_main(main)
