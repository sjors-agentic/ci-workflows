"""hygiene.yml: dead code, unused dependencies, duplication and complexity in one job (docs/hygiene.md).

    python -m ciwf.hygiene plan   # resolve languages and mode, decide which checks run, write the install flags
    python -m ciwf.hygiene run    # run the planned checks, write the verdict and the SARIF

Checks, by the language that selects them:

- shear (rust): cargo-shear, unused dependencies, at each top-most Cargo.toml;
- vulture (python): dead code at the confidence you set (100 by default), over `src`;
- deptry (python): unused, missing and transitive dependencies, in the project's synced uv environment;
- knip (js): unused files, exports and dependencies, on trusted runs;
- deadcode (go): unreachable functions, on trusted runs in full mode;
- jscpd and lizard (every language): duplication and cognitive complexity, never failing.

Every check reports ran | empty | skipped | error with a count. A finding fails the verdict only for a
check named in `enforce`; the rest only report. The self-hosted tools that execute the repository's own
code (knip's config, deadcode's build, deptry's environment sync) are skipped on a pull request from a fork.
"""

from __future__ import annotations

import csv
import functools
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable

from ciwf import gha, languages
from ciwf.gha import CiwfError, run, slug

CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "lizard")
CHECK_LANGUAGE = {"shear": "rust", "vulture": "python", "deptry": "python", "knip": "js", "deadcode": "go"}
USED_LANGUAGES = ("rust", "python", "js", "go")
# jscpd and lizard measure the code itself and are noisy by nature: they report and never fail.
NEVER_FAIL = ("jscpd", "lizard")
# These run the repository's own code: knip loads its config and plugins, deadcode compiles the module,
# deptry needs the synced environment (a build backend runs). A fork's pull request does not get them.
TRUSTED_ONLY = ("deptry", "knip", "deadcode")
FULL_ONLY = ("deadcode",)
MODES = ("auto", "pr", "full")
SOURCE_EXT = (
    ".py", ".rs", ".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte", ".java", ".kt",
    ".scala", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".lua",
)  # fmt: skip
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte")
JS_FILES = ("package.json", "tsconfig.json", "knip.json", "knip.jsonc", ".knip.json", ".knip.jsonc", "package-lock.json",
            "pnpm-lock.yaml", "yarn.lock", "bun.lock")  # fmt: skip
PY_FILES = ("pyproject.toml", "uv.lock")
RUST_FILES = ("Cargo.toml", "Cargo.lock")
# Generated code and build output: not worth reporting duplicates in. presets/jscpd/.jscpd.json holds the same list.
JSCPD_IGNORE = (
    "**/node_modules/**", "**/vendor/**", "**/target/**", "**/dist/**", "**/build/**", "**/.venv/**", "**/__pycache__/**",
    "**/*.min.js", "**/*.pb.go", "**/*_pb2.py", "**/*_pb2_grpc.py", "**/*.generated.*", "**/*_generated.*", "**/*.lock",
    "**/package-lock.json", "**/pnpm-lock.yaml", "**/Cargo.lock", "**/go.sum", "**/*.snap",
)  # fmt: skip
LIZARD_EXCLUDE = ("*/node_modules/*", "*/vendor/*", "*/target/*", "*/dist/*", "*/.venv/*", "*_pb2.py", "*.pb.go", "*.min.js")
MAX_ANNOTATIONS = 25
MAX_SUMMARY_ROWS = 60
DEADCODE_TOOL = re.compile(r"^\s*(?:tool\s+)?golang\.org/x/tools/cmd/deadcode\s*$", re.MULTILINE)
VULTURE_LINE = re.compile(r"^(?P<file>.+?):(?P<line>\d+): (?P<msg>.*) \((?P<conf>\d+)% confidence(?:, \d+ lines?)?\)$")
VULTURE_KIND = re.compile(r"^(unused \w+|unreachable code|unsatisfiable \w+|redundant \w+)")


def finding(rule: str, file: str, line: int, message: str, also: str = "") -> dict:
    return {"rule": rule, "file": file, "line": max(int(line or 1), 1), "message": message, "also": also}


def result(status="skipped", count=0, findings=(), reason="", report_only=True) -> dict:
    ids = sorted({f["rule"] for f in findings})
    return {"status": status, "count": count, "ids": ids, "reason": reason, "report_only": report_only}


# --- inputs ------------------------------------------------------------------------------------------------------


def words(text: str) -> list[str]:
    return [w for w in re.split(r"[\s,]+", text or "") if w]


