"""Dead code, unused dependencies, duplication and complexity: hygiene.yml, lint.yml's `hygiene` and the local tasks.

    python -m ciwf.hygiene plan      # resolve languages and mode, decide which checks run, write the install flags
    python -m ciwf.hygiene run       # run the planned checks, write the verdict and the SARIF
    python -m ciwf.hygiene local ... # plan and run in one go, outside Actions (taskfiles/hygiene.yml)
    python -m ciwf.hygiene baseline  # write or ratchet .ciwf/complexity-baseline.json

The composite actions/hygiene runs plan and run for both workflows (docs/hygiene.md). Checks, by the language
that selects them:

- shear (rust): cargo-shear, unused dependencies, at each top-most Cargo.toml;
- vulture (python): dead code at the confidence you set (100 by default), over `src`;
- deptry (python): unused, missing and transitive dependencies, in the project's synced uv environment;
- knip (js): unused files, exports and dependencies, on trusted runs;
- deadcode (go): unreachable functions, on trusted runs in full mode;
- jscpd (every language): duplication, never failing;
- complexity (every language): cognitive complexity, one tool per language (ciwf.complexity).

Every check reports ran | empty | skipped | error with a count. A finding fails the verdict only for a
check named in `enforce`; the rest only report. The self-hosted tools that execute the repository's own
code (knip's config, deadcode's build, deptry's environment sync) are skipped on a pull request from a fork.

A `pr` run has a base: the PR's base, the merge group's base, `origin/<default>` (local diff) or HEAD (staged).
The dead-code checks then fail only on findings the base does not have, and `complexity` only on a function
that is new over the limit or rose. A `full` run counts every dead-code finding, and judges complexity against
the committed baseline.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable

from ciwf import complexity as cx
from ciwf import ecosystems, gha, languages
from ciwf.gha import CiwfError, run, slug

# Two rule sets (docs/hygiene.md#policies). legacy is v3.5's, hygiene.yml's default, so a pin bump changes nothing:
# lizard reports and never fails, a pull request keeps findings in the files it changed, deadcode runs in full mode
# only. ratchet is v3.6's, lint.yml's `hygiene` input and `policy: ratchet`: a pull request and the queue fail on what
# their base lacks, every other event judges complexity against the baseline.
POLICIES = ("legacy", "ratchet")
CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "complexity")
LEGACY_CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "lizard")
# ratchet: v3.5's lizard check is the complexity check, which lizard is one tool of.
ALIASES = {"lizard": "complexity"}
CHECK_LANGUAGE = {"shear": "rust", "vulture": "python", "deptry": "python", "knip": "js", "deadcode": "go"}
USED_LANGUAGES = ("rust", "python", "js", "go")
# jscpd measures the code itself and is noisy by nature: it reports and never fails. So did v3.5's lizard.
NEVER_FAIL = {"legacy": ("jscpd", "lizard"), "ratchet": ("jscpd",)}
# These run the repository's own code: knip loads its config and plugins, deadcode compiles the module,
# deptry needs the synced environment (a build backend runs). A fork's pull request does not get them.
TRUSTED_ONLY = ("deptry", "knip", "deadcode")
# legacy: deadcode reads the whole module, so it waits for a full run.
FULL_ONLY = ("deadcode",)
# ratchet: a pr run fails these only on findings its base does not have. They read the whole project, because
# deleting the last caller in one file makes a function in another file dead.
BASE_DIFFED = ("shear", "vulture", "deptry", "knip", "deadcode")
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
# Generated code and build output: not worth reporting duplicates in, nor measuring. presets/jscpd/.jscpd.json
# holds the same list.
JSCPD_IGNORE = cx.GENERATED_GLOBS
# The ci-workflows checkout these scripts run from (scripts/ciwf/../..). hygiene.yml and lint.yml put it in the
# caller's workspace as .ci-workflows, because a local `uses: ./.ci-workflows/actions/hygiene` needs a workspace path.
# It is the helper, not the caller's code: every analyzer leaves it out (helper_dir).
HELPER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# legacy lizard: v3.5's excludes.
LIZARD_EXCLUDE = ("*/node_modules/*", "*/vendor/*", "*/target/*", "*/dist/*", "*/.venv/*", "*_pb2.py", "*.pb.go", "*.min.js")
# GitHub shows 10 annotations of each level per step; the summary holds the full list.
MAX_ANNOTATIONS = 10
MAX_SUMMARY_ROWS = 2000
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


def minimatch_escape(path: str) -> str:
    """A file name as a minimatch pattern that matches that file only."""
    return re.sub(r"([\\*?\[\](){}!])", r"\\\1", path)


def helper_dir(root: str) -> str:
    """The helper checkout, relative to the working directory, when it lies strictly inside `root`; else ''. A run
    from ci-workflows' own tree (the helper is the root) or an installed tool (outside it) excludes nothing."""
    helper, top = os.path.realpath(HELPER_DIR), os.path.realpath(root)
    if helper == top or os.path.commonpath([helper, top]) != top:
        return ""
    return os.path.relpath(helper, os.path.realpath(os.getcwd())).replace(os.sep, "/")


def checks_of(policy: str) -> tuple[str, ...]:
    return LEGACY_CHECKS if policy == "legacy" else CHECKS


def parse_policy(text: str) -> str:
    if text not in POLICIES:
        raise CiwfError(f"policy must be one of {', '.join(POLICIES)}, not '{text}'")
    return text


def parse_names(text: str, what: str, policy: str = "ratchet") -> set[str]:
    """`all` or a space or comma separated list of check names. Under ratchet, `lizard` names the complexity check.
    `enforce` also takes `none`, the empty set: a spelling for warn-only where an empty value means a default (the
    Taskfile's HYGIENE_ENFORCE). It cannot be mixed with names."""
    known = checks_of(policy)
    names = [ALIASES.get(n, n) if policy == "ratchet" else n for n in words(text)]
    if names == ["all"]:
        return set(known)
    if what == "enforce" and "none" in names:
        if names != ["none"]:
            raise CiwfError("enforce: `none` means no check fails, so it cannot be combined with other names")
        return set()
    unknown = sorted(set(names) - set(known))
    if unknown:
        raise CiwfError(f"{what}: unknown check '{unknown[0]}'. Known: all, {', '.join(known)}")
    return set(names)


