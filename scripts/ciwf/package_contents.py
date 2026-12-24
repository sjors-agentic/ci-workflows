"""What each publishable package would ship, checked against one deny list of agent and tooling paths
(docs/package-contents.md). It lists and never publishes: `cargo package --list`, `npm pack --dry-run
--ignore-scripts`, and `uv build` into a temporary directory that it deletes.

    python -m ciwf.package_contents check   # static-checks.yml: the packages in CIWF_PATHS (default: the root)
    python -m ciwf.package_contents crates  # actions/publish-crates: the crates of CIWF_PLAN
    python -m ciwf.package_contents npm     # actions/publish-npm: CIWF_PACKAGES, directories or .tgz files
    python -m ciwf.package_contents dists   # actions/publish-pypi: the wheels and sdists in CIWF_DIST_DIR
    ciwf-package-contents [--mode M] [--allow GLOBS] [--paths DIRS]   # taskfiles/package.yml

CIWF_MODE is off (the default), report (a warning per denied path) or block (an error per denied path, and
exit 1). CIWF_ALLOW holds newline-separated globs; a path a glob matches is never reported. CIWF_PATHS holds
the package directories to check, each with its workspaces. A lister that fails, for any reason, is an error in
block mode and a warning in report mode, so report mode never fails the step.

In block mode `npm` packs each package directory with its lifecycle scripts into RUNNER_TEMP, checks that
tarball, and writes the `packed` output (packages entry -> tarball) that publish-npm then publishes.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ciwf import gha, languages
from ciwf.gha import CiwfError

MODES = ("off", "report", "block")


@dataclass(frozen=True)
class Rule:
    """One deny entry, as docs/package-contents.md lists it. `name/` is a directory and `name` a file or a
    directory, both at any depth, unless `anchored` holds them to the package root. `**/name/**` is a
    directory at any depth."""

    pattern: str
    group: str  # agent, tooling or rust; rust rules apply to crates only
    anchored: bool = False

    def matches(self, path: str) -> bool:
        parts = path.split("/")
        name = self.pattern.removeprefix("**/").removesuffix("/**").removesuffix("/")
        candidates = parts[:-1] if self.pattern.endswith("/") or self.pattern.endswith("/**") else parts
        if self.anchored:
            candidates = candidates[:1]
        return any(fnmatch.fnmatchcase(part, name) for part in candidates)


def _rules(group: str, patterns: str, anchored: bool = False) -> tuple[Rule, ...]:
    return tuple(Rule(p, group, anchored) for p in patterns.split())


# The one deny list: the Cargo, npm and Python listers all read it.
DENY: tuple[Rule, ...] = (
    *_rules(
        "agent",
        ".pi/ .omp/ .claude/ .agents/ .codex/ .cursor/ .kiro/ .beads/ .specify/ specs/ "
        "AGENTS.md CLAUDE.md GEMINI.md .vscode/ .idea/",
    ),
    *_rules(
        "tooling",
        ".github/ .gitlab-ci.yml .ciwf/ Taskfile.yml Taskfile.yaml .taskrc* .pre-commit-config.yaml prek.toml "
        "mise.toml mise.lock .mise* release-please-config.json .release-please-manifest.json renovate.json* "
        ".renovaterc* clippy.toml deny.toml _typos.toml .typos.toml moon.yml .moon/ .cargo/ .config/ "
        ".gitattributes .gitignore .editorconfig",
    ),
    *_rules("rust", "tests/ benches/ examples/ fuzz/", anchored=True),
    Rule("**/__fuzz__/**", "rust"),
)

# The one built-in exception to DENY: the .gitignore at the root of a Python sdist. hatchling always writes the
# repository's .gitignore there, even with only-include or exclude naming it, and a build from the sdist reads it
# to select the same files (docs/package-contents.md). Any other .gitignore, in an sdist, wheel, crate or npm
# tarball, stays denied.
SDIST_ROOT_EXCEPTION = ".gitignore"

GROUPS = {"agent": "agent and editor state", "tooling": "CI and tooling config", "rust": "not for a crate"}
FIX = {
    "cargo": "List what the crate ships in Cargo.toml `include`",
    "npm": "List what the package ships in package.json `files`",
    "python": "List what the sdist and the wheel ship, for hatch with `only-include` and `packages` under [tool.hatch.build.targets]",
}


@dataclass
class Listing:
    """What one package would ship. `where` is its directory, repository-relative, or the archive that holds
    it; `in_tree` says its paths may be files under `where` (an annotation points at one that exists)."""

    name: str
    ecosystem: str  # cargo, npm or python
    where: str
    files: list[str] = field(default_factory=list)
    error: str | None = None  # set when listing failed, even by an exception without a message (`describe`)
    in_tree: bool = True
    sdist: bool = False  # a Python sdist, whose root .gitignore is SDIST_ROOT_EXCEPTION
    tarball: str = ""  # publish-npm block mode: the tarball npm pack wrote, which publish then ships


def describe(exc: BaseException) -> str:
    """An exception as listing-error text; `RuntimeError()` has no message, so its type stands in."""
    return str(exc) or type(exc).__name__


def denied_by(path: str, ecosystem: str, sdist: bool = False) -> Rule | None:
    if sdist and path == SDIST_ROOT_EXCEPTION:
        return None
    for rule in DENY:
        if rule.group == "rust" and ecosystem != "cargo":
            continue
        if rule.matches(path):
            return rule
    return None


def findings(item: Listing, allow: list[str]) -> list[tuple[str, Rule]]:
    """The denied paths of a listing, minus those an allow glob matches, package-relative or repository-relative."""
    out = []
    for path in item.files:
        rule = denied_by(path, item.ecosystem, item.sdist)
        if rule is None or languages.is_excluded(path, allow):
            continue
        if item.in_tree and languages.is_excluded(gha.from_root(path, item.where), allow):
            continue
        out.append((path, rule))
    return out


# --- running the tools -----------------------------------------------------------------------


def tool(cmd: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise CiwfError(f"{cmd[0]} is not on PATH; install it before the package-contents check") from None
    if proc.returncode != 0:
        tail = " ".join(proc.stderr.strip().splitlines()[-3:])
        raise CiwfError(f"`{' '.join(cmd)}` failed with exit {proc.returncode}: {tail}")
    return proc.stdout


def repo_root() -> Path:
    """The checkout's top directory: paths in annotations and allow globs are relative to it."""
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    return Path(proc.stdout.strip()).resolve() if proc.returncode == 0 else Path.cwd().resolve()


