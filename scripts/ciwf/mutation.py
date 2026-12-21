"""mutation.yml: the pull request and release mutation runs (docs/mutation.md).

    python -m ciwf.mutation plan      # resolve the mode and the time box; refuse a merge group
    python -m ciwf.mutation base      # the one comparison base of the file list and the patch
    python -m ciwf.mutation prepare   # changed files and tests -> the tool's command, or a skip
    python -m ciwf.mutation run       # run the command inside the time box, parse, summarise
    python -m ciwf.mutation gate      # fail the job only when `gate` is set

The tools run as they are; this module picks their scope and flags, reads their structured
results (cargo-mutants `outcomes.json`, mutmut's `<mutants_dir>/*.meta`) and shapes one score. The score counts killed and timed-out mutants as
detected: detected / (detected + survived). Mutants a tool marks unviable or cannot compile are
left out.
"""

from __future__ import annotations

import ast
import configparser
import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.mutation_scope import (
    RunError,
    changed_sources,
    covered_sources,
    deleted_files,
    diff_base,
    empty_tree,
    file_hunks,
    inline_tested_sources,
    is_test,
    overlaps,
    read_tests,
)

TOOLS = ("cargo-mutants", "mutmut")
MODES = ("pr", "release", "auto")

# mutation.yml sets the job timeout to the same defaults.
DEFAULT_MINUTES = {"pr": 15, "release": 180}
# Left of the job timeout when the tool stops: its SIGKILL grace, the cache save and the summary.
RESERVE_SECONDS = 300
# Less than this at launch and the tool is not started.
MIN_TOOL_SECONDS = 60
# SIGINT first, so a tool that writes partial results gets to; SIGKILL a minute later.
KILL_AFTER_SECONDS = 60
TIMED_OUT = (124, 137)
# Exit codes that still leave a result: cargo-mutants exits 2 for missed mutants and 3 for timeouts.
OK_EXIT = {"cargo-mutants": (0, 2, 3), "mutmut": (0,)}

MUTMUT_KILLED = frozenset({1, 3, 37})
MUTMUT_SURVIVED = frozenset({0, 5, 33})  # 5 and 33: no test reaches the mutant
MUTMUT_TIMEOUT = frozenset({36, 24, -24, 152, 255})
MAX_LISTED = 50
MAX_ANNOTATED = 10
MAX_COVERED_LISTED = 10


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
    """pr or release. A merge group never runs mutation testing: a long, report-only job must not sit in the queue."""
    if mode not in MODES:
        raise CiwfError(f"mode must be pr, release or auto, not '{mode}'")
    if event == "merge_group":
        raise CiwfError("mutation.yml does not run on merge_group: it is report-only and slow, so it never gates the queue")
    if mode != "auto":
        return mode
    if event == "pull_request":
        return "pr"
    raise CiwfError(
        f"mode auto picks pr for pull_request, not for '{event}'; set mode: pr, or mode: release for the release gate"
    )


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


def diff_args(base: str, root: str, files: list[str], workspace: str) -> list[str]:
    """git diff of the Rust sources `files` against base, run in the repository root. cargo-mutants matches
    the patch's paths against file names relative to its Cargo workspace, so they are relative to `workspace`."""
    relative = [] if workspace == "." else [f"--relative={workspace}"]
    return ["diff", "--no-color", *relative, base, "HEAD", "--", *(f":(literal){gha.from_root(f, root)}" for f in files)]


def rust_diff(base: str, root: str, files: list[str], whole: list[str], workspace: str) -> str:
    """The patch cargo-mutants' --in-diff reads: the changed lines of `files`, and every line of the `whole` files
    (the sources a changed or deleted test covers), which a diff from the empty tree shows as new."""
    patch = ""
    lines = [f for f in files if f not in whole]
    if lines:
        patch += gha.git(*diff_args(base, root, lines, workspace))
    if whole:
        patch += gha.git(*diff_args(empty_tree(), root, whole, workspace))
    return patch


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


def mutmut_uv(version: str, uv_lock: bool) -> list[str]:
    return ["uv", "run", *(["--frozen"] if uv_lock else []), "--with", f"mutmut=={version}"]


