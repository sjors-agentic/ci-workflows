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
the package directories to check, each with its workspaces. A lister that fails is an error in block mode and
a warning in report mode, so report mode never fails the step.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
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
    error: str = ""
    in_tree: bool = True
    sdist: bool = False  # a Python sdist, whose root .gitignore is SDIST_ROOT_EXCEPTION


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


def archive_files(path: Path) -> list[str]:
    """A wheel's paths as they are; an sdist's or npm tarball's without the top directory (name-version/, package/)."""
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as zf:
            return [n for n in zf.namelist() if not n.endswith("/")]
    with tarfile.open(path) as tar:
        return [m.name.split("/", 1)[1] for m in tar.getmembers() if m.isfile() and "/" in m.name]


def _globbed(base: Path, patterns: list[str], manifest: str) -> list[Path]:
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
    item = Listing(name, "cargo", relative(folder, root))
    try:
        item.files = tool(["cargo", "package", "--list", "--allow-dirty", "-p", name], cwd).splitlines()
    except CiwfError as exc:
        item.error = str(exc)
    return item


def cargo_listings(base: Path, root: Path) -> list[Listing]:
    if not (base / "Cargo.toml").is_file():
        return []
    try:
        members = cargo_members(base)
    except (CiwfError, ValueError, KeyError) as exc:
        return [Listing(relative(base, root), "cargo", relative(base, root), error=f"cargo metadata: {exc}")]
    out = []
    for name, (folder, publish) in members.items():
        if not publish:
            print(f"{name}: publish = false; skipped", flush=True)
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
                out += [v.strip().strip("'\"") for v in rest.strip()[1:-1].split(",") if v.strip()]
            continue
        m = re.match(r"\s*-\s*(.+)$", line)
        if inside and m:
            out.append(m.group(1).strip().strip("'\""))
    return out


def npm_dirs(base: Path) -> list[Path]:
    """The package at `base` and its workspaces: package.json `workspaces`, else pnpm-workspace.yaml `packages`."""
    meta = read_json(base / "package.json")
    spaces = meta.get("workspaces") or []
    patterns = list(spaces.get("packages", []) if isinstance(spaces, dict) else spaces)
    pnpm = base / "pnpm-workspace.yaml"
    if not patterns and pnpm.is_file():
        patterns = pnpm_packages(pnpm.read_text(encoding="utf-8"))
    return [base.resolve(), *(d for d in _globbed(base, patterns, "package.json") if d != base.resolve())]


def list_npm_dir(folder: Path, root: Path) -> Listing | None:
    meta = read_json(folder / "package.json")
    name = str(meta.get("name") or folder.name)
    if meta.get("private") is True:
        print(f"{name}: private; skipped", flush=True)
        return None
    item = Listing(name, "npm", relative(folder, root))
    try:
        packed = json.loads(tool(["npm", "pack", "--dry-run", "--json", "--ignore-scripts"], folder))
        item.files = [f["path"] for f in packed[0]["files"]]
        item.name = str(packed[0].get("name") or name)
    except (CiwfError, ValueError, KeyError, IndexError) as exc:
        item.error = f"npm pack: {exc}"
    return item


def npm_listings(base: Path, root: Path) -> list[Listing]:
    if not (base / "package.json").is_file():
        return []
    return [item for d in npm_dirs(base) if (item := list_npm_dir(d, root))]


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
    name = str(read_toml(folder / "pyproject.toml").get("project", {}).get("name") or folder.name)
    where = relative(folder, root)
    out = tempfile.mkdtemp(prefix="ciwf-package-contents-")
    try:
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
                in_tree=a.suffix != ".whl",
                sdist=a.suffix != ".whl",
            )
            for a in archives
        ]
    except (CiwfError, tarfile.TarError, zipfile.BadZipFile) as exc:
        return [Listing(name, "python", where, error=f"uv build: {exc}")]
    finally:
        shutil.rmtree(out, ignore_errors=True)


def python_listings(base: Path, root: Path) -> list[Listing]:
    if not (base / "pyproject.toml").is_file():
        return []
    return [item for d in python_dirs(base) for item in list_python(d, root)]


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