def parse_names(text: str, what: str) -> set[str]:
    """`all` or a space or comma separated list of check names."""
    names = words(text)
    if names == ["all"]:
        return set(CHECKS)
    unknown = sorted(set(names) - set(CHECKS))
    if unknown:
        raise CiwfError(f"{what}: unknown check '{unknown[0]}'. Known: all, {', '.join(CHECKS)}")
    return set(names)


def resolve_mode(mode: str, event: str) -> str:
    if mode not in MODES:
        raise CiwfError(f"mode must be one of {', '.join(MODES)}, not '{mode}'")
    if mode == "auto":
        return "pr" if event in ("pull_request", "merge_group") else "full"
    return mode


# --- git ---------------------------------------------------------------------------------------------------------


def parse_name_status(out: str) -> list[str]:
    tokens = out.split("\0")
    paths, i = [], 0
    while i < len(tokens) and tokens[i]:
        n = 2 if tokens[i][:1] in ("R", "C") else 1
        paths.extend(tokens[i + 1 : i + 1 + n])
        i += 1 + n
    return [p for p in paths if p]


def git_ok(*args: str) -> bool:
    return subprocess.run(["git", *args], capture_output=True, check=False).returncode == 0


def changed_paths(event: str, merge_group_base: str = "", pr_base: str = "") -> list[str] | None:
    """Repository-relative files a pull request or merge group changes; None when there is no diff to take.
    `pr_base` is set on an exact-head checkout: HEAD is the PR head, so the diff is base...HEAD, the PR's own changes.
    Like the merge-group diff it skips rename detection: the blob-less clone would fetch blobs to compare, and the
    checkout keeps no credentials for that on a private repository."""
    if event == "pull_request" and pr_base:
        if git_ok("rev-parse", "--verify", "-q", f"{pr_base}^{{commit}}"):
            return parse_name_status(gha.git("diff", "-z", "--name-status", "--no-renames", f"{pr_base}...HEAD"))
        return None
    if event == "pull_request" and git_ok("rev-parse", "--verify", "-q", "HEAD^2"):
        return parse_name_status(gha.git("diff", "-z", "--name-status", "-M", "HEAD^1", "HEAD"))
    if event == "merge_group" and merge_group_base and git_ok("rev-parse", "--verify", "-q", f"{merge_group_base}^{{commit}}"):
        return parse_name_status(gha.git("diff", "-z", "--name-status", "--no-renames", merge_group_base, "HEAD"))
    return None


# --- plan --------------------------------------------------------------------------------------------------------


def touches(changed: list[str], names: tuple[str, ...] = (), ext: tuple[str, ...] = ()) -> bool:
    return any(os.path.basename(p) in names or p.endswith(ext) for p in changed) if (names or ext) else False


def applicable(check: str, changed: list[str]) -> str:
    """'' when a pull request's changed files call for the check, else the reason it is skipped."""
    hit = {
        "shear": touches(changed, RUST_FILES, (".rs",)),
        "vulture": touches(changed, (), (".py",)),
        "deptry": touches(changed, PY_FILES + ("requirements.txt",), (".py",)),
        "knip": touches(changed, JS_FILES, JS_EXT),
        "jscpd": touches(changed, (), SOURCE_EXT),
        "lizard": touches(changed, (), SOURCE_EXT),
    }.get(check, True)
    return "" if hit else "no file it reads changed"


def plan(cfg: dict, resolved: list[str], changed: list[str] | None, has_source: bool = False) -> dict:
    """Which checks run, and why the others do not. jscpd and lizard read any source file, so they need no language."""
    full = cfg["mode"] == "full" or changed is None
    if changed is not None:
        why = f"diff of {len(changed)} file(s)"
    else:
        why = "full scan" if cfg["mode"] == "full" else "full scan: no pull request or merge group diff"
    checks = {}
    for name in CHECKS:
        run_it, reason = True, ""
        lang = CHECK_LANGUAGE.get(name)
        if name not in cfg["checks"]:
            run_it, reason = False, f"{name} not in checks"
        elif lang and lang not in resolved:
            run_it, reason = False, f"{lang} not selected"
        elif not lang and not resolved and not has_source:
            run_it, reason = False, "no source file"
        elif name in TRUSTED_ONLY and cfg["fork"]:
            run_it, reason = False, "a fork's pull request: this check runs the repository's code"
        elif name in FULL_ONLY and not full:
            run_it, reason = False, "full mode only"
        elif not full and (why_not := applicable(name, changed or [])):
            run_it, reason = False, why_not
        checks[name] = {"run": run_it, "reason": reason}
    return {
        "languages": resolved,
        "mode": "full" if full else "pr",
        "why": why,
        "changed": None if full else changed,
        "checks": checks,
    }