# A mutant name no mutant has (they are Python identifiers). `mutmut run` with it generates the mutants, which
# writes their names to the meta files, then stops with "nothing matches" before it runs any.
MUTMUT_NO_MUTANT = "ciwf-generate-only"
# What mutmut 3.10.0 raises, after it generated the mutants and ran the statistics, when no mutant has a given name
# (collect_source_file_mutation_data).
MUTMUT_NOTHING_MATCHES = "Filtered for specific mutants, but nothing matches"


def mutmut_setting(project: Path, key: str, default):
    """A mutmut setting, read like mutmut: `[tool.mutmut]` of pyproject.toml when that table exists, else
    `[mutmut]` of setup.cfg. A setup.cfg value is one string; a list setting reads it a line per entry."""
    try:
        pyproject = project / "pyproject.toml"
        table = None
        if pyproject.is_file():
            tool = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool")
            table = tool.get("mutmut") if isinstance(tool, dict) else None
        if table is not None:
            return table.get(key, default) if isinstance(table, dict) else default
        parser = configparser.ConfigParser()
        parser.read(project / "setup.cfg", encoding="utf-8")
        raw = parser.get("mutmut", key, fallback=None)
    except (OSError, ValueError, configparser.Error) as exc:
        raise RunError(f"the mutmut configuration could not be read: {exc}") from exc
    if raw is None:
        return default
    if isinstance(default, list):
        return [x for x in raw.split("\n") if x] or [raw]
    return raw


def mutmut_mutants_dir(project: Path) -> str:
    raw = mutmut_setting(project, "mutants_dir", "mutants")
    if not isinstance(raw, str) or not raw.strip():
        raise RunError("mutants_dir in the mutmut configuration is not a non-empty path")
    return raw


def mutmut_source_paths(project: Path) -> list[str]:
    """The paths mutmut mutates, relative to the project: `source_paths`, else the deprecated `paths_to_mutate`,
    else the first of the directories mutmut guesses that exists (configuration.py `_guess_source_paths`)."""
    for key in ("source_paths", "paths_to_mutate"):
        paths = mutmut_setting(project, key, [])
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise RunError(f"{key} in the mutmut configuration is not a list of paths")
        if paths:
            return [posixpath.normpath(p) for p in paths]
    name = project.resolve().name
    for guess in (
        "lib",
        "src",
        name,
        name.replace("-", "_"),
        name.replace(" ", "_"),
        name.replace("-", ""),
        name.replace(" ", ""),
    ):
        if (project / guess).is_dir():
            return [guess]
    return [f"{name}.py"] if (project / f"{name}.py").is_file() else []


def cargo_workspace_root(project: Path) -> bool:
    """Whether project's Cargo.toml declares a `[workspace]`. From such a root cargo-mutants mutates only the
    `default-members` of a virtual workspace, or only the root package of a non-virtual one, so a change in
    another member would give `empty` and a release run would leave that member out."""
    manifest = project / "Cargo.toml"
    if not manifest.is_file():
        return False
    try:
        return "workspace" in tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise RunError(f"{manifest} could not be read as TOML: {exc}") from exc


def build_command(
    tool: str,
    mode: str,
    *,
    version: str,
    out_dir: str,
    diff_path: str,
    uv_lock: bool,
    workspace: bool = False,
) -> list[str]:
    """argv. pr scopes cargo-mutants to the diff; release runs the whole project. workspace: the project is a
    Cargo workspace root, so cargo-mutants gets `--workspace` and mutates every member. For mutmut
    this is the run without a scope: a pr run names the mutants after the first phase (mutmut_pr_command)."""
    pr = mode == "pr"
    if tool == "cargo-mutants":
        argv = ["cargo-mutants", "mutants", "--output", out_dir, "--timeout", "300", "--no-shuffle"]
        if workspace:
            argv.append("--workspace")
        return argv + ["--in-diff", diff_path] if pr else argv
    if tool == "mutmut":
        return [*mutmut_uv(version, uv_lock), "mutmut", "run"]
    raise CiwfError(f"tool must be cargo-mutants or mutmut, not '{tool}'")