def resolve_mode(mode: str, event: str, release_pr: bool = False, policy: str = "ratchet") -> str:
    """auto: pr on pull_request and merge_group, full on everything else. ratchet also gives a release PR the full
    rules: it certifies the release, so it gets the whole check."""
    if mode not in MODES:
        raise CiwfError(f"mode must be one of {', '.join(MODES)}, not '{mode}'")
    if mode == "auto":
        whole = release_pr and policy == "ratchet"
        return "pr" if event in ("pull_request", "merge_group", "local", "staged") and not whole else "full"
    return mode


# --- git ---------------------------------------------------------------------------------------------------------

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def name_status_pairs(out: str) -> list[tuple[str, str]]:
    """`git diff -z --name-status` as (old path, new path); one side is '' for an added or deleted file."""
    tokens = out.split("\0")
    pairs, i = [], 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i][:1]
        if status in ("R", "C"):
            pairs.append((tokens[i + 1], tokens[i + 2]))
            i += 3
            continue
        path = tokens[i + 1]
        pairs.append(("" if status == "A" else path, "" if status == "D" else path))
        i += 2
    return pairs


def parse_name_status(out: str) -> list[str]:
    """Every path the diff names, both sides of a rename."""
    return [p for old, new in name_status_pairs(out) for p in dict.fromkeys((old, new)) if p]


def git_ok(*args: str) -> bool:
    return subprocess.run(["git", *args], capture_output=True, check=False).returncode == 0


def _commit(rev: str) -> bool:
    return bool(rev) and git_ok("rev-parse", "--verify", "-q", f"{rev}^{{commit}}")


def _diff(base: str, *head: str) -> dict:
    out = (
        gha.git("diff", "-z", "--name-status", "-M", *head, base)
        if head == ("--cached",)
        else gha.git("diff", "-z", "--name-status", "-M", base, *head)
    )
    pairs = name_status_pairs(out)
    return {
        "base": base,
        "changed": parse_name_status(out),
        "renames": {old: new for old, new in pairs if old and new and old != new},
    }


def diff_of(event: str, merge_group_base: str = "", pr_base: str = "", local_base: str = "") -> dict | None:
    """The base commit, the repository-relative files changed since it, and the renames (base path -> head path).
    None when there is no diff to take.

    - pull_request: HEAD^1..HEAD of the test merge commit; `pr_base` is set on an exact-head checkout, whose HEAD is
      the PR head, so the base is the merge base with it.
    - merge_group: `merge_group_base`..HEAD, the queue base (ciwf.changed_base), never the payload's base_sha.
    - local: the merge base of `local_base` (origin/<default>) with the working tree, untracked files included.
    - staged: HEAD (the empty tree before the first commit) against the index."""
    if event == "pull_request" and pr_base:
        if not _commit(pr_base):
            return None
        return _diff(gha.git("merge-base", pr_base, "HEAD").strip(), "HEAD")
    if event == "pull_request" and _commit("HEAD^2"):
        return _diff(gha.git("rev-parse", "HEAD^1").strip(), "HEAD")
    if event == "merge_group" and _commit(merge_group_base):
        return _diff(merge_group_base, "HEAD")
    if event == "local" and _commit(local_base):
        d = _diff(gha.git("merge-base", local_base, "HEAD").strip())
        untracked = [p for p in gha.git("ls-files", "-z", "--others", "--exclude-standard").split("\0") if p]
        d["changed"] += [p for p in untracked if p not in d["changed"]]
        return d
    if event == "staged":
        return _diff("HEAD" if _commit("HEAD") else EMPTY_TREE, "--cached")
    return None


def changed_paths(event: str, merge_group_base: str = "", pr_base: str = "") -> list[str] | None:
    """Repository-relative files a pull request or merge group changes; None when there is no diff to take."""
    d = diff_of(event, merge_group_base, pr_base)
    return d["changed"] if d else None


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
        "deadcode": touches(changed, ("go.mod", "go.sum"), (".go",)),
        "jscpd": touches(changed, (), SOURCE_EXT),
        "lizard": touches(changed, (), SOURCE_EXT),
        "complexity": any(cx.measurable(p) for p in changed),
    }.get(check, True)
    return "" if hit else "no file it reads changed"


def plan(cfg: dict, resolved: list[str], changed: list[str] | None, has_source: bool = False) -> dict:
    """Which checks run, and why the others do not. jscpd and complexity (lizard) read any source file, so they need no
    language."""
    policy = cfg.get("policy", "ratchet")
    full = cfg["mode"] == "full" or changed is None
    if changed is not None:
        why = f"diff of {len(changed)} file(s)"
    else:
        why = "full scan" if cfg["mode"] == "full" else "full scan: no pull request or merge group diff"
    checks = {}
    for name in checks_of(policy):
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
        elif name in FULL_ONLY and not full and policy == "legacy":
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


# Files that pick a complexity tool or set its rules, root-relative. A staged run reads them from the index.
TOOL_CONFIGS = (*cx.BIOME_CONFIGS, *cx.GOLANGCI_CONFIGS, "package.json", "pyproject.toml", "ruff.toml")


def config_error(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, CiwfError) else f"unreadable tool config: {type(exc).__name__}: {exc}"


def index_configs(root: str, dest: str) -> str:
    """Write the index's version of each TOOL_CONFIGS file, and of the local files a Biome config there extends,
    under `dest` (HEAD's when the index lacks one); the directory that stands for `root`. An unstaged config edit
    then cannot change a staged verdict."""
    shutil.rmtree(dest, ignore_errors=True)
    cwd = os.path.abspath(join(dest, root))
    os.makedirs(cwd, exist_ok=True)
    seen: set[str] = set()
    biome_side: set[str] = set(cx.BIOME_CONFIGS)  # the Biome configs and what they extend: the files whose `extends` counts
    todo = list(TOOL_CONFIGS)
    for _ in range(4):  # the configs, then up to three levels of `extends`, as biome_level follows
        todo = [t for t in dict.fromkeys(todo) if t not in seen and not t.startswith("../")]
        if not todo:
            break
        seen.update(todo)
        repo = [gha.from_root(t, root) for t in todo]
        got = set(cx.materialize("", repo, dest))
        if missing := [r for r in repo if r not in got] if _commit("HEAD") else []:
            got |= set(cx.materialize("HEAD", missing, dest))
        nxt: list[str] = []
        for t in todo:
            path = os.path.join(cwd, t)
            if gha.from_root(t, root) not in got or t not in biome_side:
                continue
            try:
                extends = cx.biome_extends(cx.load_biome(path), path)
            except CiwfError:
                continue  # select_tools reports it
            nxt += [os.path.normpath(os.path.join(os.path.dirname(t), e)).replace(os.sep, "/") for e in extends]
        biome_side.update(nxt)
        todo = nxt
    return cwd


