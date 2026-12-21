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

import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

TOOLS = ("cargo-mutants", "stryker", "mutmut")
MODES = ("pr", "nightly", "auto")

# mutation.yml sets the job timeout to the same defaults.
DEFAULT_MINUTES = {"pr": 15, "nightly": 180}
# Install, cache restore and the summary take time outside the tool's run.
RESERVE_MINUTES = 5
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


def budget_seconds(minutes: int) -> int:
    """How long the tool may run: the job timeout less the reserve, never under one minute."""
    return max(60, (minutes - RESERVE_MINUTES) * 60)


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


def diff_args(base: str) -> list[str]:
    """git diff of the Rust sources against base, paths relative to the directory it runs in."""
    return ["diff", "--no-color", "--relative", base, "HEAD", "--", "*.rs"]


def stryker_patterns(files: list[str]) -> tuple[list[str], list[str]]:
    """(--mutate patterns, skipped files). A pattern is a glob and the option splits on commas,
    so glob characters are escaped and a name with a comma is skipped."""
    patterns, skipped = [], []
    for f in files:
        if "," in f:
            skipped.append(f)
        else:
            patterns.append(re.sub(r"([*?\[\]{}()!+@\\])", r"\\\1", f))
    return patterns, skipped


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


def mutmut_globs(files: list[str]) -> tuple[list[str], list[str]]:
    """(mutant-name globs, skipped files). `src/pkg/mod.py` names its mutants `pkg.mod.x_...`."""
    globs, skipped = [], []
    for f in files:
        dotted = f.removesuffix(".py").replace("/", ".").removeprefix("src.").removesuffix(".__init__")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", dotted):
            globs.append(f"*{dotted}.*")
        else:
            skipped.append(f)
    return globs, skipped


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
) -> tuple[list[str], list[str]]:
    """(argv, skipped files). pr scopes the run to files; nightly runs the whole project."""
    pr = mode == "pr"
    if tool == "cargo-mutants":
        argv = ["cargo-mutants", "mutants", "--output", out_dir, "--timeout", "300", "--no-shuffle"]
        return (argv + ["--in-diff", diff_path] if pr else argv), []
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
        skipped: list[str] = []
        if pr:
            patterns, skipped = stryker_patterns(files)
            argv += ["--mutate", ",".join(patterns)]
        else:
            argv += ["--incremental", "--incrementalFile", state_path]
        return argv, skipped
    if tool == "mutmut":
        argv = ["uv", "run", *(["--frozen"] if uv_lock else []), "--with", f"mutmut=={version}", "mutmut", "run"]
        if not pr:
            return argv, []
        globs, skipped = mutmut_globs(files)
        return argv + globs, skipped
    raise CiwfError(f"tool must be cargo-mutants, stryker or mutmut, not '{tool}'")


def _line(text: str) -> str:
    return " ".join(text.split())


def parse_cargo_mutants(outcomes: dict, only: set[str] | None = None) -> Result:
    """outcomes.json: each outcome is a Baseline or a {"Mutant": {...}} scenario with a summary."""
    res = Result()
    for outcome in outcomes.get("outcomes", []):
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
    for path, data in (report.get("files") or {}).items():
        if only is not None and path not in only:
            continue
        for m in data.get("mutants", []):
            status = m.get("status")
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
        spans = meta.get("source_span_by_key") or {}
        for key, code in (meta.get("exit_code_by_key") or {}).items():
            if code in MUTMUT_KILLED:
                res.killed += 1
            elif code in MUTMUT_TIMEOUT:
                res.timeout += 1
            elif code in MUTMUT_SURVIVED:
                res.survived += 1
                span = spans.get(key)
                res.survivors.append(Survivor(path, span[0] if span else None, f"{key} (mutmut show {key})"))
    return res


def read_mutmut_metas(mutants_dir: Path) -> dict[str, dict]:
    metas = {}
    for meta in sorted(mutants_dir.rglob("*.meta")):
        rel = meta.relative_to(mutants_dir).as_posix().removesuffix(".meta")
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            metas[rel] = data
    return metas


