"""mutation.yml: the diff-scoped and nightly mutation runs (docs/mutation.md).

    python -m ciwf.mutation plan      # resolve the mode and the time box; refuse a merge group
    python -m ciwf.mutation prepare   # changed files -> the tool's command, or a skip
    python -m ciwf.mutation run       # run the command inside the time box, parse, summarise
    python -m ciwf.mutation gate      # fail the job only when `gate` is set

The tools run as they are; this module picks their scope and flags, reads their structured
results (cargo-mutants `outcomes.json`, the Stryker mutation-testing-elements report, mutmut's
`mutants/*.meta`) and shapes one score. The score counts killed and timed-out mutants as
detected: detected / (detected + survived). Mutants a tool marks unviable or cannot compile are
left out.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

TOOLS = ("cargo-mutants", "stryker", "mutmut")
MODES = ("pr", "nightly", "auto")

# mutation.yml sets the job timeout to the same defaults.
DEFAULT_MINUTES = {"pr": 15, "nightly": 180}
# Left of the job timeout when the tool stops: its SIGKILL grace, the cache save and the summary.
RESERVE_SECONDS = 300
# Less than this at launch and the tool is not started.
MIN_TOOL_SECONDS = 60
# SIGINT first, so a tool that writes partial results gets to; SIGKILL a minute later.
KILL_AFTER_SECONDS = 60
TIMED_OUT = (124, 137)
# Exit codes that still leave a result: cargo-mutants exits 2 for missed mutants and 3 for timeouts.
OK_EXIT = {"cargo-mutants": (0, 2, 3), "stryker": (0,), "mutmut": (0,)}

SOURCE_SUFFIXES = {
    "cargo-mutants": (".rs",),
    "stryker": (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte"),
    "mutmut": (".py",),
}
TEST_FILE = re.compile(
    r"(^|/)(tests?|__tests__|__mocks__)/|(^|/)(test_[^/]*\.py|conftest\.py)$|_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$"
)
# Stryker packages that are libraries, not plugins; the rest of @stryker-mutator/* is a plugin to pin.
STRYKER_LIBRARIES = frozenset({"core", "api", "util", "instrumenter"})
# The names Stryker looks for a config file under, in its own order (config-file-formats.js).
STRYKER_CONFIG_NAMES = [
    f"{prefix}stryker{suffix}.{ext}"
    for prefix in ("", ".")
    for suffix in (".conf", ".config")
    for ext in ("json", "js", "mjs", "cjs")
]
MUTMUT_KILLED = frozenset({1, 3, 37})
MUTMUT_SURVIVED = frozenset({0, 5, 33})  # 5 and 33: no test reaches the mutant, like Stryker's NoCoverage
MUTMUT_TIMEOUT = frozenset({36, 24, -24, 152, 255})
MAX_LISTED = 50
MAX_ANNOTATED = 10


@dataclass
class Survivor:
    path: str  # root-relative
    line: int | None
    text: str


@dataclass
class Result:
    killed: int = 0
    timeout: int = 0
    survived: int = 0
    survivors: list[Survivor] = field(default_factory=list)

    @property
    def detected(self) -> int:
        return self.killed + self.timeout

    @property
    def total(self) -> int:
        return self.detected + self.survived

    def score(self) -> float | None:
        return None if self.total == 0 else 100.0 * self.detected / self.total


def resolve_mode(mode: str, event: str) -> str:
    """pr or nightly. A merge group never runs mutation testing: a long, report-only job must not sit in the queue."""
    if mode not in MODES:
        raise CiwfError(f"mode must be pr, nightly or auto, not '{mode}'")
    if event == "merge_group":
        raise CiwfError("mutation.yml does not run on merge_group: it is report-only and slow, so it never gates the queue")
    if mode != "auto":
        return mode
    if event == "pull_request":
        return "pr"
    if event == "schedule":
        return "nightly"
    raise CiwfError(f"mode auto picks pr for pull_request and nightly for schedule, not for '{event}'; set mode")


def resolve_minutes(minutes: float, mode: str) -> int:
    """The job timeout. 0 or less means the mode's default."""
    return int(minutes) if minutes > 0 else DEFAULT_MINUTES[mode]