def run_plan() -> int:
    cfg = config_from_env()
    root = cfg["root"]
    files = languages.list_files(root, cfg["excludes"])
    found = languages.detect(files)
    res = languages.resolve(languages.parse(cfg["languages"]), found, USED_LANGUAGES)
    for n in res.notices:
        gha.annotate("notice", n)
    empty = sorted(name for name in res.forced if not found.get(name))
    if empty:
        raise CiwfError(f"languages: forced {', '.join(empty)} but no matching files under '{root}'")
    mode = resolve_mode(cfg["mode_input"], cfg["event"])
    changed = changed_paths(cfg["event"], cfg["merge_group_base"], cfg["pr_base"]) if mode == "pr" else None
    if changed is not None:  # root-relative, and only what lies under the root
        changed = [c for p in changed if (c := gha.to_root(p, root)) is not None]
    has_source = any(f.endswith(SOURCE_EXT) for f in files)
    p = plan({**cfg, "mode": mode}, res.languages, changed, has_source)
    os.makedirs(cfg["work"], exist_ok=True)
    with open(os.path.join(cfg["work"], "plan.json"), "w", encoding="utf-8") as f:
        json.dump(p, f)
    on = {name: p["checks"][name]["run"] for name in CHECKS}
    gha.write_outputs(
        {
            "languages": res.to_json(),
            "mode": p["mode"],
            "mode-reason": p["why"],
            **{f"run-{name}": str(v).lower() for name, v in on.items()},
            "node": str(on["knip"] or on["jscpd"]).lower(),
        }
    )
    lines = [f"hygiene plan: {p['why']}; languages {res.to_json()}"]
    lines += [f"  {n}: {'run' if c['run'] else 'skip (' + c['reason'] + ')'}" for n, c in p["checks"].items()]
    print("\n".join(lines))
    return 0


# --- project directories -----------------------------------------------------------------------------------------


def project_dirs(files: list[str], marker: str, covers: Callable[[str, str], bool] | None = None) -> list[str]:
    """Directories (root-relative, `.` for the root) that hold `marker`, outermost first.

    A directory `d` is dropped when an outer project `o` has `covers(o, d)` (a Cargo or npm workspace member).
    Without `covers`, every directory counts: a nested manifest is its own project."""
    dirs = sorted({os.path.dirname(p) or "." for p in files if os.path.basename(p) == marker}, key=lambda d: (d.count("/"), d))
    out: list[str] = []
    for d in dirs:
        if not any((o == "." or d.startswith(o + "/")) and covers is not None and covers(o, d) for o in out):
            out.append(d)
    return out


def touched_dirs(dirs: list[str], changed: list[str] | None) -> set[str]:
    """The projects a pull request touches: each changed file belongs to the nearest project above it.

    A full run touches every project. A nested project that no workspace covers does not touch its parent."""
    if changed is None:
        return set(dirs)
    hit = set()
    for p in changed:
        owners = [d for d in dirs if d == "." or p.startswith(d + "/")]
        if owners:
            hit.add(max(owners, key=lambda d: 0 if d == "." else d.count("/") + 1))
    return hit


def own_files(changed: list[str] | None, suffixes: tuple[str, ...], names: tuple[str, ...]) -> list[str] | None:
    """The changed files a check reads: a changelog beside a crate must not pull the crate's project into scope."""
    if changed is None:
        return None
    return [p for p in changed if p.endswith(suffixes) or os.path.basename(p) in names]


SHEAR_SUFFIXES, SHEAR_NAMES = (".rs",), ("Cargo.toml", "Cargo.lock")
DEPTRY_SUFFIXES, DEPTRY_NAMES = (".py",), ("pyproject.toml", "uv.lock", "requirements.txt")