def python_function_spans(source: str) -> dict[tuple[str | None, str], list[tuple[int, int]]] | None:
    """(class or None, function) -> the line spans of its definitions, decorators included; None when the
    source does not parse. A function of a class is keyed by its immediate class, like mutmut names it."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    spans: dict[tuple[str | None, str], list[tuple[int, int]]] = {}

    def visit(node: ast.AST, owner: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                spans.setdefault((owner, child.name), []).append((first, child.end_lineno or child.lineno))
                visit(child, None)
            elif isinstance(child, ast.ClassDef):
                visit(child, child.name)
            else:
                visit(child, owner)

    visit(tree, None)
    return spans


def mutant_function(key: str) -> tuple[str | None, str] | None:
    """(class or None, function) a mutmut mutant key names: `pkg.mod.x_f__mutmut_1` is f, and
    `pkg.mod.xǁCǁm__mutmut_1` is method m of C. None for a key in another form."""
    last = key.partition("__mutmut_")[0].rpartition(".")[2]
    if last.startswith("x_"):
        return None, last[2:]
    parts = last.split("ǁ")
    return (parts[1], parts[2]) if len(parts) == 3 and parts[0] == "x" else None


def mutant_in_ranges(key: str, spans: dict | None, ranges: list[tuple[int, int]]) -> bool:
    """Whether the function a mutant belongs to has a definition that overlaps one of the changed `ranges`. A
    mutant whose function cannot be found stays in: it is not known to be unchanged."""
    function = mutant_function(key)
    if spans is None or function is None or function not in spans:
        return True
    return any(overlaps(span, r) for span in spans[function] for r in ranges)


def mutmut_mutant_names(
    mutants_dir: Path, files: list[str], *, whole: set[str], ranges: dict[str, list[tuple[int, int]]], project: Path
) -> list[str]:
    """The exact names of the mutants to run, from the meta files of `files` (project-relative sources). A file in
    `whole` gives all its mutants; any other gives those of the functions that overlap its changed line `ranges`.
    A meta lists only its own file's mutants, so a package's `__init__.py` never selects its submodules' mutants,
    which a name glob would (fnmatch's `*` spans dots: `pkg.x_*` matches `pkg.x_utils.x_f__mutmut_1`)."""
    names: list[str] = []
    for rel, meta in read_mutmut_metas(mutants_dir, files).items():
        keys = list(_expect(meta.get("exit_code_by_key"), dict, f"`exit_code_by_key` of {rel}"))
        if rel in whole:
            names += keys
            continue
        source = project / rel
        spans = python_function_spans(source.read_text(encoding="utf-8", errors="replace")) if source.is_file() else None
        names += [k for k in keys if mutant_in_ranges(k, spans, ranges.get(rel, []))]
    return names


def _line(text: str) -> str:
    return " ".join(text.split())


def _expect(value, kind: type, what: str):
    if not isinstance(value, kind):
        raise ResultError(f"{what} is not a {kind.__name__}")
    return value


def _optional_line(where, what: str) -> int | None:
    """`where["start"]["line"]` of a span or location; None when the tool left it out."""
    if where is None:
        return None
    start = _expect(where, dict, what).get("start")
    if start is None:
        return None
    line = _expect(start, dict, f"the start of {what}").get("line")
    if line is not None and (isinstance(line, bool) or not isinstance(line, int)):
        raise ResultError(f"the line of {what} is not an integer")
    return line


def parse_cargo_mutants(outcomes: dict, only: set[str] | None = None) -> Result:
    """outcomes.json: each outcome is a Baseline or a {"Mutant": {...}} scenario with a summary."""
    res = Result()
    for outcome in _expect(_expect(outcomes, dict, "outcomes.json").get("outcomes"), list, "outcomes.json `outcomes`"):
        scenario = _expect(outcome, dict, "an outcome").get("scenario")
        if scenario == "Baseline":
            continue
        if not isinstance(scenario, dict) or "Mutant" not in scenario:
            raise ResultError("an outcome is neither the Baseline nor a Mutant scenario")
        mutant = _expect(scenario["Mutant"], dict, "a mutant")
        path = _expect(mutant.get("file", ""), str, "the file of a mutant")
        if only is not None and path not in only:
            continue
        summary = outcome.get("summary")
        if summary == "CaughtMutant":
            res.killed += 1
        elif summary == "Timeout":
            res.timeout += 1
        elif summary == "MissedMutant":
            res.survived += 1
            name = _line(_expect(mutant.get("name", ""), str, f"the name of a mutant of {path}"))
            text = (
                name.split(": ", 1)[1] if ": " in name else f"{mutant.get('genre', 'mutant')} -> {mutant.get('replacement', '')}"
            )
            res.survivors.append(Survivor(path, _optional_line(mutant.get("span"), f"the span of a mutant of {path}"), text))
    return res


def parse_mutmut(metas: dict[str, dict], only: set[str] | None = None) -> Result:
    """metas: source path -> the JSON of its `mutants/<path>.meta` (exit codes and source spans per mutant).
    mutmut always writes `exit_code_by_key`, so a meta without it is not a result."""
    res = Result()
    for path, meta in metas.items():
        if only is not None and path not in only:
            continue
        codes = _expect(meta.get("exit_code_by_key"), dict, f"`exit_code_by_key` of {path}")
        spans = _expect(meta.get("source_span_by_key", {}), dict, f"`source_span_by_key` of {path}")
        for key, code in codes.items():
            if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
                raise ResultError(f"the exit code of {key} in {path} is not an integer")
            if code in MUTMUT_KILLED:
                res.killed += 1
            elif code in MUTMUT_TIMEOUT:
                res.timeout += 1
            elif code in MUTMUT_SURVIVED:
                res.survived += 1
                span = spans.get(key)
                line = None
                if span is not None:
                    span = _expect(span, list, f"the source span of {key} in {path}")
                    line = span[0] if span and isinstance(span[0], int) and not isinstance(span[0], bool) else None
                    if span and line is None:
                        raise ResultError(f"the source span of {key} in {path} does not start with a line")
                res.survivors.append(Survivor(path, line, f"{key} (mutmut show {key})"))
    return res


def mutmut_meta_sources(mutants_dir: Path, project: Path, source_paths: list[str]) -> list[str]:
    """Project-relative sources of the metas under `mutants_dir` that belong to this run: a `.py.meta` of a
    Python file that exists under one of the configured source paths. mutmut copies every other file of a source
    path (a `data.meta` asset), and a retained directory keeps the metas of sources no longer configured."""
    found = []
    for meta in mutants_dir.rglob("*.py.meta"):
        rel = meta.relative_to(mutants_dir).as_posix().removesuffix(".meta")
        in_paths = any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in source_paths)
        if in_paths and (project / rel).is_file():
            found.append(rel)
    return sorted(found)