def load_result(tool: str, root_dir: Path, out_dir: Path, only: set[str] | None) -> Result | None:
    """The parsed result, or None when the tool left no result file."""
    if tool == "cargo-mutants":
        for candidate in (out_dir / "mutants.out" / "outcomes.json", root_dir / "mutants.out" / "outcomes.json"):
            if candidate.is_file():
                return parse_cargo_mutants(json.loads(candidate.read_text(encoding="utf-8")), only)
        return None
    if tool == "stryker":
        report = root_dir / "reports" / "mutation" / "mutation.json"
        return parse_stryker(json.loads(report.read_text(encoding="utf-8")), only) if report.is_file() else None
    mutants = root_dir / "mutants"
    metas = read_mutmut_metas(mutants) if mutants.is_dir() else {}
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
    if res is not None:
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
    min_score = float(gha.env("CIWF_MIN_SCORE", "80") or 80)
    if not 0 <= min_score <= 100:
        raise CiwfError(f"min-score must be between 0 and 100, not {min_score}")
    gha.normalize_root(gha.env("CIWF_ROOT", "."))
    gha.write_outputs({"mode": mode, "minutes": str(minutes)})
    print(f"mutation: {tool}, {mode} mode, {minutes} min job, {budget_seconds(minutes)} s for the tool, gate {str(gate).lower()}")
    return 0


def merge_tools(*lists: str) -> str:
    """Comma lists of taiki-e tools joined, empty entries dropped."""
    return ",".join(t.strip() for tools in lists for t in tools.split(",") if t.strip())


def tool_state(tool: str, root: str, work: Path) -> tuple[str, str]:
    """(incremental state path, its cache key prefix). Only Stryker and mutmut keep state; cargo-mutants has none."""
    if tool == "stryker":
        return str(work / "stryker-incremental.json"), "stryker"
    if tool == "mutmut":
        return os.path.normpath(os.path.join(root, "mutants")), "mutmut"
    return "", ""