@functools.cache
def _segment_glob(pattern: str) -> re.Pattern[str]:
    """A Cargo, npm or pnpm workspace glob: `*` stays inside one path segment, `**` crosses them."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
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
    return re.compile("".join(out) + r"\Z")


def workspace_match(patterns: list[str], rel: str) -> bool:
    """`rel` is selected by the globs; a leading `!` excludes (npm and pnpm style)."""
    chosen = False
    for g in patterns:
        negate = g.startswith("!")
        glob = g.removeprefix("!").removeprefix("./").rstrip("/")
        if _segment_glob(glob).match(rel):
            chosen = not negate
    return chosen


def join(*parts: str) -> str:
    return os.path.normpath(os.path.join(*parts)).replace(os.sep, "/")


def keep_changed(findings: list[dict], changed: list[str] | None) -> list[dict]:
    """A pull request reports the findings in files it changes (a global tool runs on the whole repository)."""
    if changed is None:
        return findings
    names = set(changed)
    return [f for f in findings if f["file"] in names or f["also"] in names]


def drop_excluded(findings: list[dict], excludes: list[str], root: str = ".") -> list[dict]:
    """exclude-paths are repository-relative globs; findings are relative to the root."""
    return [f for f in findings if not languages.is_excluded(gha.from_root(f["file"], root), excludes)]


# --- the checks --------------------------------------------------------------------------------------------------


class Hygiene:
    def __init__(self, cfg: dict, plan_: dict, files: list[str]):
        self.cfg, self.plan, self.files = cfg, plan_, files
        self.root, self.work = cfg["root"], cfg["work"]
        self.changed = plan_["changed"]
        os.makedirs(self.work, exist_ok=True)
        self.findings: dict[str, list[dict]] = {}

    def at(self, d: str) -> str:
        return gha.from_root(d, self.root) if d != "." else self.root

    def root_rel(self, d: str, path: str) -> str:
        """A path a tool reports when run in project directory `d` -> relative to the root."""
        return join(d, path) if d != "." else join(path)

    def at_root(self, path: str) -> str:
        return gha.from_root(path, self.root)

    def cargo_member(self, outer: str, inner: str) -> bool:
        """True when the workspace at `outer` lists the crate at `inner` in `members` and not in `exclude`."""
        try:
            ws = tomllib.loads(self.read(outer, "Cargo.toml")).get("workspace")
        except tomllib.TOMLDecodeError:
            return False
        if not isinstance(ws, dict):
            return False
        rel = inner if outer == "." else inner[len(outer) + 1 :]

        members, exclude = ws.get("members") or [], ws.get("exclude") or []
        return workspace_match(members, rel) and not workspace_match(exclude, rel)

    def js_member(self, outer: str, inner: str) -> bool:
        """True when the npm, yarn or pnpm workspace at `outer` lists the package at `inner`."""
        rel = inner if outer == "." else inner[len(outer) + 1 :]
        patterns: list[str] = []
        try:
            ws = json.loads(self.read(outer, "package.json") or "{}").get("workspaces")
        except ValueError:
            ws = None
        if isinstance(ws, dict):
            ws = ws.get("packages")
        if isinstance(ws, list):
            patterns += [g for g in ws if isinstance(g, str)]
        in_packages = False  # pnpm-workspace.yaml: the `packages:` list, read without a YAML parser
        for line in self.read(outer, "pnpm-workspace.yaml").splitlines():
            if re.match(r"^packages\s*:", line):
                in_packages = True
            elif in_packages and (m := re.match(r"^\s*-\s*['\"]?([^'\"#]+?)['\"]?\s*(?:#.*)?$", line)):
                patterns.append(m.group(1))
            elif in_packages and line.strip() and not line.startswith((" ", "-")):
                in_packages = False
        return workspace_match(patterns, rel)

    def read(self, d: str, name: str) -> str:
        try:
            return pathlib.Path(self.at(d), name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def done(self, name: str, found: list[dict], narrow: bool = False) -> dict:
        """Drop the excluded paths and count. `narrow` keeps a pull request's files only: the check is global."""
        kept = drop_excluded(found, self.cfg["excludes"], self.root)
        if narrow:
            kept = keep_changed(kept, self.changed)
        self.findings[name] = kept
        return result("ran", len(kept), kept)

    # shear

    def shear(self) -> dict:
        # A workspace root covers its members; a crate outside any workspace is its own project.
        dirs = project_dirs(self.files, "Cargo.toml", self.cargo_member)
        if not dirs:
            return result("empty", reason="no Cargo.toml")
        hit = touched_dirs(dirs, own_files(self.changed, SHEAR_SUFFIXES, SHEAR_NAMES))
        dirs = [d for d in dirs if d in hit]
        if not dirs:
            return result("empty", reason="no Rust project changed")
        if not shutil.which("cargo"):
            return result("error", reason="cargo is not on PATH; cargo-shear reads `cargo metadata`")
        found: list[dict] = []
        for d in dirs:
            out = os.path.join(self.work, f"shear-{slug(d)}.json")
            cmd = [
                "cargo-shear",
                "--format",
                "json",
                *(["--locked"] if os.path.isfile(os.path.join(self.at(d), "Cargo.lock")) else []),
            ]
            rc = run(cmd, cwd=self.at(d), stdout=out)
            if rc not in (0, 1):
                return result("error", reason=f"cargo-shear exited {rc} in {d}")
            try:
                found += parse_shear(out, lambda p, d=d: self.root_rel(d, p), lambda p, d=d: os.path.join(self.at(d), p))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return result("error", reason=f"unreadable cargo-shear output in {d}: {exc}")
        return self.done("shear", found)

    # vulture

    def vulture(self) -> dict:
        # Without a pyproject.toml (a requirements.txt project), the root is the project.
        dirs = project_dirs(self.files, "pyproject.toml")
        paths = words(self.cfg["vulture_paths"])
        if "." not in dirs and any(os.path.exists(os.path.join(self.root, p)) for p in paths):
            dirs = [".", *dirs]
        whitelist = self.cfg["vulture_whitelist"]
        if whitelist and not os.path.isfile(self.at_root(whitelist)):
            return result("error", reason=f"vulture-whitelist '{whitelist}' is not a file under root")
        found: list[dict] = []
        ran = 0
        for d in dirs:
            targets = [p for p in paths if os.path.exists(os.path.join(self.at(d), p))]
            if not targets:
                continue
            ran += 1
            cmd = ["vulture", "--min-confidence", str(self.cfg["vulture_confidence"]), *targets]
            if whitelist:
                cmd.append(os.path.relpath(self.at_root(whitelist), self.at(d)))
            out = os.path.join(self.work, f"vulture-{slug(d)}.txt")
            rc = run(cmd, cwd=self.at(d), stdout=out)
            if rc not in (0, 3):
                return result("error", reason=f"vulture exited {rc} in {d}")
            parsed = parse_vulture(out, lambda p, d=d: self.root_rel(d, p))
            if rc == 3 and not parsed:
                return result("error", reason=f"vulture exited 3 in {d} but no finding line could be read")
            found += parsed
        if not ran:
            return result("empty", reason=f"none of {', '.join(paths)} exists under a Python project")
        return self.done("vulture", found, narrow=True)

    # deptry

    def deptry(self) -> dict:
        found: list[dict] = []
        ran = 0
        version = gha.env("DEPTRY_VERSION")
        newer = gha.env("UV_EXCLUDE_NEWER")
        # A project's lock does not hold exclude-newer: the sync runs without it, deptry's own install with it.
        sync_env = {k: v for k, v in os.environ.items() if k != "UV_EXCLUDE_NEWER"}
        locked = [d for d in project_dirs(self.files, "pyproject.toml") if os.path.isfile(os.path.join(self.at(d), "uv.lock"))]
        hit = touched_dirs(locked, own_files(self.changed, DEPTRY_SUFFIXES, DEPTRY_NAMES))
        for d in locked:
            if d not in hit:
                continue
            ran += 1
            if run(["uv", "sync", "--locked"], cwd=self.at(d), env=sync_env) != 0:
                return result("error", reason=f"uv sync --locked failed in {d}")
            out = os.path.join(self.work, f"deptry-{slug(d)}.json")
            cmd = ["uv", "run", "--no-sync", "--with", f"deptry=={version}", *(["--exclude-newer", newer] if newer else []),
                   "deptry", ".", "--no-ansi", "--json-output", out]  # fmt: skip
            rc = run(cmd, cwd=self.at(d), env=sync_env)
            if rc not in (0, 1):
                return result("error", reason=f"deptry exited {rc} in {d}")
            try:
                found += parse_deptry(out, lambda p, d=d: self.root_rel(d, p)) if rc == 1 else []
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return result("error", reason=f"unreadable deptry output in {d}: {exc}")
        if not ran:
            return result(
                "empty", reason="no changed project with a pyproject.toml and a uv.lock: deptry needs the synced environment"
            )
        return self.done("deptry", found)

    # knip

    def knip(self) -> dict:
        found: list[dict] = []
        ran = 0

        # knip reads a workspace from its root, so a workspace root covers the packages it lists.
        for d in project_dirs(self.files, "package.json", self.js_member):
            ran += 1
            install = js_install(self.at(d))
            if install:
                if not shutil.which(install[0]):
                    return result("error", reason=f"{install[0]} is not on PATH; knip needs the installed dependencies in {d}")
                if run(install, cwd=self.at(d)) != 0:
                    return result("error", reason=f"{' '.join(install)} failed in {d}")
            out = os.path.join(self.work, f"knip-{slug(d)}.json")
            rc = run(["knip", "--reporter", "json", "--no-progress"], cwd=self.at(d), stdout=out)
            if rc not in (0, 1):
                return result("error", reason=f"knip exited {rc} in {d}")
            try:
                found += keep_changed(parse_knip(out, lambda p, d=d: self.root_rel(d, p)), self.changed)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return result("error", reason=f"unreadable knip output in {d}: {exc}")
        if not ran:
            return result("empty", reason="no package.json")
        return self.done("knip", found)

    # deadcode

    def deadcode(self) -> dict:
        found: list[dict] = []
        ran = 0
        version = gha.env("DEADCODE_VERSION")
        for d in project_dirs(self.files, "go.mod"):
            ran += 1
            out = os.path.join(self.work, f"deadcode-{slug(d)}.json")
            mod = pathlib.Path(self.at(d), "go.mod").read_text(encoding="utf-8")
            base = (
                ["go", "tool", "deadcode"]
                if DEADCODE_TOOL.search(mod)
                else ["go", "run", f"golang.org/x/tools/cmd/deadcode@{version}"]
            )
            rc = run([*base, "-test", "-json", "./..."], cwd=self.at(d), stdout=out)
            if rc != 0:
                return result("error", reason=f"deadcode exited {rc} in {d}")
            try:
                found += parse_deadcode(out, lambda p, d=d: self.root_rel(d, p))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return result("error", reason=f"unreadable deadcode output in {d}: {exc}")
        if not ran:
            return result("empty", reason="no go.mod")
        return self.done("deadcode", found)

    # jscpd

    def jscpd(self) -> dict:
        out = os.path.join(self.work, "jscpd")
        config = os.path.join(self.root, ".jscpd.json")
        cmd = ["jscpd", "--reporters", "json", "--output", out, "--silent"]
        cmd += (
            ["--config", ".jscpd.json"]
            if os.path.isfile(config)
            else ["--min-tokens", str(self.cfg["jscpd_min_tokens"]), "--ignore", ",".join(JSCPD_IGNORE)]
        )
        rc = run([*cmd, "."], cwd=self.root)
        if rc != 0:
            return result("error", reason=f"jscpd exited {rc}")
        try:
            found = parse_jscpd(os.path.join(out, "jscpd-report.json"), lambda p: self.root_rel(".", p))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return result("error", reason=f"unreadable jscpd output: {exc}")
        return self.done("jscpd", found, narrow=True)

    # lizard

    def lizard(self) -> dict:
        out = os.path.join(self.work, "lizard.csv")
        targets = (
            [self.at_root(p) for p in self.changed if p.endswith(SOURCE_EXT) and os.path.isfile(self.at_root(p))]
            if self.changed is not None
            else [self.root]
        )
        if not targets:
            return result("empty", reason="no changed source file")
        cmd = [
            "lizard",
            "-Ecognitive",
            "--CogC",
            str(self.cfg["lizard_cogc"]),
            "--csv",
            *(a for x in LIZARD_EXCLUDE for a in ("-x", x)),
            *targets,
        ]
        rc = run(cmd, stdout=out)
        if rc not in (0, 1):
            return result("error", reason=f"lizard exited {rc}")
        try:
            found = parse_lizard(
                out, self.cfg["lizard_cogc"], lambda p: gha.to_root(os.path.normpath(p).replace(os.sep, "/"), self.root) or p
            )
        except (OSError, ValueError, IndexError) as exc:
            return result("error", reason=f"unreadable lizard output: {exc}")
        return self.done("lizard", found)