def run_plan() -> int:
    cfg = config_from_env()
    p, outputs = make_plan(cfg)
    gha.write_outputs(outputs)
    lines = [f"hygiene plan: {p['why']}; languages {outputs['languages']}"]
    lines += [f"  {n}: {'run' if c['run'] else 'skip (' + c['reason'] + ')'}" for n, c in p["checks"].items()]
    print("\n".join(lines))
    return 0


def make_plan(cfg: dict, files: list[str] | None = None) -> tuple[dict, dict[str, str]]:
    """The plan, written to <work>/plan.json, and the step outputs that pick the installs. A local run passes the
    `files` it lists once for the plan and the checks."""
    root = cfg["root"]
    files = languages.list_files(root, cfg["excludes"]) if files is None else files
    found = languages.detect(files)
    res = languages.resolve(languages.parse(cfg["languages"]), found, USED_LANGUAGES)
    for n in res.notices:
        gha.annotate("notice", n)
    empty = sorted(name for name in res.forced if not found.get(name))
    # A language forced in, whose every file the exclude-paths leave out, is excluded from hygiene, not absent.
    excluded_langs: list[str] = []
    if empty and cfg["excludes"]:
        unfiltered = languages.detect(languages.list_files(root, []))
        excluded_langs = [name for name in empty if unfiltered.get(name)]
        for name in excluded_langs:
            gha.annotate(
                "notice", f"languages: forced {name} has no file left after exclude-paths; its hygiene checks are skipped"
            )
        res = dataclasses.replace(res, languages=[n for n in res.languages if n not in excluded_langs])
        empty = [name for name in empty if name not in excluded_langs]
    if empty:
        raise CiwfError(f"languages: forced {', '.join(empty)} but no matching files under '{root}'")
    policy = cfg["policy"]
    ratchet = policy == "ratchet"
    mode = resolve_mode(cfg["mode_input"], cfg["event"], cfg["release_pr"], policy)
    diff = diff_of(cfg["event"], cfg["merge_group_base"], cfg["pr_base"], cfg["local_base"]) if mode == "pr" else None
    changed = None
    if diff is not None:  # root-relative, and only what lies under the root
        changed = [
            c for p in diff["changed"]
            if (c := gha.to_root(p, root)) is not None and not languages.is_excluded(p, cfg["excludes"])
        ]  # fmt: skip
    has_source = any(f.endswith(SOURCE_EXT) or (ratchet and cx.measurable(f)) for f in files)
    p = plan({**cfg, "mode": mode}, res.languages, changed, has_source)
    for name, entry in p["checks"].items():
        if CHECK_LANGUAGE.get(name) in excluded_langs and not entry["run"] and entry["reason"].endswith("not selected"):
            entry["reason"] = f"{CHECK_LANGUAGE[name]}: every file is excluded by exclude-paths"
    p["policy"] = policy
    # legacy keeps v3.5's rules: no base to compare with, findings narrowed to the changed files.
    p["base"] = diff["base"] if ratchet and diff is not None and p["mode"] == "pr" else None
    p["renames"] = {
        o: n for old, new in (diff or {}).get("renames", {}).items()
        if (o := gha.to_root(old, root)) is not None and (n := gha.to_root(new, root)) is not None
    } if ratchet else {}  # fmt: skip
    # Staged: the index holds the commit, so the checks measure its blobs, not the working tree, and read the
    # tool configs from it too (work/index, where the staged sources are written beside them).
    p["index"] = cfg["event"] == "staged" and p["base"] is not None
    p["config_root"] = root
    # A tool's config is read only when its check runs. Any failure to read one is that check's error, never the
    # plan's: a warn-only caller must not fail on it.
    measured: dict[str, list[str]] = {}
    if ratchet and p["checks"]["complexity"]["run"]:
        try:
            if p["index"]:
                p["config_root"] = index_configs(root, os.path.join(cfg["work"], "index"))
            p["complexity_tools"] = cx.select_tools(p["config_root"], res.languages)
            measured = cx.measured(changed if changed is not None else files, p["complexity_tools"])
        except Exception as exc:  # noqa: BLE001 - any config problem, typed or not, is the check's error
            p["complexity_error"] = config_error(exc)
    os.makedirs(cfg["work"], exist_ok=True)
    with open(os.path.join(cfg["work"], "plan.json"), "w", encoding="utf-8") as f:
        json.dump(p, f)
    on = {name: p["checks"][name]["run"] for name in checks_of(policy)}
    if not ratchet:
        measured = {"lizard": []} if on["lizard"] else {}
    outputs = {
        "languages": res.to_json(),
        "mode": p["mode"],
        "mode-reason": p["why"],
        **{f"run-{name}": str(v).lower() for name, v in on.items()},
        "node": str(on["knip"] or on["jscpd"]).lower(),
        "go": str(on["deadcode"] or "gocognit" in measured).lower(),
        **{f"install-{tool}": str(tool in measured).lower() for tool in ("complexipy", "lizard", "biome")},
    }
    return p, outputs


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
    """exclude-paths are repository-relative globs; findings are relative to the root. A finding that names a second
    file (a jscpd clone's other side, `also`) is dropped when either file is excluded."""

    def excluded(path: str) -> bool:
        return languages.is_excluded(gha.from_root(path, root), excludes)

    return [f for f in findings if not excluded(f["file"]) and not (f.get("also") and excluded(f["also"]))]


# The files vulture and cargo-shear read: on the base they get these alone, not a worktree. The other base-diffed
# checks build or install the project, so they get a worktree of the base.
BASE_READS: dict[str, Callable[[str], bool]] = {
    "vulture": lambda p: p.endswith((".py", ".pyi")) or os.path.basename(p) == "pyproject.toml",
    "shear": lambda p: (
        p.endswith((".rs", ".cargo/config.toml"))
        or os.path.basename(p) in ("Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml")
    ),
}


# --- the checks --------------------------------------------------------------------------------------------------