def read_mutmut_metas(mutants_dir: Path, only: list[str]) -> dict[str, dict]:
    """Source path (relative to the project) -> the meta of each file in `only` that has one. A file without a
    meta has no mutants. A meta that is not a JSON object is an error."""
    metas = {}
    for rel in sorted(set(only)):
        meta = mutants_dir / f"{rel}.meta"
        if not meta.is_file():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ResultError(f"{meta.name} is not valid JSON: {exc}") from exc
        metas[rel] = _expect(data, dict, f"{meta.name}")
    return metas


def load_result(
    tool: str, root_dir: Path, out_dir: Path, only: set[str] | None, mutants_dir: str, source_paths: list[str]
) -> Result | None:
    """The parsed result, or None when the tool left no result file. Raises OSError or ValueError for a file
    that cannot be read as the tool's report. `mutants_dir` and `source_paths` are mutmut's, relative to the
    project; a release run reads the metas of the Python sources under `source_paths` (mutmut_meta_sources)."""
    if tool == "cargo-mutants":
        for candidate in (out_dir / "mutants.out" / "outcomes.json", root_dir / "mutants.out" / "outcomes.json"):
            if candidate.is_file():
                return parse_cargo_mutants(json.loads(candidate.read_text(encoding="utf-8")), only)
        return None
    mutants = root_dir / mutants_dir
    if not mutants.is_dir():
        return None
    rels = mutmut_meta_sources(mutants, root_dir, source_paths) if only is None else sorted(only)
    metas = read_mutmut_metas(mutants, rels)
    return parse_mutmut(metas, only)


def verdict(res: Result | None, tool_ok: bool, gate: bool, min_score: float, truncated: bool = False) -> str:
    """error: no usable run, or a truncated release run. empty: nothing to score. fail: only under gate and below min-score."""
    if res is None or not tool_ok or truncated:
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
        raise CiwfError(f"tool must be cargo-mutants or mutmut, not '{tool}'")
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