# --- parsers -----------------------------------------------------------------------------------------------------


def line_of(path: str, offset: int) -> int:
    try:
        with open(path, "rb") as f:
            return f.read(offset).count(b"\n") + 1
    except OSError:
        return 1


def parse_shear(path: str, rel, abspath=None) -> list[dict]:
    """cargo-shear --format json: the error findings. A warning is advice, not a finding."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = []
    for item in data.get("findings", []):
        if item.get("severity") != "error":
            continue
        file = item.get("file") or "Cargo.toml"
        offset = (item.get("location") or {}).get("offset")
        line = line_of(abspath(file), offset) if abspath and isinstance(offset, int) else 1
        out.append(finding(item.get("code", "shear"), rel(file), line, item.get("message", "")))
    return out


def parse_vulture(path: str, rel) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for text in f:
            m = VULTURE_LINE.match(text.rstrip("\n"))
            if m:
                kind = VULTURE_KIND.match(m["msg"])
                out.append(
                    finding(
                        f"vulture/{(kind.group(1) if kind else 'dead-code').replace(' ', '-')}",
                        rel(m["file"]),
                        int(m["line"]),
                        f"{m['msg']} ({m['conf']}% confidence)",
                    )
                )
    return out


def parse_deptry(path: str, rel) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = []
    for item in data:
        loc = item.get("location") or {}
        err = item["error"]
        out.append(
            finding(
                f"deptry/{err['code']}",
                rel(loc.get("file") or "pyproject.toml"),
                loc.get("line") or 1,
                err.get("message", ""),
            )
        )
    return out


def parse_knip(path: str, rel) -> list[dict]:
    """knip --reporter json: `issues` holds one entry per file, each with a list per issue type."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = []
    for issue in data.get("issues", []):
        file = issue["file"]
        for kind, items in issue.items():
            if kind in ("file", "owners") or not isinstance(items, (list, dict)):
                continue
            flat = [i for v in items.values() for i in v] if isinstance(items, dict) else items
            for item in flat:
                name = item.get("name", "") if isinstance(item, dict) else str(item)
                out.append(
                    finding(
                        f"knip/{kind}",
                        rel(file),
                        (item.get("line") if isinstance(item, dict) else 1) or 1,
                        f"unused {kind}: {name}" if kind != "files" else f"unused file: {name}",
                    )
                )
    return out