class Hygiene:
    def __init__(self, cfg: dict, plan_: dict, files: list[str]):
        self.cfg, self.plan, self.files = cfg, plan_, files
        self.root, self.work = cfg["root"], cfg["work"]
        self.changed = plan_["changed"]
        # A pr run's base commit, and the renames since it (root-relative base path -> head path).
        self.base: str | None = plan_.get("base")
        self.renames: dict[str, str] = plan_.get("renames") or {}
        # legacy: v3.5's scope, vulture and knip findings narrowed to the changed files (docs/hygiene.md#policies).
        self.narrow_dead_code = plan_.get("policy", cfg.get("policy", "ratchet")) == "legacy"
        # A staged run measures the index blobs of the changed files (written under work/index), not the working tree.
        self.index: bool = bool(plan_.get("index"))
        # Where the complexity tools' configs are read: the root, or in a staged run the index's copy (work/index).
        self.config_root: str = plan_.get("config_root") or self.root
        os.makedirs(self.work, exist_ok=True)
        self.findings: dict[str, list[dict]] = {}
        # Findings that pass with a warning: the base has them too, or (complexity) the base or the baseline allows them.
        self.legacy: dict[str, list[dict]] = {}
        self.prune: list[dict] = []  # stale complexity baseline entries
        self.long: list[dict] = []  # functions over 80 lines or 5 parameters: report-only
        self.coverage: dict[str, str] = {}  # language -> the complexity tool that measured it
        self.measured_funcs: list[dict] = []  # every function the complexity tools measured at the head
        self._tree: str | None = None

    def close(self) -> None:
        if self._tree:
            subprocess.run(["git", "worktree", "remove", "--force", self._tree], capture_output=True, check=False)
            self._tree = None

    def base_tree(self) -> str:
        """A worktree of the base commit, made once per run."""
        if self._tree is None:
            tree = os.path.join(self.work, "base-tree")
            subprocess.run(["git", "worktree", "remove", "--force", tree], capture_output=True, check=False)
            shutil.rmtree(tree, ignore_errors=True)
            gha.git("worktree", "add", "--detach", "--force", tree, str(self.base))
            self._tree = tree
        return self._tree

    def base_copy(self, name: str) -> tuple[str, list[str]]:
        """The base's files that check `name` reads (BASE_READS), written out by one `git cat-file`: a directory and
        its root-relative files. Cheaper than a worktree, which costs seconds on a large repository."""
        tree = os.path.join(self.work, f"base-{name}")
        shutil.rmtree(tree, ignore_errors=True)
        listed = gha.git("ls-tree", "-r", "-z", "--full-tree", "--name-only", str(self.base)).split("\0")
        present = cx.materialize(str(self.base), [p for p in listed if p and BASE_READS[name](p)], tree)
        files = [
            r for p in present
            if (r := gha.to_root(p, self.root)) is not None
            and not ecosystems.is_vendored(r)
            and not languages.is_excluded(p, self.cfg["excludes"])
        ]  # fmt: skip
        return tree, files

    def on_base(self, name: str) -> tuple[dict, list[dict]]:
        """Run check `name` on the base commit: its result and its findings, paths root-relative at the base. The base
        lists the same projects as the head: the caller's exclude-paths leave out the same manifests. The checks still
        read every file, so a reference in an excluded file counts on both sides."""
        if name in BASE_READS:
            tree, files = self.base_copy(name)
        else:
            tree = self.base_tree()
            files = languages.list_files(self.root, self.cfg["excludes"], cwd=tree)
        inverse = {new: old for old, new in self.renames.items()}
        changed = None if self.changed is None else [inverse.get(p, p) for p in self.changed]
        cfg = {**self.cfg, "root": join(tree, self.root), "work": os.path.join(self.work, "base"), "excludes": []}
        if self.cfg.get("vulture_whitelist"):
            # The head's whitelist file filters both sides: a pull request that adds it has none at the base.
            cfg["vulture_whitelist"] = os.path.abspath(self.at_root(self.cfg["vulture_whitelist"]))
        hy = Hygiene(cfg, {"changed": changed}, files)
        r = getattr(hy, name)()
        return r, hy.findings.get(name, [])

    def against_base(self, name: str, found: list[dict]) -> list[dict]:
        """A pr run keeps the findings its base does not have; the others are legacy, reported as warnings. A finding
        is its rule, file (followed through a rename) and message: a shifted line is the same finding."""
        if self.base is None or not found or name not in BASE_DIFFED:
            return found
        r, base_found = self.on_base(name)
        if r["status"] == "error":
            raise CiwfError(f"on the base {self.base[:12]}: {r['reason']}")
        left: dict[tuple, int] = {}
        for f in base_found:
            k = (f["rule"], self.renames.get(f["file"], f["file"]), f["message"])
            left[k] = left.get(k, 0) + 1
        new, old = [], []
        for f in found:
            k = (f["rule"], f["file"], f["message"])
            if left.get(k):
                left[k] -= 1
                old.append(f)
            else:
                new.append(f)
        self.legacy[name] = old
        return new

    def at(self, d: str) -> str:
        return gha.from_root(d, self.root) if d != "." else self.root

    def root_rel(self, d: str, path: str) -> str:
        """A path a tool reports when run in project directory `d` -> relative to the root."""
        return join(d, path) if d != "." else join(path)

    def helper_from(self, cwd: str) -> str:
        """The helper checkout relative to `cwd` when it lies under it, else ''."""
        helper = self.cfg.get("helper") or ""
        rel = os.path.relpath(helper, cwd).replace(os.sep, "/") if helper else ""
        return "" if not rel or rel == ".." or rel.startswith("../") else rel

    def at_root(self, path: str) -> str:
        return gha.from_root(path, self.root)

    def user_excludes(self) -> list[str]:
        """The caller's exclude-paths (repository-relative globs): cfg["excludes"] without the helper checkout, which
        has its own flags (helper_from)."""
        helper = self.cfg.get("helper")
        return [g for g in self.cfg["excludes"] if not (helper and g == f"{helper}/**")]

    def excluded_files(self) -> list[str]:
        """The root-relative files the caller's exclude-paths select, by the one matcher (is_excluded), untracked ones
        included. A tool that takes its own ignore list gets these paths, so it cannot read a glob in another dialect."""
        user = self.user_excludes()
        if not user:
            return []
        # What jscpd visits: tracked files, and untracked ones that git does not ignore.
        listed = gha.git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", self.root)
        files = sorted({p for p in listed.split("\0") if p})
        return [r for p in files if languages.is_excluded(p, user) and (r := gha.to_root(p, self.root)) is not None]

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
        """Drop the excluded paths and count. `narrow` keeps a pull request's files only (jscpd). A pr run of a dead-code
        check keeps only what its base does not have."""
        kept = drop_excluded(found, self.cfg["excludes"], self.root)
        if narrow:
            kept = keep_changed(kept, self.changed)
        try:
            kept = self.against_base(name, kept)
        except (CiwfError, subprocess.CalledProcessError) as exc:
            return result("error", reason=str(exc))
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
        listed = whitelist if os.path.isabs(whitelist) else self.at_root(whitelist)  # the base run is given an absolute path
        if whitelist and not os.path.isfile(listed):
            return result("error", reason=f"vulture-whitelist '{whitelist}' is not a file under root")
        found: list[dict] = []
        ran = 0
        for d in dirs:
            targets = [p for p in paths if os.path.exists(os.path.join(self.at(d), p))]
            if not targets:
                continue
            ran += 1
            cmd = [*cx.uvx("vulture", "VULTURE_VERSION"), "--min-confidence", str(self.cfg["vulture_confidence"])]
            # The caller's exclude-paths do not narrow vulture: an excluded file may be the only caller of a kept
            # one, so they only drop findings (done). Only the helper checkout is left out, as in v3.6.0: vulture
            # matches --exclude globs against absolute paths, and the flag replaces the project's
            # `[tool.vulture] exclude` (docs/hygiene.md). Every option comes before the paths and the whitelist.
            if helper := self.helper_from(self.at(d)):
                cmd += ["--exclude", os.path.join(os.path.abspath(os.path.join(self.at(d), helper)), "*")]
            cmd += targets
            if whitelist:
                # An absolute path goes as is: a relative one between `at(d)` and it can climb a different tree than
                # vulture's own cwd does, when the work directory is behind a symlink (/tmp on macOS).
                cmd.append(listed if os.path.isabs(whitelist) else os.path.relpath(listed, self.at(d)))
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
        return self.done("vulture", found, narrow=self.narrow_dead_code)

    # deptry

    def deptry(self) -> dict:
        found: list[dict] = []
        ran = 0
        version = cx.pin("DEPTRY_VERSION")
        newer = cx.pin("UV_EXCLUDE_NEWER")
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
            if helper := self.helper_from(self.at(d)):
                cmd += ["--extend-exclude", f"(^|/){re.escape(helper)}(/|$)"]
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
                parsed = parse_knip(out, lambda p, d=d: self.root_rel(d, p))
                found += keep_changed(parsed, self.changed) if self.narrow_dead_code else parsed
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return result("error", reason=f"unreadable knip output in {d}: {exc}")
        if not ran:
            return result("empty", reason="no package.json")
        return self.done("knip", found)

    # deadcode

    def deadcode(self) -> dict:
        found: list[dict] = []
        ran = 0
        version = cx.pin("DEADCODE_VERSION")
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
        helper = [f"{h}/**"] if (h := self.helper_from(self.root)) else []
        # The caller's exclude-paths go to jscpd as the files the one matcher selects, not as globs: jscpd's globs are
        # minimatch, where `*` stops at a `/`. A path list can be long, so it goes in a config file, not the command.
        # `./` anchors the pattern to the scan root: a bare `x.py` is a basename pattern that also matches `sub/x.py`.
        excluded = [f"./{minimatch_escape(f)}" for f in self.excluded_files()]
        extra = [*helper, *excluded]
        if os.path.isfile(config):
            # --ignore replaces the config's list, so it carries that list too; an unreadable config keeps its own,
            # and done() drops the excluded findings.
            own = jscpd_config_ignore(config)
            if own is not None and excluded:
                cmd += ["--config", self.jscpd_config([*own, *extra], config)]
            else:
                cmd += ["--config", ".jscpd.json"]
                cmd += ["--ignore", ",".join([*own, *extra])] if extra and own is not None else []
        else:
            cmd += ["--min-tokens", str(self.cfg["jscpd_min_tokens"])]
            if excluded:
                cmd += ["--config", self.jscpd_config([*JSCPD_IGNORE, *extra])]
            else:
                cmd += ["--ignore", ",".join([*JSCPD_IGNORE, *extra])]
        rc = run([*cmd, "."], cwd=self.root)
        if rc != 0:
            return result("error", reason=f"jscpd exited {rc}")
        try:
            found = parse_jscpd(os.path.join(out, "jscpd-report.json"), lambda p: self.root_rel(".", p))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return result("error", reason=f"unreadable jscpd output: {exc}")
        return self.done("jscpd", found, narrow=True)

    def jscpd_config(self, ignore: list[str], base: str = "") -> str:
        """A jscpd config file under the work directory: `base`'s settings (if any) with this `ignore` list."""
        data = {}
        if base:
            with open(base, encoding="utf-8") as f:
                data = json.load(f)
        path = os.path.abspath(os.path.join(self.work, "jscpd-config.json"))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({**data, "ignore": ignore}, f)
        return path

    # lizard: the legacy policy's complexity check, v3.5's, report-only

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
            *(["-x", os.path.join(self.root, h, "*")] if (h := self.helper_from(self.root)) else []),
            # lizard prints a path as given: `./a/b` under the root `.`, else `root/a/b` (or `a/b` for a changed file)
            *(a for g in self.user_excludes() for f in languages.exclude_forms(g) for a in ("-x", f, "-x", f"./{f}")),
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

    # complexity

    def complexity(self) -> dict:
        """Cognitive complexity, one tool per language. pr: new or worsened against the base's versions of the
        changed files. full: every file, against the baseline."""
        if self.plan.get("complexity_error"):
            return result("error", reason=self.plan["complexity_error"])
        try:
            tools = self.plan.get("complexity_tools") or cx.select_tools(self.config_root, self.plan.get("languages") or [])
        except Exception as exc:  # noqa: BLE001 - as in make_plan: a config problem is this check's error
            return result("error", reason=config_error(exc))
        files = self.changed if self.changed is not None else self.files
        files = [
            p for p in files
            if (self.index or os.path.isfile(self.at_root(p)))
            and not languages.is_excluded(gha.from_root(p, self.root), self.cfg["excludes"])
        ]  # fmt: skip
        by_tool = cx.measured(files, tools)
        if not by_tool:
            return result("empty", reason="no changed source file" if self.changed is not None else "no source file")
        self.coverage = {
            lang: tool for lang, tool in tools.items() if any(cx.language_of(p) == lang for p in by_tool.get(tool, []))
        }
        limit = self.cfg["lizard_cogc"]
        work = os.path.join(self.work, "complexity")
        shutil.rmtree(work, ignore_errors=True)
        try:
            if self.base is not None:
                head, base = self.head_and_base(by_tool, work, limit)
                verdict = cx.judge_diff(head, base, limit, self.renames)
            else:
                head = cx.measure_all(by_tool, self.root, os.path.join(work, "head"), limit)
                verdict = cx.judge_full(head, cx.load_baseline(self.at_root(cx.BASELINE)), limit)
        except (CiwfError, subprocess.CalledProcessError) as exc:
            return result("error", reason=str(exc))
        self.measured_funcs = head
        self.long = cx.report_only(head)
        self.legacy["complexity"] = [complexity_finding(e, limit) for e in verdict["legacy"]]
        self.prune = verdict["prune"]
        return self.done("complexity", [complexity_finding(e, limit) for e in verdict["failing"]])

    def materialized(self, rev: str, by_tool: dict[str, list[str]], dest: str) -> tuple[str, dict[str, list[str]]]:
        """Write `rev`'s blobs of the files (`""`: the index's) under `dest`; the directory that stands for the root,
        and the files of each tool that `rev` has. Biome gets the head's config beside them."""
        present = set(cx.materialize(rev, [gha.from_root(p, self.root) for ps in by_tool.values() for p in ps], dest))
        cwd = os.path.abspath(join(dest, self.root))
        os.makedirs(cwd, exist_ok=True)
        if "biome" in by_tool and os.path.realpath(cwd) != os.path.realpath(self.config_root):
            cx.copy_biome_config(self.config_root, cwd)
        return cwd, {t: [p for p in ps if gha.from_root(p, self.root) in present] for t, ps in by_tool.items()}

    def head_and_base(self, by_tool: dict[str, list[str]], work: str, limit: int) -> tuple[list[dict], list[dict]]:
        """The functions of the measured files at the head and at the base (followed through renames), by the same
        tools. The head is the checkout, or in a staged run the index: its blobs are measured, so an unstaged edit
        neither hides a staged regression nor blocks a clean commit. complexipy and lizard report each path as
        given, so one run reads both sides: a pre-commit run pays one tool start, not two."""
        inverse = {new: old for old, new in self.renames.items()}
        wanted = {tool: [inverse.get(p, p) for p in paths] for tool, paths in by_tool.items()}
        base_cwd, on_base = self.materialized(str(self.base), wanted, os.path.join(work, "base"))
        if self.index:  # beside the index's configs, which the plan wrote to work/index
            head_cwd, on_head = self.materialized("", by_tool, os.path.join(self.work, "index"))
        else:
            head_cwd, on_head = os.path.abspath(self.root), by_tool
        sides = (("base", base_cwd + os.sep), ("head", head_cwd + os.sep))  # the base and index dirs are never the root

        def split(found: list[dict]) -> dict[str, list[dict]]:
            out: dict[str, list[dict]] = {"head": [], "base": []}
            for f in found:
                side, prefix = next(((n, pre) for n, pre in sides if f["file"].startswith(pre)), ("head", ""))
                out[side].append({**f, "file": f["file"][len(prefix) :]})
            return out

        together = {
            t: [os.path.join(head_cwd, p) for p in on_head[t]] + [os.path.join(base_cwd, p) for p in on_base[t]]
            for t in by_tool if t in cx.ECHOES_PATHS
        }  # fmt: skip
        both = split(cx.measure_all(together, head_cwd, os.path.join(work, "run"), limit))
        head, base = both["head"], both["base"]
        for t in (t for t in by_tool if t not in cx.ECHOES_PATHS):
            head += cx.measure_all({t: on_head[t]}, head_cwd, os.path.join(work, "head"), limit, tool_root=self.root)
            base += cx.measure_all({t: on_base[t]}, base_cwd, os.path.join(work, "base-run"), limit, tool_root=self.root)
        return head, base