def cmd_base() -> int:
    """The one comparison base of a pull request: the merge base of the event's base commit and HEAD. The workflow
    gives it to actions/changed-files as `base-sha`, and prepare takes it from CIWF_BASE, so the file list and
    the patch describe the same change. An unresolvable base leaves the output empty; prepare reports it."""
    try:
        base = diff_base(gha.env("CIWF_EVENT"), gha.env("CIWF_PR_BASE"), gha.env("CIWF_PUSH_BEFORE"))
    except RunError as exc:
        gha.annotate("warning", f"mutation: the comparison base could not be resolved. {exc}")
        return 0
    gha.write_outputs({"sha": base})
    print(f"comparison base: {base}")
    return 0


def pr_scope(tool: str, root: str) -> tuple[str, list[str], list[str], dict[str, list[tuple[int, int]]]]:
    """(base, sources, covered, ranges) of a pull request. base: the comparison base from cmd_base, which
    `git diff <base> HEAD` starts from. sources: the changed sources, and the sources covered by a test the change
    touches or deletes. covered: the sources mutated whole: those that only a test brings in, any source a touched
    test covers, and a Rust source whose inline `#[cfg(test)] mod` the change edits. ranges: for mutmut, the
    changed head lines of each other source. Paths are relative to root."""
    if gha.env("CIWF_CHANGED_OUTCOME") == "failure":
        raise RunError("actions/changed-files failed, so the changed files are unknown. See its log.")
    try:
        changed = json.loads(gha.env("CIWF_CHANGED", "[]") or "[]")
    except json.JSONDecodeError as exc:
        raise RunError(f"the changed-files list is not JSON: {exc}") from exc
    if not isinstance(changed, list) or not all(isinstance(p, str) for p in changed):
        raise RunError("the changed-files list is not a JSON array of paths")
    base = gha.env("CIWF_BASE")
    if not base:
        raise RunError("the comparison base is unknown, so the change is unknown. See the log of the base step.")
    try:
        gone = deleted_files(base)
    except OSError as exc:
        raise RunError(f"could not list the deleted files: {exc}") from exc
    touched = {rel for path in [*changed, *gone] if (rel := gha.to_root(path, root)) is not None}
    tests = read_tests(sorted(t for t in touched if is_test(t, tool)), root, base)
    covered = set(covered_sources(tool, tests, Path(root)))
    sources = changed_sources(changed, tool, root)
    if tool == "cargo-mutants":
        covered |= set(inline_tested_sources(sources, root, base))
    ranges = {}
    if tool == "mutmut":
        for rel in sources:
            if rel not in covered:
                ranges[rel] = [h.new_touched() for h in file_hunks(base, gha.from_root(rel, root))]
    return base, sorted(set(sources) | covered), sorted(covered), ranges