def relative(path: Path, root: Path) -> str:
    rel = path.resolve().relative_to(root).as_posix()
    return rel or "."


def place(folder: Path, root: Path) -> tuple[str, bool]:
    """(where, in_tree) of a package directory: repository-relative inside the checkout, else its absolute path
    (a package staged under RUNNER_TEMP), which gets no file annotation and no repository-relative allow glob."""
    try:
        return relative(folder, root), True
    except ValueError:
        return folder.resolve().as_posix(), False


def is_tarball(path: Path) -> bool:
    """registry.package_json's rule: a .tgz or .tar.gz file is an npm pack tarball."""
    return path.name.endswith((".tgz", ".tar.gz"))


def archive_files(path: Path) -> list[str]:
    """A wheel's paths as they are; an sdist's or npm tarball's without the top directory (name-version/, package/)."""
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as zf:
            return [n for n in zf.namelist() if not n.endswith("/")]
    with tarfile.open(path) as tar:
        # A symlink or hardlink ships under its own name; its target is not followed.
        shipped = (m for m in tar.getmembers() if m.isfile() or m.issym() or m.islnk())
        return [m.name.split("/", 1)[1] for m in shipped if "/" in m.name]


def expand_braces(pattern: str) -> list[str]:
    """`packages/{web,cli}` -> `packages/web`, `packages/cli`, as npm's workspace globs expand them; nested groups too."""
    depth, start = 0, -1
    for i, ch in enumerate(pattern):
        if ch == "{":
            depth, start = depth + 1, (i if depth == 0 else start)
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                body, parts, level, last = pattern[start + 1 : i], [], 0, 0
                for j, c in enumerate(body):
                    level += (c == "{") - (c == "}")
                    if c == "," and level == 0:
                        parts.append(body[last:j])
                        last = j + 1
                parts.append(body[last:])
                if len(parts) == 1:
                    parts = brace_range(body)
                if parts is None or len(parts) == 1:
                    return [pattern]
                return [x for part in parts for x in expand_braces(pattern[:start] + part + pattern[i + 1 :])]
    return [pattern]