def tool_seconds(minutes: int, started: float | None, now: float) -> int:
    """Seconds the tool may run: what is left of the job timeout now (`started` and `now` are epoch
    seconds; no start time means the whole timeout), less the reserve for stopping it and reporting.
    Under MIN_TOOL_SECONDS the tool is not worth starting."""
    spent = 0.0 if started is None else max(0.0, now - started)
    return int(minutes * 60 - spent - RESERVE_SECONDS)


def time_boxed(argv: list[str], seconds: int) -> list[str]:
    return ["timeout", "--signal=INT", f"--kill-after={KILL_AFTER_SECONDS}", f"{seconds}s", *argv]


def changed_sources(changed: list[str], tool: str, root: str) -> list[str]:
    """Changed files this tool mutates, relative to root: its source suffixes, no test files, no other directory."""
    out = []
    for path in changed:
        rel = gha.to_root(path, root)
        if rel is None or not rel.endswith(SOURCE_SUFFIXES[tool]) or TEST_FILE.search(rel):
            continue
        out.append(rel)
    return sorted(set(out))


def base_ref(sha: str) -> str:
    """The commit to diff against. An empty or all-zero sha (a push that creates a branch) means the previous
    commit, as actions/changed-files does."""
    return sha if sha.strip("0") else "HEAD~1"


def diff_args(base: str, root: str, files: list[str], workspace: str) -> list[str]:
    """git diff of the changed Rust sources against base, run in the repository root. cargo-mutants matches
    the patch's paths against file names relative to its Cargo workspace, so they are relative to `workspace`."""
    relative = [] if workspace == "." else [f"--relative={workspace}"]
    return ["diff", "--no-color", *relative, base, "HEAD", "--", *(f":(literal){gha.from_root(f, root)}" for f in files)]