def prepare(tool: str, mode: str, root: str, gate: bool, work: Path) -> int:
    version = gha.env("CIWF_TOOL_VERSION")
    override = gha.env("CIWF_COMMAND")
    mutants_dir = mutmut_mutants_dir(Path(root)) if tool == "mutmut" else ""
    source_paths = mutmut_source_paths(Path(root)) if tool == "mutmut" else []
    outputs = {"skip": "false"}
    notes: list[str] = []
    base, files, covered, ranges = "", [], [], {}
    if mode == "pr":
        base, files, covered, ranges = pr_scope(tool, root)
        if covered:
            shown = ", ".join(f"`{cell(s)}`" for s in covered[:MAX_COVERED_LISTED])
            more = f" and {len(covered) - MAX_COVERED_LISTED} more" if len(covered) > MAX_COVERED_LISTED else ""
            notes.append(f"Mutated whole, because a test the change touches or deletes covers them: {shown}{more}.")
        if not files:
            notes.insert(
                0, f"No changed {tool} sources, and none that a changed test covers, under `{root}`, so nothing was mutated."
            )
            report(tool, mode, Result(), "empty", notes, where=root, gate=gate, extra=outputs | {"skip": "true"})
            print("no sources for this tool in the change; nothing to mutate")
            return 0
    argv = build_command(
        tool,
        mode,
        version=version,
        out_dir=str(work / "cargo-out"),
        diff_path=str(work / "changes.diff"),
        uv_lock=(Path(root) / "uv.lock").is_file(),
        workspace=tool == "cargo-mutants" and cargo_workspace_root(Path(root)),
    )
    plan = {
        "tool": tool,
        "mode": mode,
        "root": root,
        "argv": argv,
        "override": override,
        "files": files,
        "covered": covered,
        "notes": notes,
        "base": base,
        "mutants-dir": mutants_dir,
        "source-paths": source_paths,
        "ranges": ranges,
        "diff": str(work / "changes.diff"),
        "out-dir": str(work / "cargo-out"),
        "minutes": int(gha.env("CIWF_MINUTES", str(DEFAULT_MINUTES[mode]))),
    }
    (work / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    outputs["cargo-tools"] = merge_tools(
        gha.env("CIWF_SETUP_CARGO_TOOLS"), f"cargo-mutants@{version}" if tool == "cargo-mutants" else ""
    )
    outputs["install-dirs"] = gha.env("CIWF_SETUP_INSTALL_DIRS") or json.dumps([root])
    gha.write_outputs(outputs)
    shown = ["bash", "-c", "<command input>"] if override else argv
    print("command: " + shlex.join(shown) + (f"  ({len(files)} source file(s))" if mode == "pr" else ""))
    return 0


def clear_stale(tool: str, root_dir: Path, out_dir: Path, mutants_dir: str = "") -> None:
    """A result left by an earlier run (a re-run on the same runner, a reused workspace) must not pass for this
    one. mutmut also skips the mutants its metas already scored, so its mutants_dir starts empty. That
    directory must lie inside the project and hold no tracked file: a mistaken setting never deletes sources."""
    for d in {"cargo-mutants": [out_dir / "mutants.out", root_dir / "mutants.out"]}.get(tool, []):
        shutil.rmtree(d, ignore_errors=True)
    if tool != "mutmut" or not mutants_dir:
        return
    target = (root_dir / mutants_dir).resolve()
    if target == root_dir or root_dir not in target.parents:
        raise RunError(f"mutants_dir `{mutants_dir}` is not a directory inside the project")
    tracked = subprocess.run(["git", "ls-files", "--", str(target)], cwd=root_dir, capture_output=True, text=True, check=False)
    if tracked.returncode != 0:
        why = " ".join(tracked.stderr.split())
        raise RunError(f"git ls-files failed ({why}), so the run does not clear mutants_dir `{mutants_dir}`")
    if tracked.stdout.strip():
        raise RunError(f"mutants_dir `{mutants_dir}` holds tracked files, so the run does not clear it")
    if target.exists():
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise RunError(f"the stale mutants_dir `{mutants_dir}` could not be removed: {exc}") from exc


def no_mutants_is_empty(tool: str, override: str, rc: int) -> bool:
    """cargo-mutants 27.1.0 exits 0 without a result directory when it finds no mutant (src/lab.rs), whether
    --in-diff matched none (a comment-only change) or the project has none. That is an empty run, but only for
    the default command: a custom one must leave its report."""
    return tool == "cargo-mutants" and not override and rc == 0


class NoMutantRun(Exception):
    """The time box ended a mutmut pull request run before any named mutant ran."""


def run_mutmut_pr(plan: dict, root_dir: Path, env: dict[str, str], started: float | None) -> int:
    """mutmut in two phases, because only its meta files name the mutants of one file exactly. Phase one
    generates the mutants and collects the test statistics, then stops: no mutant has MUTMUT_NO_MUTANT as its
    name. Phase two runs the mutants named in the metas of the changed and covered files: all of a covered file's,
    and those of the functions that overlap the changed lines of the others. The exit code is phase two's.
    0 with no phase two when those files have no mutants. When the time box ends phase one, or leaves too little
    for phase two, no mutant ran: NoMutantRun, never a partial score of stale metas.
    Phase one must end the way mutmut ends a run that selects nothing: exit 1 and its "nothing matches"
    message. Any other end is a failed generation or statistics run, and its exit code is the result (a 0 becomes 1)."""
    argv = plan["argv"]
    seconds = tool_seconds(plan["minutes"], started, time.time())
    errors = work_dir() / "mutmut-generate.stderr"
    rc = gha.run(time_boxed([*argv, MUTMUT_NO_MUTANT], seconds), cwd=str(root_dir), env=env, stderr=str(errors))
    shown = errors.read_text(encoding="utf-8", errors="replace") if errors.is_file() else ""
    print(shown, end="", file=sys.stderr)
    if rc in TIMED_OUT:
        raise NoMutantRun("The time box ended mutmut's generation and statistics run, so no mutant ran.")
    if rc != 1 or MUTMUT_NOTHING_MATCHES not in shown:
        return rc or 1
    names = mutmut_mutant_names(
        root_dir / plan["mutants-dir"],
        plan["files"],
        whole=set(plan["covered"]),
        ranges={rel: [tuple(r) for r in found] for rel, found in plan["ranges"].items()},
        project=root_dir,
    )
    if not names:
        return 0
    seconds = tool_seconds(plan["minutes"], started, time.time())
    if seconds < MIN_TOOL_SECONDS:
        raise NoMutantRun(
            f"mutmut's generation and statistics run left {max(seconds, 0)} s of the time box, under the "
            f"{MIN_TOOL_SECONDS} s a mutant run needs, so no mutant ran."
        )
    return gha.run(time_boxed([*argv, *names], seconds), cwd=str(root_dir), env=env)


def cmd_run() -> int:
    work = work_dir()
    plan = read_json(work / "plan.json", None)
    if not plan:
        raise CiwfError("no mutation plan: the prepare step did not run")
    tool, mode, root, override = plan["tool"], plan["mode"], plan["root"], plan["override"]
    root_dir, out_dir = Path(root).resolve(), Path(plan["out-dir"])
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
            diff = rust_diff(plan["base"], root, plan["files"], plan["covered"], where)
        except (OSError, subprocess.CalledProcessError) as exc:
            return stop(f"git diff against {plan['base']} failed: {_line(str(getattr(exc, 'stderr', '') or exc))}")
        Path(plan["diff"]).write_text(diff, encoding="utf-8")
        if not diff.strip():
            report(tool, mode, Result(), "empty", [*notes, "The diff holds no Rust change."], where=where, gate=gate)
            return 0
    try:
        clear_stale(tool, root_dir, out_dir, plan["mutants-dir"])
    except RunError as exc:
        return stop(str(exc))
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
    if override:
        rc = gha.run(time_boxed(["bash", "-c", override], seconds), cwd=root, env=env)
    elif tool == "mutmut" and mode == "pr":
        try:
            rc = run_mutmut_pr(plan, root_dir, env, started)
        except NoMutantRun as exc:
            return stop(str(exc))
        except (OSError, ValueError) as exc:
            return stop(f"The mutmut mutants could not be listed: {exc}")
    else:
        rc = gha.run(time_boxed(plan["argv"], seconds), cwd=root, env=env)
    truncated = rc in TIMED_OUT
    tool_ok = truncated or rc in OK_EXIT[tool]
    # A partial release run scores only the mutants that finished, so it cannot stand for the whole project.
    incomplete_release = truncated and mode == "release"
    if incomplete_release:
        notes.append(
            "The time box ended the release run before every mutant finished. The counts cover the mutants that finished."
        )
    elif truncated:
        notes.append("The time box ended the run. The score covers the mutants that finished.")
    elif not tool_ok:
        notes.append(f"{tool} exited {rc}.")
    # cargo-mutants' diff already scopes its run, and it names files from the workspace root.
    only = set(plan["files"]) if mode == "pr" and tool != "cargo-mutants" else None
    try:
        res = load_result(tool, root_dir, out_dir, only, plan["mutants-dir"], plan["source-paths"]) if tool_ok else None
    except (OSError, ValueError) as exc:
        res, tool_ok = None, False
        notes.append(f"The {tool} result could not be read: {exc}")
    if tool_ok and res is None:
        if no_mutants_is_empty(tool, override, rc):
            res = Result()
            notes.append("cargo-mutants found no mutant to run.")
        else:
            notes.append(f"{tool} left no result file.")
    report(
        tool,
        mode,
        res,
        verdict(res, tool_ok, gate, min_score, incomplete_release),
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


COMMANDS = {"plan": cmd_plan, "base": cmd_base, "prepare": cmd_prepare, "run": cmd_run, "gate": cmd_gate}


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) == 2 else ""
    if arg not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.mutation {{{','.join(COMMANDS)}}}")
    return COMMANDS[arg]()


if __name__ == "__main__":
    gha.run_main(main)