def complexity_finding(entry: dict, limit: int) -> dict:
    return finding(
        f"complexity/{entry['tool']}",
        entry["file"],
        entry["line"],
        f"{entry['name']} has cognitive complexity {entry['score']} (limit {limit}): {entry['why']}",
    )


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


def jscpd_config_ignore(path: str) -> list[str] | None:
    """The `ignore` list of a .jscpd.json; None when it does not parse or the list is not strings."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    ignore = data.get("ignore", []) if isinstance(data, dict) else None
    return ignore if isinstance(ignore, list) and all(isinstance(g, str) for g in ignore) else None


def parse_lizard(path: str, limit: int, rel) -> list[dict]:
    """legacy: lizard --csv, functions over `limit`. Columns: nloc, ccn, token, param, length, location, file, name,
    long name, start, end, cognitive."""
    out = []
    for f in cx.parse_lizard_csv(path):
        if f["score"] > limit:
            out.append(finding("lizard/cognitive-complexity", rel(f["file"]), f["line"],
                               f"{f['name']} has cognitive complexity {f['score']} (limit {limit})"))  # fmt: skip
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
    # hygiene.yml's default; lint.yml and the local tasks set ratchet.
    policy = parse_policy(gha.env("CIWF_POLICY") or "legacy")
    checks = parse_names(gha.env("CIWF_CHECKS", "all"), "checks", policy)
    enforce = parse_names(gha.env("CIWF_ENFORCE", ""), "enforce", policy)
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    helper = helper_dir(root)
    excludes = languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", ""))
    languages.check_excludes(excludes)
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
        "excludes": [*excludes, *([f"{helper}/**"] if helper else [])],
        "helper": helper,
        "mode_input": gha.env("CIWF_MODE", "auto"),
        "policy": policy,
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
        "release_pr": gha.env_bool("CIWF_RELEASE_PR", False),
        "local_base": gha.env("CIWF_LOCAL_BASE"),
        "vulture_paths": gha.env("CIWF_VULTURE_PATHS", "src"),
        "vulture_whitelist": gha.env("CIWF_VULTURE_WHITELIST"),
        "vulture_confidence": confidence,
        "jscpd_min_tokens": min_tokens,
        "lizard_cogc": cogc,
    }


def execute(cfg: dict, p: dict, files: list[str] | None = None) -> tuple[dict[str, dict], Hygiene]:
    """Run the planned checks; the results and the Hygiene that holds the findings."""
    files = languages.list_files(cfg["root"], cfg["excludes"]) if files is None else files
    hy = Hygiene(cfg, p, files)
    results: dict[str, dict] = {}
    never = NEVER_FAIL[cfg["policy"]]
    try:
        for name in checks_of(cfg["policy"]):
            entry = p["checks"][name]
            results[name] = getattr(hy, name)() if entry["run"] else result(reason=entry["reason"])
            results[name]["report_only"] = not (name in cfg["enforce"] and name not in never)
            if name in never and name in cfg["enforce"]:
                gha.annotate("notice", f"enforce: {name} always reports and never fails; ignored")
    finally:
        hy.close()
    return results, hy


def annotate_all(cfg: dict, results: dict[str, dict], hy: Hygiene) -> None:
    """The first MAX_ANNOTATIONS of each level (GitHub shows no more per step); the summary lists every one."""
    errors: list[tuple] = []
    warnings: list[tuple] = []
    for name, found in hy.findings.items():
        for f in found:
            (warnings if results[name]["report_only"] else errors).append((f"{f['rule']}: {f['message']}", f))
    for name, r in results.items():
        if r["status"] == "error":
            (warnings if r["report_only"] else errors).append((f"{name}: {r['reason']}", None))
    for name, found in hy.legacy.items():
        warnings += [(f"{f['rule']}: passes, but {f['message']}", f) for f in found]
    warnings += [(f"complexity baseline: prune {e['key']} ({e['why']})", None) for e in hy.prune]
    for level, items in (("error", errors), ("warning", warnings)):
        for msg, f in items[:MAX_ANNOTATIONS]:
            where = {"file": gha.from_root(f["file"], cfg["root"]), "line": f["line"]} if f else {}
            gha.annotate(level, msg, **where)
        if len(items) > MAX_ANNOTATIONS:
            gha.annotate(level, f"hygiene: {len(items) - MAX_ANNOTATIONS} more {level}s in the job summary")


def cell(text: str) -> str:
    return str(text).replace("|", "/").replace("\n", " ")


def summary(cfg: dict, p: dict, results: dict[str, dict], hy: Hygiene, outcome: str) -> list[str]:
    root = cfg["root"]
    lines = [f"### hygiene: {outcome}", "",
             f"Root: `{root}`. Mode: {p['mode']} ({p['why']}). Languages: `{json.dumps(p['languages'])}`."]  # fmt: skip
    if hy.coverage:
        covered = ", ".join(f"{lang} by {tool}" for lang, tool in hy.coverage.items())
        lines.append(f"Complexity: {covered}; limit {cfg['lizard_cogc']}.")
    lines += ["", "| Check | Status | Findings | Passing with a warning | Note |", "|---|---|---|---|---|"]
    for n, r in results.items():
        note = r["reason"] + ("" if not r["report_only"] else " (report-only)" if r["status"] == "ran" else "")
        count = r["count"] if r["status"] == "ran" else ""
        lines.append(f"| {n} | {r['status']} | {count} | {len(hy.legacy.get(n, [])) or ''} | {cell(note.strip())} |")

    def table(title: str, rows: list[tuple[str, dict]]) -> None:
        if not rows:
            return
        lines.extend(["", f"**{title}**", "", "| Check | Where | Finding |", "|---|---|---|"])
        lines.extend(
            f"| {n} | `{gha.from_root(f['file'], root)}:{f['line']}` | {cell(f['message'])} |" for n, f in rows[:MAX_SUMMARY_ROWS]
        )
        if len(rows) > MAX_SUMMARY_ROWS:
            lines.append(f"| | | {len(rows) - MAX_SUMMARY_ROWS} more |")

    table("Findings", [(n, f) for n, found in hy.findings.items() for f in found])
    table("Passing with a warning: the base has them too, or the base or the baseline allows the score",
          [(n, f) for n, found in hy.legacy.items() for f in found])  # fmt: skip
    if hy.prune:
        lines += ["", f"**Prune `{cx.BASELINE}`** (`task hygiene:baseline`)", ""]
        lines += [f"- `{cell(e['key'])}`: {cell(e['why'])}" for e in hy.prune[:MAX_SUMMARY_ROWS]]
    if hy.long:
        lines += ["", f"**Report-only: over {cx.LENGTH_LIMIT} lines or {cx.PARAM_LIMIT} parameters**", "",
                  "| Where | Function | Lines | Parameters |", "|---|---|---|---|"]  # fmt: skip
        lines += [f"| `{gha.from_root(f['file'], root)}:{f['line']}` | {cell(f['name'])} | {f['length']} | {f['params']} |"
                  for f in hy.long[:MAX_SUMMARY_ROWS]]  # fmt: skip
    return lines


def finish(cfg: dict, p: dict, results: dict[str, dict], hy: Hygiene, ci: bool = True) -> int:
    """Annotations, the outputs, SARIF and the summary; the exit code."""
    outcome, failed = verdict(results)
    saved: list[str] = []
    if cfg["sarif"]:
        os.makedirs(cfg["sarif_dir"], exist_ok=True)
        for name, found in hy.findings.items():
            path = os.path.join(cfg["sarif_dir"], f"hygiene-{name}-{slug(cfg['root'])}.sarif")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(sarif(name, found, "warning" if results[name]["report_only"] else "error", cfg["root"]), f)
            saved.append(path)
    if ci:
        annotate_all(cfg, results, hy)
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
    lines = summary(cfg, p, results, hy, outcome)
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    if outcome in ("fail", "error"):
        message = f"hygiene verdict {outcome}: {', '.join(failed)}"
        gha.annotate("warning" if cfg["dry_run"] else "error", message) if ci else print(message, file=sys.stderr)
        return 0 if cfg["dry_run"] else 1
    return 0


def run_checks() -> int:
    cfg = config_from_env()
    with open(os.path.join(cfg["work"], "plan.json"), encoding="utf-8") as f:
        p = json.load(f)
    results, hy = execute(cfg, p)
    return finish(cfg, p, results, hy)


# --- local -------------------------------------------------------------------------------------------------------


def default_base() -> str:
    """origin/<default branch>, from origin/HEAD; origin/main when it is not set."""
    try:
        return gha.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip() or "origin/main"
    except subprocess.CalledProcessError:
        return "origin/main"


def local_env(args: argparse.Namespace, work: str) -> dict[str, str]:
    """The CIWF_* inputs of a local run, as the composite action would set them."""
    event, mode = {"full": ("local", "full"), "diff": ("local", "pr"), "staged": ("staged", "pr")}[args.mode]
    return {
        "CIWF_EVENT": event,
        "CIWF_MODE": mode,
        "CIWF_POLICY": "ratchet",
        "CIWF_LOCAL_BASE": (args.base or default_base()) if args.mode == "diff" else "",
        # The pre-commit rule is complexity only: the dead-code checks read the whole project.
        "CIWF_CHECKS": "complexity" if args.mode == "staged" else args.checks,
        "CIWF_ENFORCE": args.enforce,
        "CIWF_ROOT": args.root,
        "CIWF_EXCLUDE_PATHS": "\n".join(args.exclude),
        "CIWF_LIZARD_COGC": str(args.limit),
        "CIWF_VULTURE_PATHS": args.vulture_paths,
        "CIWF_VULTURE_WHITELIST": args.vulture_whitelist,
        "CIWF_VULTURE_CONFIDENCE": str(args.vulture_min_confidence),
        "CIWF_DRY_RUN": "false",
        "CIWF_SARIF": "false",
        "RUNNER_TEMP": work,
    }


def write_report(path: str, p: dict, results: dict[str, dict], hy: Hygiene) -> None:
    """The run as JSON: the verdict, the results, and every finding, legacy finding and prune entry."""
    outcome, failed = verdict(results)
    doc = {"verdict": outcome, "failed": failed, "mode": p["mode"], "results": results, "findings": hy.findings,
           "legacy": hy.legacy, "prune": hy.prune, "coverage": hy.coverage, "report_only": hy.long}  # fmt: skip
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)


def add_exclude(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                    help="repeatable; a value may hold several newline-separated globs. A repository-relative fnmatch glob (`*` crosses `/`) whose files are not analysed and whose findings are dropped: lint.yml's hygiene-exclude-paths")  # fmt: skip


def local_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="ciwf-hygiene local", description="The hygiene checks outside Actions.")
    ap.add_argument("--mode", choices=("full", "diff", "staged"), required=True,
                    help="full: CI's full rules. diff: CI's pull request rules against --base. staged: complexity of the staged files against HEAD.")  # fmt: skip
    ap.add_argument("--base", default="", help="diff mode: the ref to compare with (default origin/<default branch>)")
    ap.add_argument("--checks", default="all")
    ap.add_argument("--enforce", default="all", help="checks whose findings fail the run; empty or `none` only reports")
    ap.add_argument("--root", default=".")
    add_exclude(ap)
    ap.add_argument("--limit", type=int, default=15, help="cognitive complexity limit")
    ap.add_argument("--vulture-paths", default="src")
    ap.add_argument("--vulture-whitelist", default="")
    ap.add_argument("--vulture-min-confidence", type=int, default=100)
    ap.add_argument("--report", default="", metavar="PATH", help="also write the results and the findings as JSON")
    args = ap.parse_args(argv)
    work = tempfile.mkdtemp(prefix="ciwf-hygiene-")
    saved = dict(os.environ)
    try:
        os.environ.update(local_env(args, work))
        cfg = config_from_env()
        files = languages.list_files(cfg["root"], cfg["excludes"])
        p, _ = make_plan(cfg, files)
        results, hy = execute(cfg, p, files)
        if args.report:
            write_report(args.report, p, results, hy)
        return finish(cfg, p, results, hy, ci=False)
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(work, ignore_errors=True)


def baseline_main(argv: list[str]) -> int:
    """Write .ciwf/complexity-baseline.json, or ratchet it: lower each score to the function's, drop the entries that
    are gone or within the limit. A new or higher entry needs --grow with a reason; the first baseline takes all."""
    ap = argparse.ArgumentParser(prog="ciwf-hygiene baseline", description=baseline_main.__doc__)
    ap.add_argument("--grow", default="", metavar="REASON", help="also add new functions and raise scores, recording REASON")
    ap.add_argument("--root", default=".")
    add_exclude(ap)
    ap.add_argument("--limit", type=int, default=15)
    args = ap.parse_args(argv)
    if "--grow" in argv and not args.grow.strip():
        raise CiwfError("--grow needs a reason: --grow 'why these functions may stay complex'")
    work = tempfile.mkdtemp(prefix="ciwf-hygiene-")
    saved = dict(os.environ)
    try:
        os.environ.update({"CIWF_EVENT": "local", "CIWF_MODE": "full", "CIWF_POLICY": "ratchet", "CIWF_CHECKS": "complexity", "CIWF_ENFORCE": "",
                           "CIWF_ROOT": args.root, "CIWF_EXCLUDE_PATHS": "\n".join(args.exclude), "CIWF_LIZARD_COGC": str(args.limit),
                           "RUNNER_TEMP": work})  # fmt: skip
        cfg = config_from_env()
        files = languages.list_files(cfg["root"], cfg["excludes"])
        p, _ = make_plan(cfg, files)
        hy = Hygiene(cfg, p, files)
        r = hy.complexity()
        if r["status"] == "error":
            raise CiwfError(f"complexity: {r['reason']}")
        path = hy.at_root(cx.BASELINE)
        exists = os.path.isfile(path)
        before = cx.load_baseline(path)
        head = hy.measured_funcs
        after = cx.updated_baseline(before, head, args.limit, grow=bool(args.grow) or not exists)
        grown = sorted(k for k, v in after.items() if k not in before or v > before[k])
        history = cx.baseline_history(path)
        if not exists:
            history.append({"reason": "first baseline", "count": len(after)})
        elif grown:
            history.append({"reason": args.grow.strip(), "functions": grown})
        cx.write_baseline(path, after, args.limit, history)
        dropped = sorted(set(before) - set(after))
        lowered = sorted(k for k in after if k in before and after[k] < before[k])
        print(
            f"{cx.BASELINE}: {len(after)} entries; {len(grown)} added or raised, {len(lowered)} lowered, {len(dropped)} removed"
        )
        left = sorted(set(cx.over(head, args.limit)) - set(after))
        if left:
            print(f"{len(left)} function(s) over the limit are not in the baseline; --grow REASON adds them:", file=sys.stderr)
            print("\n".join(f"  {k}" for k in left), file=sys.stderr)
        return 0
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd, rest = (args[0], args[1:]) if args else ("", [])
    if cmd == "plan":
        return run_plan()
    if cmd == "run":
        return run_checks()
    try:
        if cmd == "local":
            return local_main(rest)
        if cmd == "baseline":
            return baseline_main(rest)
    except subprocess.CalledProcessError as exc:
        err = exc.stderr or ""
        detail = (err.decode(errors="replace") if isinstance(err, bytes) else err).strip()
        raise CiwfError(
            f"{' '.join(map(str, exc.cmd))} exited {exc.returncode}: {detail or 'run it inside a git repository'}"
        ) from exc
    raise CiwfError("usage: python -m ciwf.hygiene plan|run|local|baseline")


def cli() -> None:
    """The `ciwf-hygiene` console script (taskfiles/hygiene.yml runs it through uvx)."""
    gha.run_main(main)


if __name__ == "__main__":
    cli()