def workspace_dir(root: str) -> str:
    """The Cargo workspace that holds root, relative to the repository root; root itself when cargo cannot say.
    cargo-mutants uses the same lookup to name files."""
    try:
        located = subprocess.run(
            ["cargo", "locate-project", "--workspace", "--message-format", "plain"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return root
    rel = os.path.relpath(os.path.dirname(located), Path.cwd().resolve()).replace(os.sep, "/")
    if rel == "." or rel == root or root.startswith(rel + "/"):
        return rel
    return root


class ResultError(ValueError):
    """A result file that is valid JSON but not the tool's report."""


def stryker_patterns(files: list[str]) -> list[str]:
    """--mutate patterns for files that stryker_selectable accepted: glob characters are escaped."""
    return [re.sub(r"([*?\[\]{}()!+@\\])", r"\\\1", f) for f in files]


def mutmut_module(path: str) -> str | None:
    """The dotted name mutmut gives the mutants of `src/pkg/mod.py` (`pkg.mod`), or None when the name
    holds a character fnmatch reads as a pattern. A package's `__init__.py` is the package name."""
    dotted = path.removesuffix(".py").replace("/", ".").removeprefix("src.").removesuffix(".__init__")
    return None if not dotted or re.search(r"[*?\[\]]", dotted) else dotted


def select_files(tool: str, files: list[str]) -> tuple[list[str], list[str]]:
    """(files the tool's command can name, files it cannot). Stryker's --mutate splits on commas."""
    selected, skipped = [], []
    for f in files:
        ok = "," not in f if tool == "stryker" else mutmut_module(f) is not None if tool == "mutmut" else True
        (selected if ok else skipped).append(f)
    return selected, skipped


def stryker_packages(package_json: dict, version: str) -> list[str]:
    """npx --package arguments: core and every @stryker-mutator plugin the project lists, at one version.
    Stryker loads plugins from the directory that holds core, so they must be installed together."""
    names = {"core"}
    for key in ("dependencies", "devDependencies"):
        deps = package_json.get(key)
        if not isinstance(deps, dict):
            continue
        for dep in deps:
            if isinstance(dep, str) and dep.startswith("@stryker-mutator/") and dep.split("/", 1)[1] not in STRYKER_LIBRARIES:
                names.add(dep.split("/", 1)[1])
    args: list[str] = []
    for name in sorted(names):
        args += ["--package", f"@stryker-mutator/{name}@{version}"]
    return args


def stryker_config(project: Path, report: str) -> tuple[str, str]:
    """(file extension, content) of the config Stryker runs with: the project's own, with the JSON report
    written to `report` and no breaking threshold. The CLI has no flag for either. Stryker writes its report
    before it sets exit code 1 for a score under `thresholds.break`, and the workflow's gate decides instead."""
    found = next((n for n in STRYKER_CONFIG_NAMES if (project / n).is_file()), None)
    if found is None or found.endswith(".json"):
        base = json.loads((project / found).read_text(encoding="utf-8")) if found else {}
        if not isinstance(base, dict):
            raise ResultError(f"{found} is not a JSON object")
        merged = base | {
            "jsonReporter": {**(base.get("jsonReporter") or {}), "fileName": report},
            "thresholds": {**(base.get("thresholds") or {}), "break": None},
        }
        return "json", json.dumps(merged)
    return "mjs", (
        f"import base from {json.dumps((project / found).resolve().as_uri())};\n"
        "export default {\n"
        "  ...base,\n"
        f"  jsonReporter: {{ ...base.jsonReporter, fileName: {json.dumps(report)} }},\n"
        "  thresholds: { ...base.thresholds, break: null },\n"
        "};\n"
    )


def mutmut_globs(files: list[str]) -> list[str]:
    """Mutant-name globs for the modules of files that select_files accepted: the module's own functions
    (`pkg.mod.x_f__mutmut_1`) and methods (`pkg.mod.xǁCǁm__mutmut_1`), so a package's `__init__.py` does not
    select its submodules. Only a submodule whose name starts with `x_` could still match; the score filters
    by source path."""
    globs: list[str] = []
    for f in files:
        dotted = mutmut_module(f)
        if dotted:
            globs += [f"{dotted}.x_*", f"{dotted}.xǁ*"]
    return globs


def build_command(
    tool: str,
    mode: str,
    files: list[str],
    *,
    version: str,
    out_dir: str,
    diff_path: str,
    state_path: str,
    package_json: dict,
    uv_lock: bool,
    config_path: str,
) -> list[str]:
    """argv. pr scopes the run to files (already through select_files); nightly runs the whole project."""
    pr = mode == "pr"
    if tool == "cargo-mutants":
        argv = ["cargo-mutants", "mutants", "--output", out_dir, "--timeout", "300", "--no-shuffle"]
        return argv + ["--in-diff", diff_path] if pr else argv
    if tool == "stryker":
        argv = [
            "npx",
            "--yes",
            *stryker_packages(package_json, version),
            "stryker",
            "run",
            "--reporters",
            "json",
            "--timeoutMS",
            "60000",
        ]
        if pr:
            argv += ["--mutate", ",".join(stryker_patterns(files))]
        else:
            argv += ["--incremental", "--incrementalFile", state_path]
        return argv + [config_path]
    if tool == "mutmut":
        argv = ["uv", "run", *(["--frozen"] if uv_lock else []), "--with", f"mutmut=={version}", "mutmut", "run"]
        return argv + mutmut_globs(files) if pr else argv
    raise CiwfError(f"tool must be cargo-mutants, stryker or mutmut, not '{tool}'")


def _line(text: str) -> str:
    return " ".join(text.split())


def _expect(value, kind: type, what: str):
    if not isinstance(value, kind):
        raise ResultError(f"{what} is not a {kind.__name__}")
    return value


def parse_cargo_mutants(outcomes: dict, only: set[str] | None = None) -> Result:
    """outcomes.json: each outcome is a Baseline or a {"Mutant": {...}} scenario with a summary."""
    res = Result()
    for outcome in _expect(_expect(outcomes, dict, "outcomes.json").get("outcomes"), list, "outcomes.json `outcomes`"):
        _expect(outcome, dict, "an outcome")
        mutant = outcome.get("scenario", {}).get("Mutant") if isinstance(outcome.get("scenario"), dict) else None
        if mutant is None:
            continue
        path = mutant.get("file", "")
        if only is not None and path not in only:
            continue
        summary = outcome.get("summary")
        if summary == "CaughtMutant":
            res.killed += 1
        elif summary == "Timeout":
            res.timeout += 1
        elif summary == "MissedMutant":
            res.survived += 1
            name = _line(mutant.get("name", ""))
            text = (
                name.split(": ", 1)[1] if ": " in name else f"{mutant.get('genre', 'mutant')} -> {mutant.get('replacement', '')}"
            )
            line = (mutant.get("span") or {}).get("start", {}).get("line")
            res.survivors.append(Survivor(path, line, text))
    return res


def parse_stryker(report: dict, only: set[str] | None = None) -> Result:
    """mutation-testing-elements: files -> mutants with a status. NoCoverage counts as survived."""
    res = Result()
    files = _expect(_expect(report, dict, "the Stryker report").get("files"), dict, "the report's `files`")
    for path, data in files.items():
        mutants = _expect(_expect(data, dict, f"{path} in the report").get("mutants"), list, f"`mutants` of {path}")
        if only is not None and path not in only:
            continue
        for m in mutants:
            status = _expect(m, dict, f"a mutant of {path}").get("status")
            if status == "Killed":
                res.killed += 1
            elif status == "Timeout":
                res.timeout += 1
            elif status in ("Survived", "NoCoverage"):
                res.survived += 1
                text = f"{m.get('mutatorName', 'mutant')}: {_line(str(m.get('replacement', '')))}"
                if status == "NoCoverage":
                    text += " (no test covers it)"
                res.survivors.append(Survivor(path, (m.get("location") or {}).get("start", {}).get("line"), text))
    return res


def parse_mutmut(metas: dict[str, dict], only: set[str] | None = None) -> Result:
    """metas: source path -> the JSON of its `mutants/<path>.meta` (exit codes and source spans per mutant)."""
    res = Result()
    for path, meta in metas.items():
        if only is not None and path not in only:
            continue
        codes = _expect(meta.get("exit_code_by_key", {}), dict, f"`exit_code_by_key` of {path}")
        spans = _expect(meta.get("source_span_by_key", {}), dict, f"`source_span_by_key` of {path}")
        for key, code in codes.items():
            if code in MUTMUT_KILLED:
                res.killed += 1
            elif code in MUTMUT_TIMEOUT:
                res.timeout += 1
            elif code in MUTMUT_SURVIVED:
                res.survived += 1
                span = spans.get(key)
                res.survivors.append(Survivor(path, span[0] if span else None, f"{key} (mutmut show {key})"))
    return res


def read_mutmut_metas(mutants_dir: Path, source_root: Path) -> dict[str, dict]:
    """Source path -> meta, for the sources that exist now. A restored `mutants/` still holds the metas of
    modules deleted since the run that saved it, and those must not count."""
    metas = {}
    for meta in sorted(mutants_dir.rglob("*.meta")):
        rel = meta.relative_to(mutants_dir).as_posix().removesuffix(".meta")
        if not (source_root / rel).is_file():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            metas[rel] = data
    return metas


def load_result(tool: str, root_dir: Path, out_dir: Path, report: Path, only: set[str] | None) -> Result | None:
    """The parsed result, or None when the tool left no result file. Raises OSError or ValueError for a file
    that cannot be read as the tool's report."""
    if tool == "cargo-mutants":
        for candidate in (out_dir / "mutants.out" / "outcomes.json", root_dir / "mutants.out" / "outcomes.json"):
            if candidate.is_file():
                return parse_cargo_mutants(json.loads(candidate.read_text(encoding="utf-8")), only)
        return None
    if tool == "stryker":
        return parse_stryker(json.loads(report.read_text(encoding="utf-8")), only) if report.is_file() else None
    mutants = root_dir / "mutants"
    metas = read_mutmut_metas(mutants, root_dir) if mutants.is_dir() else {}
    return parse_mutmut(metas, only) if metas else None


def verdict(res: Result | None, tool_ok: bool, gate: bool, min_score: float) -> str:
    """error: no usable run. empty: nothing to score. fail: only under gate and below min-score."""
    if res is None or not tool_ok:
        return "error"
    score = res.score()
    if score is None:
        return "empty"
    if gate and score < min_score:
        return "fail"
    return "pass"


def cell(text: str, limit: int = 120) -> str:
    text = _line(text).replace("|", "\\|").replace("`", "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summary_markdown(tool: str, mode: str, res: Result | None, verdict_: str, notes: list[str], root: str) -> str:
    lines = [f"### mutation: {verdict_} ({tool}, {mode})", ""]
    if res is not None and res.total:
        score = res.score()
        lines += [
            "| Score | Killed | Timed out | Survived |",
            "|---|---|---|---|",
            f"| {'n/a' if score is None else f'{score:.1f}%'} | {res.killed} | {res.timeout} | {res.survived} |",
            "",
        ]
        if res.survivors:
            lines += ["Surviving mutants:", "", "| Location | Mutation |", "|---|---|"]
            for s in res.survivors[:MAX_LISTED]:
                where = gha.from_root(s.path, root) + (f":{s.line}" if s.line else "")
                lines.append(f"| `{cell(where)}` | `{cell(s.text)}` |")
            if len(res.survivors) > MAX_LISTED:
                lines.append(f"| … | {len(res.survivors) - MAX_LISTED} more not listed |")
            lines.append("")
    lines += [f"- {n}" for n in notes]
    return "\n".join(lines)


def results_json(tool: str, mode: str, verdict_: str, res: Result | None, truncated: bool) -> dict:
    """The `results` output. A run without a result has zero counts and no score, like one with no mutants."""
    res = res or Result()
    score = res.score()
    return {
        "tool": tool,
        "mode": mode,
        "verdict": verdict_,
        "score": None if score is None else round(score, 1),
        "killed": res.killed,
        "timeout": res.timeout,
        "survived": res.survived,
        "truncated": truncated,
        "survivors": [asdict(s) for s in res.survivors[:MAX_LISTED]],
    }


def report(
    tool: str,
    mode: str,
    res: Result | None,
    verdict_: str,
    notes: list[str],
    *,
    where: str,
    gate: bool,
    truncated: bool = False,
    extra: dict[str, str] | None = None,
) -> None:
    """Write the step outputs, the job summary and the annotations. `where` is the directory, relative to
    the repository root, that the survivors' paths are relative to."""
    score = res.score() if res else None
    gha.write_outputs(
        {
            "verdict": verdict_,
            "score": "" if score is None else f"{score:.1f}",
            "survived": str(res.survived if res else 0),
            "results": json.dumps(results_json(tool, mode, verdict_, res, truncated), separators=(",", ":")),
            **(extra or {}),
        }
    )
    md = summary_markdown(tool, mode, res, verdict_, notes, where)
    gha.write_summary(md)
    print(md)
    if res:
        for s in res.survivors[:MAX_ANNOTATED]:
            gha.annotate("warning", f"Surviving mutant: {s.text}", gha.from_root(s.path, where), s.line)
    if verdict_ == "error":
        gha.annotate("error" if gate else "warning", f"mutation: no usable {tool} run. {notes[-1] if notes else ''}".strip())


def work_dir() -> Path:
    return Path(gha.env("RUNNER_TEMP", ".")) / "ciwf-mutation"


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def cmd_plan() -> int:
    mode = resolve_mode(gha.env("CIWF_MODE", "auto"), gha.env("CIWF_EVENT"))
    tool = gha.env("CIWF_TOOL")
    if tool not in TOOLS:
        raise CiwfError(f"tool must be cargo-mutants, stryker or mutmut, not '{tool}'")
    minutes = resolve_minutes(float(gha.env("CIWF_TIMEOUT_MINUTES", "0") or 0), mode)
    gate = gha.env_bool("CIWF_GATE", False)
    if gate:
        min_score = float(gha.env("CIWF_MIN_SCORE", "80") or 80)
        if not 0 <= min_score <= 100:
            raise CiwfError(f"min-score must be between 0 and 100, not {min_score}")
    gha.normalize_root(gha.env("CIWF_ROOT", "."))
    gha.write_outputs({"mode": mode, "minutes": str(minutes)})
    print(f"mutation: {tool}, {mode} mode, {minutes} min job, gate {str(gate).lower()}")
    return 0


def merge_tools(*lists: str) -> str:
    """Comma lists of taiki-e tools joined, empty entries dropped."""
    return ",".join(t.strip() for tools in lists for t in tools.split(",") if t.strip())


def tool_state(tool: str, root: str, version: str, work: Path) -> tuple[str, str]:
    """(incremental state path, its cache key part). Only Stryker and mutmut keep state; cargo-mutants has none.
    The key names the project root and the tool version: two roots must not share an archive, and a new
    version must not restore the old one's state."""
    if tool == "stryker":
        path = str(work / "stryker-incremental.json")
    elif tool == "mutmut":
        path = os.path.normpath(os.path.join(root, "mutants"))
    else:
        return "", ""
    return path, f"{tool}-{gha.slug(root)}-{hashlib.sha256(root.encode()).hexdigest()[:8]}-{version}"


class RunError(Exception):
    """A step before the tool failed for a reason outside the caller's inputs: the run's verdict is error."""


def cmd_prepare() -> int:
    mode, tool = gha.env("CIWF_MODE"), gha.env("CIWF_TOOL")
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    gate = gha.env_bool("CIWF_GATE", False)
    work = work_dir()
    work.mkdir(parents=True, exist_ok=True)
    try:
        return prepare(tool, mode, root, gate, work)
    except RunError as exc:
        report(tool, mode, None, "error", [str(exc)], where=root, gate=gate, extra={"skip": "true"})
        return 0


def prepare(tool: str, mode: str, root: str, gate: bool, work: Path) -> int:
    version = gha.env("CIWF_TOOL_VERSION")
    override = gha.env("CIWF_COMMAND")
    state_path, state_key = tool_state(tool, root, version, work)
    outputs = {"skip": "false", "state-path": state_path if mode == "nightly" else "", "state-key": state_key}
    notes: list[str] = []
    files: list[str] = []
    selected: list[str] = []
    if mode == "pr":
        if gha.env("CIWF_CHANGED_OUTCOME") == "failure":
            raise RunError("actions/changed-files failed, so the changed files are unknown. See its log.")
        try:
            changed = json.loads(gha.env("CIWF_CHANGED", "[]") or "[]")
        except json.JSONDecodeError as exc:
            raise RunError(f"the changed-files list is not JSON: {exc}") from exc
        if not isinstance(changed, list):
            raise RunError("the changed-files list is not a JSON array")
        files = changed_sources(changed, tool, root)
        selected, skipped = select_files(tool, files)
        if skipped:
            notes.append("Not mutated, the tool cannot name them: " + ", ".join(f"`{cell(s)}`" for s in skipped))
        if not (files if override else selected):
            notes.insert(0, f"No changed {tool} sources under `{root}` that the tool can mutate, so nothing was mutated.")
            report(tool, mode, Result(), "empty", notes, where=root, gate=gate, extra=outputs | {"skip": "true"})
            print("no changed sources for this tool; nothing to mutate")
            return 0
    package_json = read_json(Path(root) / "package.json", {}) if tool == "stryker" else {}
    report_path = Path(root).resolve() / "reports" / "mutation" / "mutation.json"
    config_path = ""
    if tool == "stryker" and not override:
        report_path = work / "stryker-report.json"
        try:
            ext, content = stryker_config(Path(root), str(report_path))
        except (OSError, ValueError) as exc:
            raise RunError(f"the Stryker config could not be read: {exc}") from exc
        config_path = str(work / f"stryker.ciwf.{ext}")
        Path(config_path).write_text(content, encoding="utf-8")
    argv = build_command(
        tool,
        mode,
        selected,
        version=version,
        out_dir=str(work / "cargo-out"),
        diff_path=str(work / "changes.diff"),
        state_path=state_path,
        package_json=package_json if isinstance(package_json, dict) else {},
        uv_lock=(Path(root) / "uv.lock").is_file(),
        config_path=config_path,
    )
    plan = {
        "tool": tool,
        "mode": mode,
        "root": root,
        "argv": argv,
        "override": override,
        "files": files,
        "notes": notes,
        "base": base_ref(gha.env("CIWF_BASE_SHA")),
        "diff": str(work / "changes.diff"),
        "out-dir": str(work / "cargo-out"),
        "report": str(report_path),
        "minutes": int(gha.env("CIWF_MINUTES", str(DEFAULT_MINUTES[mode]))),
    }
    (work / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    outputs["cargo-tools"] = merge_tools(
        gha.env("CIWF_SETUP_CARGO_TOOLS"), f"cargo-mutants@{version}" if tool == "cargo-mutants" else ""
    )
    outputs["install-dirs"] = gha.env("CIWF_SETUP_INSTALL_DIRS") or json.dumps([root])
    gha.write_outputs(outputs)
    shown = ["bash", "-c", "<command input>"] if override else argv
    print("command: " + shlex.join(shown) + (f"  ({len(files)} changed file(s))" if mode == "pr" else ""))
    return 0


def clear_stale(tool: str, root_dir: Path, out_dir: Path, report_path: Path) -> None:
    """A result left by an earlier run (a restored cache, a re-run) must not pass for this one."""
    for d in {"cargo-mutants": [out_dir / "mutants.out", root_dir / "mutants.out"]}.get(tool, []):
        shutil.rmtree(d, ignore_errors=True)
    if tool == "stryker":
        report_path.unlink(missing_ok=True)


def no_mutants_is_empty(tool: str, mode: str, override: str, rc: int) -> bool:
    """cargo-mutants exits 0 without a result directory when --in-diff matches no mutant (a comment-only
    change). That is an empty run, but only for the default command: a custom one must leave its report."""
    return tool == "cargo-mutants" and mode == "pr" and not override and rc == 0


def cmd_run() -> int:
    work = work_dir()
    plan = read_json(work / "plan.json", None)
    if not plan:
        raise CiwfError("no mutation plan: the prepare step did not run")
    tool, mode, root, override = plan["tool"], plan["mode"], plan["root"], plan["override"]
    root_dir, out_dir, report_path = Path(root).resolve(), Path(plan["out-dir"]), Path(plan["report"])
    gate = gha.env_bool("CIWF_GATE", False)
    min_score = float(gha.env("CIWF_MIN_SCORE", "80") or 80) if gate else 0.0
    notes: list[str] = list(plan["notes"])
    # cargo-mutants names files, in the diff and in its result, relative to the Cargo workspace.
    where = workspace_dir(root) if tool == "cargo-mutants" else root

    def stop(note: str) -> int:
        report(tool, mode, None, "error", [*notes, note], where=where, gate=gate)
        return 0

    if gha.env("CIWF_SETUP_OUTCOME") == "failure":
        return stop("setup-ci failed, so the tool was not started. See its log.")
    if tool == "cargo-mutants" and mode == "pr":
        try:
            diff = gha.git(*diff_args(plan["base"], root, plan["files"], where))
        except (OSError, subprocess.CalledProcessError) as exc:
            return stop(f"git diff against {plan['base']} failed: {_line(str(getattr(exc, 'stderr', '') or exc))}")
        Path(plan["diff"]).write_text(diff, encoding="utf-8")
        if not diff.strip():
            report(tool, mode, Result(), "empty", [*notes, "The diff holds no Rust change."], where=where, gate=gate)
            return 0
    clear_stale(tool, root_dir, out_dir, report_path)
    env = os.environ.copy()
    env |= {
        "CIWF_MUTATION_FILES": json.dumps(plan["files"]),
        "CIWF_MUTATION_DIFF": plan["diff"],
        "CIWF_MUTATION_OUT": plan["out-dir"],
    }
    try:
        started = float(gha.env("CIWF_STARTED")) if gha.env("CIWF_STARTED") else None
    except ValueError:
        started = None
    seconds = tool_seconds(plan["minutes"], started, time.time())
    if seconds < MIN_TOOL_SECONDS:
        return stop(
            f"The {plan['minutes']} min job timeout had {max(seconds + RESERVE_SECONDS, 0)} s left, under the "
            f"{RESERVE_SECONDS} s reserve plus {MIN_TOOL_SECONDS} s for the tool, so {tool} did not start."
        )
    # The override is a shell line from the caller's own workflow; the file list reaches it only through the environment.
    argv = ["bash", "-c", override] if override else plan["argv"]
    rc = gha.run(time_boxed(argv, seconds), cwd=root, env=env)
    truncated = rc in TIMED_OUT
    tool_ok = truncated or rc in OK_EXIT[tool]
    if truncated:
        notes.append(f"The time box ({seconds // 60} min) ended the run. The score covers the mutants that finished.")
    elif not tool_ok:
        notes.append(f"{tool} exited {rc}.")
    # cargo-mutants' diff already scopes its run, and it names files from the workspace root.
    only = set(plan["files"]) if mode == "pr" and tool != "cargo-mutants" else None
    try:
        res = load_result(tool, root_dir, out_dir, report_path, only) if tool_ok else None
    except (OSError, ValueError) as exc:
        res, tool_ok = None, False
        notes.append(f"The {tool} result could not be read: {exc}")
    if tool_ok and res is None:
        if no_mutants_is_empty(tool, mode, override, rc):
            res = Result()
            notes.append("cargo-mutants found no mutant in the diff.")
        else:
            notes.append(f"{tool} left no result file.")
    report(
        tool,
        mode,
        res,
        verdict(res, tool_ok, gate, min_score),
        notes,
        where=where,
        gate=gate,
        truncated=truncated,
    )
    return 0


def cmd_gate() -> int:
    v = gha.env("CIWF_VERDICT")
    if gha.env_bool("CIWF_GATE", False) and v in ("fail", "error"):
        raise CiwfError(f"mutation gate: verdict {v}. min-score is {gha.env('CIWF_MIN_SCORE', '80')}.")
    return 0


COMMANDS = {"plan": cmd_plan, "prepare": cmd_prepare, "run": cmd_run, "gate": cmd_gate}


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) == 2 else ""
    if arg not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.mutation {{{','.join(COMMANDS)}}}")
    return COMMANDS[arg]()


if __name__ == "__main__":
    gha.run_main(main)