def report(listings: list[Listing], mode: str, allow: list[str]) -> int:
    """Annotate each denied path, write the summary table and the outputs; non-zero only in block mode with a
    denied path or a lister error."""
    level = "error" if mode == "block" else "warning"
    root = repo_root()
    rows = ["### package-contents", "", f"Mode: `{mode}`", "", "| Package | Ecosystem | Files | Denied |", "|---|---|---|---|"]
    results = []
    denied_total = errors = 0
    for item in listings:
        if item.error:
            errors += 1
            gha.annotate(level, f"{item.ecosystem} package {item.name}: {item.error}")
            rows.append(f"| {item.name} | {item.ecosystem} | error | {item.error.replace('|', '/')} |")
            results.append({"package": item.name, "ecosystem": item.ecosystem, "where": item.where, "error": item.error})
            continue
        denied = findings(item, allow)
        denied_total += len(denied)
        print(f"{item.ecosystem} {item.name} ({item.where}): {len(item.files)} files, {len(denied)} denied", flush=True)
        for path, rule in denied:
            rel = gha.from_root(path, item.where)
            gha.annotate(
                level,
                f"{item.ecosystem} package {item.name} would ship {path}: the deny rule {rule.pattern} "
                f"({GROUPS[rule.group]}) covers it. {FIX[item.ecosystem]}, or allow it with package-contents-allow",
                file=rel if item.in_tree and (root / rel).is_file() else None,
            )
        rows.append(f"| {item.name} | {item.ecosystem} | {len(item.files)} | {_cell(denied)} |")
        results.append(
            {
                "package": item.name,
                "ecosystem": item.ecosystem,
                "where": item.where,
                "files": len(item.files),
                "denied": [{"path": path, "rule": rule.pattern} for path, rule in denied],
            }
        )
    if not listings:
        verdict = "empty"
        gha.annotate("notice", "package-contents: no publishable package found")
    elif errors:
        verdict = "error"
    elif denied_total:
        verdict = "fail" if mode == "block" else "warn"
    else:
        verdict = "pass"
    gha.write_outputs({"verdict": verdict, "denied": str(denied_total), "results": json.dumps(results)})
    gha.write_summary("\n".join(rows if listings else rows[:3] + ["No publishable package found."]))
    return 1 if mode == "block" and (denied_total or errors) else 0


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
    listings: list[Listing] = []
    for base in parse_paths(paths, root):
        for lister in (cargo_listings, npm_listings, python_listings):
            for item in lister(base, root):
                if not any((i.ecosystem, i.name, i.where) == (item.ecosystem, item.name, item.where) for i in listings):
                    listings.append(item)
    return report(listings, mode, allow)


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
    except (CiwfError, ValueError, KeyError) as exc:
        return report([Listing(", ".join(plan), "cargo", relative(cwd, root), error=f"cargo metadata: {exc}")], mode, [])
    listings = [list_crate(n, cwd, members[n][0] if n in members else cwd, root) for n in plan]
    return report(listings, mode, _allow())


def cmd_npm() -> int:
    """publish-npm: each package directory or .tgz file of its packages input."""
    mode = parse_mode(gha.env("CIWF_MODE", "off"))
    if mode == "off":
        return _off()
    root = repo_root()
    listings = []
    for line in gha.env("CIWF_PACKAGES").splitlines():
        path = Path(line.strip())
        if not line.strip():
            continue
        if path.suffix == ".tgz":
            try:
                listings.append(Listing(path.name, "npm", path.as_posix(), archive_files(path), in_tree=False))
            except (OSError, tarfile.TarError) as exc:
                listings.append(Listing(path.name, "npm", path.as_posix(), error=f"cannot read the tarball: {exc}"))
        elif item := list_npm_dir(path.resolve(), root):
            listings.append(item)
    return report(listings, mode, _allow())


def cmd_dists() -> int:
    """publish-pypi: every wheel and sdist in its dist-dir, as built; it builds nothing."""
    mode = parse_mode(gha.env("CIWF_MODE", "off"))
    if mode == "off":
        return _off()
    dist = Path(gha.env("CIWF_DIST_DIR", "dist"))
    listings = []
    for archive in sorted([*dist.glob("*.whl"), *dist.glob("*.tar.gz")]):
        try:
            files = archive_files(archive)
            listings.append(
                Listing(archive.name, "python", archive.as_posix(), files, in_tree=False, sdist=archive.suffix != ".whl")
            )
        except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
            listings.append(Listing(archive.name, "python", archive.as_posix(), error=f"cannot read the archive: {exc}"))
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