def brace_range(body: str) -> list[str] | None:
    """A brace-expansion sequence, as minimatch reads it: `1..3`, `3..1`, `01..10` (zero-padded), `1..9..2` (a
    step) or `a..e`; None when `body` is not one."""
    m = re.fullmatch(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?", body)
    if m:
        lo, hi, step = int(m[1]), int(m[2]), abs(int(m[3] or 1)) or 1
        padded = any(re.match(r"-?0\d", s) for s in (m[1], m[2]))
        width = max(len(m[1]), len(m[2])) if padded else 0
        seq = range(lo, hi + 1, step) if lo <= hi else range(lo, hi - 1, -step)
        return [str(n).zfill(width) for n in seq]
    m = re.fullmatch(r"([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?", body)
    if m:
        lo, hi, step = ord(m[1]), ord(m[2]), abs(int(m[3] or 1)) or 1
        seq = range(lo, hi + 1, step) if lo <= hi else range(lo, hi - 1, -step)
        return [chr(n) for n in seq]
    return None


def _matches(base: Path, pattern: str, manifest: str) -> list[Path]:
    """The directories one (brace-expanded) glob names that hold `manifest`, outside node_modules."""
    found: list[Path] = []
    for glob in expand_braces(pattern):
        for d in sorted(base.glob(glob)):
            d = d.resolve()
            if (d / manifest).is_file() and "node_modules" not in d.parts and d not in found:
                found.append(d)
    return found


def _globbed(base: Path, patterns: list[str], manifest: str) -> list[Path]:
    patterns = [x for p in patterns for x in expand_braces(p)]
    excluded = {d.resolve() for p in patterns if p.startswith("!") for d in base.glob(p[1:])}
    dirs: list[Path] = []
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        for d in sorted(base.glob(pattern)):
            d = d.resolve()
            if (d / manifest).is_file() and d not in excluded and "node_modules" not in d.parts and d not in dirs:
                dirs.append(d)
    return dirs


# --- Cargo -----------------------------------------------------------------------------------


def cargo_members(base: Path) -> dict[str, tuple[Path, bool]]:
    """Workspace packages whose manifest is at or below `base`: name -> (directory, publish enabled)."""
    meta = json.loads(tool(["cargo", "metadata", "--no-deps", "--format-version", "1"], base))
    members = {}
    for pkg in meta["packages"]:
        folder = Path(pkg["manifest_path"]).resolve().parent
        if folder == base or base in folder.parents:
            members[pkg["name"]] = (folder, pkg.get("publish") != [])
    return dict(sorted(members.items()))


def list_crate(name: str, cwd: Path, folder: Path, root: Path) -> Listing:
    where, in_tree = place(folder, root)
    item = Listing(name, "cargo", where, in_tree=in_tree)
    try:
        item.files = tool(["cargo", "package", "--list", "--allow-dirty", "-p", name], cwd).splitlines()
    except Exception as exc:  # noqa: BLE001 - a lister failure is a listing error, never a crash of the step
        item.error = describe(exc)
    return item


def cargo_listings(base: Path, root: Path, skipped: list[str] | None = None) -> list[Listing]:
    """The publishable crates at or below `base`; each `publish = false` crate is named in `skipped`."""
    if not (base / "Cargo.toml").is_file():
        return []
    try:
        members = cargo_members(base)
    except Exception as exc:  # noqa: BLE001
        where, in_tree = place(base, root)
        return [Listing(where, "cargo", where, error=f"cargo metadata: {describe(exc)}", in_tree=in_tree)]
    out = []
    for name, (folder, publish) in members.items():
        if not publish:
            print(f"{name}: publish = false; skipped", flush=True)
            if skipped is not None:
                skipped.append(f"{name} (publish = false)")
            continue
        out.append(list_crate(name, base, folder, root))
    return out


# --- npm -------------------------------------------------------------------------------------


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CiwfError(f"{path}: not JSON ({exc})") from None
    return data if isinstance(data, dict) else {}


def pnpm_packages(text: str) -> list[str]:
    """The `packages:` globs of a pnpm-workspace.yaml, block list or flow list; the other keys are ignored."""
    out: list[str] = []
    inside = False
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            key, _, rest = line.partition(":")
            inside = key.strip() == "packages"
            if inside and rest.strip().startswith("["):
                out += flow_entries(rest.strip()[1:-1])
            continue
        m = re.match(r"\s*-\s*(.+)$", line)
        if inside and m:
            out.append(m.group(1).strip().strip("'\""))
    return out


def flow_entries(body: str) -> list[str]:
    """The entries of a YAML flow list body, `'libs/core', 'libs/{web,cli}'`: split on commas outside quotes and
    braces, then unquoted."""
    out, current, quote, depth = [], "", "", 0
    for ch in body:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "{}":
            depth += 1 if ch == "{" else -1
        elif ch == "," and depth == 0:
            out.append(current)
            current = ""
            continue
        current += ch
    out.append(current)
    return [v.strip().strip("'\"") for v in out if v.strip()]


def npm_dirs(base: Path) -> list[Path]:
    """The package at `base` and its workspaces: package.json `workspaces`, else pnpm-workspace.yaml `packages`,
    with npm's brace expansion. Declared workspaces that match no package.json are an error."""
    meta = read_json(base / "package.json")
    spaces = meta.get("workspaces") or []
    patterns = list(spaces.get("packages", []) if isinstance(spaces, dict) else spaces)
    pnpm = base / "pnpm-workspace.yaml"
    if not patterns and pnpm.is_file():
        patterns = pnpm_packages(pnpm.read_text(encoding="utf-8"))
    members = [d for d in _globbed(base, patterns, "package.json") if d != base.resolve()]
    unmatched = [p for p in patterns if not p.startswith("!") and not _matches(base, p, "package.json")]
    if unmatched:
        raise CiwfError(f"workspaces {unmatched} match no package.json under {base}")
    return [base.resolve(), *members]


def list_npm_dir(
    folder: Path, root: Path, pack_into: Callable[[], Path] | None = None, skipped: list[str] | None = None
) -> Listing | None:
    """npm pack --dry-run --ignore-scripts of a package directory; with `pack_into`, a real `npm pack` with its
    lifecycle scripts into the fresh directory it returns, and the listing of the tarball it wrote
    (`Listing.tarball`). A private package is None, and named in `skipped`."""
    where, in_tree = place(folder, root)
    item = Listing(folder.name, "npm", where, in_tree=in_tree)
    try:
        meta = read_json(folder / "package.json")
        item.name = str(meta.get("name") or folder.name)
        if meta.get("private") is True:
            print(f"{item.name}: private; skipped", flush=True)
            if skipped is not None:
                skipped.append(f"{item.name} (private)")
            return None
        if pack_into is None:
            packed = json.loads(tool(["npm", "pack", "--dry-run", "--json", "--ignore-scripts"], folder))
            item.files = [f["path"] for f in packed[0]["files"]]
        else:
            pack_to = pack_into()
            packed = json.loads(tool(["npm", "pack", "--json", "--pack-destination", str(pack_to)], folder))
            item.tarball = str(pack_to / packed[0]["filename"])
            item.files = archive_files(Path(item.tarball))
        item.name = str(packed[0].get("name") or item.name)
    except Exception as exc:  # noqa: BLE001
        item.error = f"npm pack: {describe(exc)}"
    return item


def npm_listings(base: Path, root: Path, skipped: list[str] | None = None) -> list[Listing]:
    if not (base / "package.json").is_file():
        return []
    try:
        dirs = npm_dirs(base)
    except Exception as exc:  # noqa: BLE001
        where, in_tree = place(base, root)
        return [Listing(where, "npm", where, error=describe(exc), in_tree=in_tree)]
    return [item for d in dirs if (item := list_npm_dir(d, root, skipped=skipped))]


# --- Python ----------------------------------------------------------------------------------


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise CiwfError(f"{path}: not TOML ({exc})") from None


def python_dirs(base: Path) -> list[Path]:
    """The project at `base` when it has a [build-system], and its uv workspace members that have one."""
    doc = read_toml(base / "pyproject.toml")
    workspace = doc.get("tool", {}).get("uv", {}).get("workspace", {})
    patterns = list(workspace.get("members", [])) + [f"!{p}" for p in workspace.get("exclude", [])]
    dirs = [base.resolve()] if "build-system" in doc else []
    for d in _globbed(base, patterns, "pyproject.toml"):
        if d not in dirs and "build-system" in read_toml(d / "pyproject.toml"):
            dirs.append(d)
    return dirs


def list_python(folder: Path, root: Path) -> list[Listing]:
    name = folder.name
    where, in_tree = place(folder, root)
    out = tempfile.mkdtemp(prefix="ciwf-package-contents-")
    try:
        name = str(read_toml(folder / "pyproject.toml").get("project", {}).get("name") or folder.name)
        tool(["uv", "build", "--quiet", "--out-dir", out, str(folder)], folder)
        archives = sorted(Path(out).glob("*.tar.gz")) + sorted(Path(out).glob("*.whl"))
        if not archives:
            raise CiwfError("uv build wrote no sdist and no wheel")
        return [
            Listing(
                f"{name} ({'wheel' if a.suffix == '.whl' else 'sdist'})",
                "python",
                where,
                archive_files(a),
                in_tree=in_tree and a.suffix != ".whl",
                sdist=a.suffix != ".whl",
            )
            for a in archives
        ]
    except Exception as exc:  # noqa: BLE001
        return [Listing(name, "python", where, error=f"uv build: {describe(exc)}", in_tree=in_tree)]
    finally:
        shutil.rmtree(out, ignore_errors=True)


def python_listings(base: Path, root: Path) -> list[Listing]:
    if not (base / "pyproject.toml").is_file():
        return []
    try:
        dirs = python_dirs(base)
    except Exception as exc:  # noqa: BLE001
        where, in_tree = place(base, root)
        return [Listing(where, "python", where, error=describe(exc), in_tree=in_tree)]
    return [item for d in dirs for item in list_python(d, root)]


# --- the report ------------------------------------------------------------------------------


def parse_mode(text: str) -> str:
    mode = text.strip()
    if mode not in MODES:
        raise CiwfError(f"package-contents must be off, report or block, not '{mode}'")
    return mode


def parse_paths(text: str, root: Path) -> list[Path]:
    dirs = []
    for raw in text.split() or ["."]:
        rel = gha.normalize_root(raw)
        path = (root / rel).resolve()
        if not path.is_dir():
            raise CiwfError(f"package-contents-paths: {rel} is not a directory")
        dirs.append(path)
    return dirs


def _cell(denied: list[tuple[str, Rule]]) -> str:
    shown = "<br>".join(f"`{path}`" for path, _ in denied[:10])
    return shown + (f"<br>and {len(denied) - 10} more" if len(denied) > 10 else "") if denied else "-"


def _one(item: Listing, level: str, allow: list[str], root: Path) -> tuple[str, dict, int]:
    """Annotate one listing: its summary row, its results entry and its number of denied paths."""
    if item.error is not None:
        gha.annotate(level, f"{item.ecosystem} package {item.name}: {item.error}")
        entry = {"package": item.name, "ecosystem": item.ecosystem, "where": item.where, "error": item.error}
        return f"| {item.name} | {item.ecosystem} | error | {item.error.replace('|', '/')} |", entry, 0
    denied = findings(item, allow)
    print(f"{item.ecosystem} {item.name} ({item.where}): {len(item.files)} files, {len(denied)} denied", flush=True)
    for path, rule in denied:
        rel = gha.from_root(path, item.where)
        gha.annotate(
            level,
            f"{item.ecosystem} package {item.name} would ship {path}: the deny rule {rule.pattern} "
            f"({GROUPS[rule.group]}) covers it. {FIX[item.ecosystem]}, or allow it with package-contents-allow",
            file=rel if item.in_tree and (root / rel).is_file() else None,
        )
    entry = {
        "package": item.name,
        "ecosystem": item.ecosystem,
        "where": item.where,
        "files": len(item.files),
        "denied": [{"path": path, "rule": rule.pattern} for path, rule in denied],
    }
    return f"| {item.name} | {item.ecosystem} | {len(item.files)} | {_cell(denied)} |", entry, len(denied)


def report(
    listings: list[Listing],
    mode: str,
    allow: list[str],
    empty: str = "",
    extra: dict[str, str] | None = None,
    empty_notice: str = "",
) -> int:
    """Annotate each denied path, write the summary table and the outputs (plus `extra`); non-zero only in block
    mode with a denied path, a lister error or `empty`. `empty` names the configured paths that hold no package
    manifest: an error in block mode and a warning in report mode, beside any listing, and it makes a `pass`
    verdict `empty`. With no listing, `empty_notice` (every package found is unpublishable) or, without `empty`, a
    generic notice (an empty publish plan) is a notice that passes."""
    level = "error" if mode == "block" else "warning"
    root = repo_root()
    rows = ["### package-contents", "", f"Mode: `{mode}`", "", "| Package | Ecosystem | Files | Denied |", "|---|---|---|---|"]
    done = [_one(item, level, allow, root) for item in listings]
    rows += [row for row, _, _ in done]
    results = [entry for _, entry, _ in done]
    denied_total = sum(n for _, _, n in done)
    verdict = _verdict(listings, denied_total, mode, missing=bool(empty))
    _annotate_empty(level, empty, empty_notice if not listings else "", generic=not listings)
    gha.write_outputs({"verdict": verdict, "denied": str(denied_total), "results": json.dumps(results), **(extra or {})})
    gha.write_summary("\n".join(rows if listings else rows[:3] + ["No publishable package found."]))
    failed = verdict in ("fail", "error") or bool(empty)
    return 1 if mode == "block" and failed else 0


def _annotate_empty(level: str, empty: str, notice: str, generic: bool) -> None:
    if empty:
        gha.annotate(level, empty)
    if notice or (generic and not empty):
        gha.annotate("notice", notice or "package-contents: no publishable package found")


def _verdict(listings: list[Listing], denied_total: int, mode: str, missing: bool = False) -> str:
    """error > fail > warn > empty > pass; `missing` (a configured path with no manifest) is at least empty."""
    if not listings:
        return "empty"
    if any(item.error is not None for item in listings):
        return "error"
    if denied_total:
        return "fail" if mode == "block" else "warn"
    return "empty" if missing else "pass"


def crashed(ecosystem: str, exc: Exception) -> list[Listing]:
    """A lister bug as a listing error: a warning in report mode (exit 0), an error in block mode (exit 1)."""
    return [Listing("package-contents", ecosystem, ".", error=f"the check failed: {exc!r}", in_tree=False)]


def _off() -> int:
    gha.write_outputs({"verdict": "off", "denied": "0", "results": "[]"})
    return 0


def _allow() -> list[str]:
    return languages.parse_excludes(gha.env_raw("CIWF_ALLOW"))


def check(mode: str, allow: list[str], paths: str) -> int:
    mode = parse_mode(mode)
    if mode == "off":
        return _off()
    root = repo_root()
    bases = parse_paths(paths, root)
    listings: list[Listing] = []
    skipped: list[str] = []  # publish = false crates and private npm packages: found, but nothing can ship
    missing: list[Path] = []  # configured paths that yield neither a listing nor a skip: no manifest there
    try:
        for base in bases:
            skips_before = len(skipped)
            found = [*cargo_listings(base, root, skipped), *npm_listings(base, root, skipped), *python_listings(base, root)]
            if not found and len(skipped) == skips_before:
                missing.append(base)
            for item in found:
                if not any((i.ecosystem, i.name, i.where) == (item.ecosystem, item.name, item.where) for i in listings):
                    listings.append(item)
    except Exception as exc:  # noqa: BLE001
        listings, missing = crashed("any", exc), []
    shown = " ".join(relative(b, root) for b in missing)
    empty = f"no publishable package at {shown}; set package-contents-paths to the package directories" if missing else ""
    notice = f"no publishable package: {', '.join(dict.fromkeys(skipped))}" if skipped else ""
    return report(listings, mode, allow, empty=empty, empty_notice=notice)


def cmd_check() -> int:
    return check(gha.env("CIWF_MODE", "off"), _allow(), gha.env_raw("CIWF_PATHS"))


def cmd_crates() -> int:
    """publish-crates: the crates its plan step chose, from the working directory's workspace."""
    mode = parse_mode(gha.env("CIWF_MODE", "off"))
    if mode == "off":
        return _off()
    try:
        plan = json.loads(gha.env("CIWF_PLAN") or "[]")
    except ValueError:
        raise CiwfError("plan is not a JSON list; it comes from the crates-plan step") from None
    if not plan:
        return report([], mode, [])
    root, cwd = repo_root(), Path.cwd().resolve()
    try:
        members = cargo_members(cwd)
        listings = [list_crate(n, cwd, members[n][0] if n in members else cwd, root) for n in plan]
    except Exception as exc:  # noqa: BLE001
        where, in_tree = place(cwd, root)
        listings = [Listing(", ".join(map(str, plan)), "cargo", where, error=f"cargo metadata: {describe(exc)}", in_tree=in_tree)]
    return report(listings, mode, _allow())


def cmd_npm() -> int:
    """publish-npm: each package directory or tarball of its packages input. In block mode a directory is packed
    with its lifecycle scripts, and its tarball is both what is checked and what publish ships (`packed`)."""
    mode = parse_mode(gha.env("CIWF_MODE", "off"))
    if mode == "off":
        return _off()
    root = repo_root()
    listings: list[Listing] = []
    packed: dict[str, str] = {}
    pack_root: list[Path] = []

    def pack_into() -> Path:
        """A private directory per packed input, so two packages with one tarball name never collide. The shared
        parent is made on the first pack only, under RUNNER_TEMP."""
        if not pack_root:
            pack_root.append(Path(tempfile.mkdtemp(prefix="ciwf-npm-packed-", dir=os.environ.get("RUNNER_TEMP") or None)))
        return Path(tempfile.mkdtemp(prefix="entry-", dir=pack_root[0]))

    try:
        for line in gha.env("CIWF_PACKAGES").splitlines():
            entry = line.strip()
            if not entry:
                continue
            path = Path(entry)
            if is_tarball(path) and not path.is_dir():
                try:
                    listings.append(Listing(path.name, "npm", path.as_posix(), archive_files(path), in_tree=False))
                except Exception as exc:  # noqa: BLE001
                    listings.append(Listing(path.name, "npm", path.as_posix(), error=f"cannot read the tarball: {describe(exc)}"))
            elif item := list_npm_dir(path.resolve(), root, pack_into if mode == "block" else None):
                listings.append(item)
                if item.tarball:
                    packed[entry] = item.tarball
    except Exception as exc:  # noqa: BLE001
        listings, packed = crashed("npm", exc), {}
    return report(listings, mode, _allow(), extra={"packed": json.dumps(packed)})


def cmd_dists() -> int:
    """publish-pypi: every wheel and sdist in its dist-dir, as built; it builds nothing."""
    mode = parse_mode(gha.env("CIWF_MODE", "off"))
    if mode == "off":
        return _off()
    dist = Path(gha.env("CIWF_DIST_DIR", "dist"))
    listings = []
    try:
        archives = sorted([*dist.glob("*.whl"), *dist.glob("*.tar.gz")])
    except Exception as exc:  # noqa: BLE001
        archives, listings = [], crashed("python", exc)
    for archive in archives:
        try:
            files = archive_files(archive)
            listings.append(
                Listing(archive.name, "python", archive.as_posix(), files, in_tree=False, sdist=archive.suffix != ".whl")
            )
        except Exception as exc:  # noqa: BLE001
            listings.append(
                Listing(archive.name, "python", archive.as_posix(), error=f"cannot read the archive: {describe(exc)}")
            )
    return report(listings, mode, _allow())


COMMANDS = {"check": cmd_check, "crates": cmd_crates, "npm": cmd_npm, "dists": cmd_dists}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.package_contents {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


def cli() -> None:
    """ciwf-package-contents, for taskfiles/package.yml: the `check` command with flags, block by default."""
    ap = argparse.ArgumentParser(prog="ciwf-package-contents", description="List what each publishable package would ship.")
    ap.add_argument("--mode", default="block", help="off, report or block (default block)")
    ap.add_argument("--allow", default="", help="newline-separated globs that are never reported")
    ap.add_argument("--paths", default="", help="package directories, space or newline separated (default .)")
    args = ap.parse_args()
    gha.run_main(lambda: check(args.mode, languages.parse_excludes(args.allow), args.paths))


if __name__ == "__main__":
    gha.run_main(main)