def parse_deadcode(path: str, rel) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    out = []
    for pkg in (json.loads(text) if text else None) or []:
        for fn in pkg.get("Funcs") or []:
            if fn.get("Generated"):
                continue
            pos = fn["Position"]
            out.append(
                finding("deadcode/unreachable-func", rel(pos["File"]), pos.get("Line", 1), f"unreachable func: {fn['Name']}")
            )
    return out


def parse_jscpd(path: str, rel) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = []
    for dup in data.get("duplicates", []):
        a, b = dup["firstFile"], dup["secondFile"]
        out.append(
            finding(
                "jscpd/clone",
                rel(a["name"]),
                a.get("start", 1),
                f"{dup.get('lines', '?')} lines, {dup.get('tokens', '?')} tokens duplicated in {rel(b['name'])}:{b.get('start', 1)}",
                also=rel(b["name"]),
            )
        )
    return out


def parse_lizard(path: str, limit: int, rel) -> list[dict]:
    """lizard --csv: nloc, ccn, token, param, length, location, file, name, long name, start, end, cognitive."""
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 12 or not row[11].isdigit():
                continue
            cog = int(row[11])
            if cog > limit:
                out.append(
                    finding(
                        "lizard/cognitive-complexity",
                        rel(row[6]),
                        int(row[9]),
                        f"{row[7]} has cognitive complexity {cog} (limit {limit})",
                    )
                )
    return out