def cmd_prepare() -> int:
    mode, tool = gha.env("CIWF_MODE"), gha.env("CIWF_TOOL")
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    version = gha.env("CIWF_TOOL_VERSION")
    override = gha.env("CIWF_COMMAND")
    work = work_dir()
    work.mkdir(parents=True, exist_ok=True)
    state_path, state_name = tool_state(tool, root, work)
    outputs = {"skip": "false", "state-path": state_path if mode == "nightly" else "", "state-key": state_name}
    notes: list[str] = []
    files: list[str] = []
    diff_path = work / "changes.diff"
    if mode == "pr":
        try:
            changed = json.loads(gha.env("CIWF_CHANGED", "[]") or "[]")
        except json.JSONDecodeError as exc:
            raise CiwfError(f"the changed-files list is not JSON: {exc}") from exc
        if not isinstance(changed, list):
            raise CiwfError("the changed-files list must be a JSON array")
        files = changed_sources(changed, tool, root)
        if tool == "cargo-mutants" and files:
            base = gha.env("CIWF_BASE_SHA") or "HEAD~1"
            diff = gha.git(*diff_args(base), cwd=root)
            diff_path.write_text(diff, encoding="utf-8")
            if not diff.strip():
                files = []
        if not files:
            outputs |= {"skip": "true", "verdict": "empty", "score": "", "survived": "0", "results": "{}"}
            gha.write_outputs(outputs)
            gha.write_summary(
                f"### mutation: empty ({tool}, pr)\n\nNo changed {tool} sources under `{root}`, so nothing was mutated."
            )
            print("no changed sources for this tool; nothing to mutate")
            return 0
    package_json = read_json(Path(root) / "package.json", {}) if tool == "stryker" else {}
    argv, skipped = build_command(
        tool,
        mode,
        files,
        version=version,
        out_dir=str(work / "cargo-out"),
        diff_path=str(diff_path),
        state_path=state_path,
        package_json=package_json if isinstance(package_json, dict) else {},
        uv_lock=(Path(root) / "uv.lock").is_file(),
    )
    if skipped:
        notes.append("Not mutated, the tool cannot name them: " + ", ".join(f"`{cell(s)}`" for s in skipped))
    plan = {
        "tool": tool,
        "mode": mode,
        "root": root,
        "argv": argv,
        "override": override,
        "files": files,
        "notes": notes,
        "diff": str(diff_path),
        "out-dir": str(work / "cargo-out"),
        "state-path": state_path,
        "budget-seconds": budget_seconds(int(gha.env("CIWF_MINUTES", str(DEFAULT_MINUTES[mode])))),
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


def clear_stale(tool: str, root_dir: Path, out_dir: Path) -> None:
    """A result left by an earlier run (a restored cache, a re-run) must not pass for this one."""
    targets = {
        "cargo-mutants": [out_dir / "mutants.out", root_dir / "mutants.out"],
        "stryker": [root_dir / "reports" / "mutation"],
        "mutmut": [],
    }[tool]
    for t in targets:
        shutil.rmtree(t, ignore_errors=True)


def cmd_run() -> int:
    work = work_dir()
    plan = read_json(work / "plan.json", None)
    if not plan:
        raise CiwfError("no mutation plan: the prepare step did not run")
    tool, mode, root = plan["tool"], plan["mode"], plan["root"]
    root_dir, out_dir = Path(root).resolve(), Path(plan["out-dir"])
    gate = gha.env_bool("CIWF_GATE", False)
    min_score = float(gha.env("CIWF_MIN_SCORE", "80") or 80)
    notes: list[str] = list(plan["notes"])
    clear_stale(tool, root_dir, out_dir)
    env = os.environ.copy()
    env |= {
        "CIWF_MUTATION_FILES": json.dumps(plan["files"]),
        "CIWF_MUTATION_DIFF": plan["diff"],
        "CIWF_MUTATION_OUT": plan["out-dir"],
    }
    # The override is a shell line from the caller's own workflow; the file list reaches it only through the environment.
    argv = ["bash", "-c", plan["override"]] if plan["override"] else plan["argv"]
    rc = gha.run(time_boxed(argv, plan["budget-seconds"]), cwd=root, env=env)
    truncated = rc in TIMED_OUT
    tool_ok = truncated or rc in OK_EXIT[tool]
    if truncated:
        notes.append(
            f"The time box ({plan['budget-seconds'] // 60} min) ended the run. The score covers the mutants that finished."
        )
    elif not tool_ok:
        notes.append(f"{tool} exited {rc}.")
    # cargo-mutants names files from its workspace root and its diff already scopes the run.
    only = set(plan["files"]) if mode == "pr" and tool != "cargo-mutants" else None
    try:
        res = load_result(tool, root_dir, out_dir, only) if tool_ok else None
    except (OSError, json.JSONDecodeError) as exc:
        res, tool_ok = None, False
        notes.append(f"The {tool} result could not be read: {exc}")
    if tool_ok and res is None:
        notes.append(f"{tool} left no result file.")
    v = verdict(res, tool_ok, gate, min_score)
    score = res.score() if res else None
    results = {
        "tool": tool,
        "mode": mode,
        "verdict": v,
        "score": None if score is None else round(score, 1),
        "killed": res.killed if res else 0,
        "timeout": res.timeout if res else 0,
        "survived": res.survived if res else 0,
        "truncated": truncated,
        "survivors": [asdict(s) for s in (res.survivors[:MAX_LISTED] if res else [])],
    }
    gha.write_outputs(
        {
            "verdict": v,
            "score": "" if score is None else f"{score:.1f}",
            "survived": str(res.survived if res else 0),
            "results": json.dumps(results, separators=(",", ":")),
        }
    )
    md = summary_markdown(tool, mode, res, v, notes, root)
    gha.write_summary(md)
    print(md)
    if res:
        for s in res.survivors[:MAX_ANNOTATED]:
            gha.annotate("warning", f"Surviving mutant: {s.text}", gha.from_root(s.path, root), s.line)
    if v == "error":
        gha.annotate("error" if gate else "warning", f"mutation: no usable {tool} run. See the log above.")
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