# --- JS install --------------------------------------------------------------------------------------------------

JS_LOCKS = (
    ("package-lock.json", ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"]),
    ("pnpm-lock.yaml", ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts", "--prefer-offline"]),
    ("yarn.lock", ["yarn", "install", "--frozen-lockfile", "--ignore-scripts", "--prefer-offline"]),
    ("bun.lock", ["bun", "install", "--frozen-lockfile", "--ignore-scripts"]),
)


def js_install(project: str) -> list[str] | None:
    """The script-free, frozen install for the lockfile in `project`; None without one (knip then runs unlinked)."""
    for lock, cmd in JS_LOCKS:
        if os.path.isfile(os.path.join(project, lock)):
            return cmd
    return None


# --- SARIF and verdict -------------------------------------------------------------------------------------------


def sarif(tool: str, findings: list[dict], level: str, root: str = ".") -> dict:
    results = [
        {
            "ruleId": f["rule"],
            "level": level,
            "message": {"text": f["message"]},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": gha.from_root(f["file"], root)},
                        "region": {"startLine": f["line"]},
                    }
                }
            ],
        }
        for f in findings
    ]
    driver = {"name": tool, "rules": [{"id": r} for r in sorted({x["ruleId"] for x in results})]}
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": results}],
    }


def verdict(results: dict[str, dict]) -> tuple[str, list[str]]:
    """An error fails only an enforced check; a finding fails only an enforced check that may fail."""
    enforced = {n: r for n, r in results.items() if not r["report_only"]}
    errors = [n for n, r in enforced.items() if r["status"] == "error"]
    failed = errors + [n for n, r in enforced.items() if r["status"] == "ran" and r["count"]]
    if errors:
        return "error", failed
    if failed:
        return "fail", failed
    return ("pass" if any(r["status"] == "ran" for r in results.values()) else "empty"), failed


# --- run ---------------------------------------------------------------------------------------------------------


def config_from_env() -> dict:
    event = gha.env("CIWF_EVENT")
    checks = parse_names(gha.env("CIWF_CHECKS", "all"), "checks")
    enforce = parse_names(gha.env("CIWF_ENFORCE", ""), "enforce")
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    try:
        confidence = int(gha.env("CIWF_VULTURE_CONFIDENCE", "100"))
        min_tokens = int(gha.env("CIWF_JSCPD_MIN_TOKENS", "50"))
        cogc = int(gha.env("CIWF_LIZARD_COGC", "15"))
    except ValueError as exc:
        raise CiwfError(f"vulture-min-confidence, jscpd-min-tokens and lizard-cogc must be integers: {exc}") from exc
    if not 0 <= confidence <= 100:
        raise CiwfError("vulture-min-confidence must be between 0 and 100")
    return {
        "root": root,
        "languages": gha.env("CIWF_LANGUAGES", "auto"),
        "excludes": languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")),
        "mode_input": gha.env("CIWF_MODE", "auto"),
        "checks": checks,
        "enforce": enforce,
        "dry_run": gha.env_bool("CIWF_DRY_RUN", False),
        "sarif": gha.env_bool("CIWF_SARIF", False) and event not in ("pull_request", "pull_request_target"),
        "sarif_dir": gha.env("CIWF_SARIF_DIR") or os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-sarif"),
        "work": os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-hygiene"),
        "event": event,
        "fork": gha.env_bool("CIWF_FORK", False),
        "merge_group_base": gha.env("CIWF_MERGE_GROUP_BASE"),
        "pr_base": gha.env("CIWF_PR_BASE"),
        "vulture_paths": gha.env("CIWF_VULTURE_PATHS", "src"),
        "vulture_whitelist": gha.env("CIWF_VULTURE_WHITELIST"),
        "vulture_confidence": confidence,
        "jscpd_min_tokens": min_tokens,
        "lizard_cogc": cogc,
    }


def run_checks() -> int:
    cfg = config_from_env()
    with open(os.path.join(cfg["work"], "plan.json"), encoding="utf-8") as f:
        p = json.load(f)
    files = languages.list_files(cfg["root"], cfg["excludes"])
    hy = Hygiene(cfg, p, files)
    results: dict[str, dict] = {}
    for name in CHECKS:
        entry = p["checks"][name]
        if not entry["run"]:
            results[name] = result(reason=entry["reason"])
        else:
            results[name] = getattr(hy, name)()
        enforced = name in cfg["enforce"] and name not in NEVER_FAIL
        results[name]["report_only"] = not enforced
        if name in NEVER_FAIL and name in cfg["enforce"]:
            gha.annotate("notice", f"enforce: {name} always reports and never fails; ignored")
    for name, found in hy.findings.items():
        level = "warning" if results[name]["report_only"] else "error"
        for f in found[:MAX_ANNOTATIONS]:
            gha.annotate(level, f"{f['rule']}: {f['message']}", file=gha.from_root(f["file"], cfg["root"]), line=f["line"])
    for name, r in results.items():
        if r["status"] == "error":
            gha.annotate("warning" if r["report_only"] else "error", f"{name}: {r['reason']}")
    outcome, failed = verdict(results)
    saved: list[str] = []
    if cfg["sarif"]:
        os.makedirs(cfg["sarif_dir"], exist_ok=True)
        for name, found in hy.findings.items():
            path = os.path.join(cfg["sarif_dir"], f"hygiene-{name}-{slug(cfg['root'])}.sarif")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(sarif(name, found, "warning" if results[name]["report_only"] else "error", cfg["root"]), f)
            saved.append(path)
    gha.write_outputs(
        {
            "verdict": outcome,
            "findings": str(sum(r["count"] for r in results.values())),
            "failed": ",".join(failed),
            "languages": json.dumps(p["languages"], separators=(",", ":")),
            "mode": p["mode"],
            "mode-reason": p["why"],
            "results": json.dumps(results, separators=(",", ":")),
            "sarif": str(bool(saved)).lower(),
        }
    )
    lines = [f"### hygiene: {outcome}", "", f"Root: `{cfg['root']}`. Mode: {p['mode']} ({p['why']}). Languages: `{json.dumps(p['languages'])}`.", "",
             "| Check | Status | Findings | Note |", "|---|---|---|---|"]  # fmt: skip
    for n, r in results.items():
        note = r["reason"] + ("" if not r["report_only"] else " (report-only)" if r["status"] == "ran" else "")
        lines.append(f"| {n} | {r['status']} | {r['count'] if r['status'] == 'ran' else ''} | {note.strip()} |")
    rows = [(n, f) for n, found in hy.findings.items() for f in found]
    if rows:
        lines += ["", "| Check | Where | Finding |", "|---|---|---|"]
        lines += [
            f"| {n} | `{gha.from_root(f['file'], cfg['root'])}:{f['line']}` | {f['message'].replace('|', '/')} |"
            for n, f in rows[:MAX_SUMMARY_ROWS]
        ]
        if len(rows) > MAX_SUMMARY_ROWS:
            lines.append(f"| | | {len(rows) - MAX_SUMMARY_ROWS} more in the job log |")
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    if outcome in ("fail", "error"):
        gha.annotate("warning" if cfg["dry_run"] else "error", f"hygiene verdict {outcome}: {', '.join(failed)}")
        return 0 if cfg["dry_run"] else 1
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "plan":
        return run_plan()
    if cmd == "run":
        return run_checks()
    raise CiwfError("usage: python -m ciwf.hygiene plan|run")


if __name__ == "__main__":
    gha.run_main(main)
