"""bench.yml: read each benchmark tool's own output, compare base and head, decide the gate (docs/bench.md).

    python -m ciwf.bench plan      # validate the inputs; resolve the command and the base commit
    python -m ciwf.bench run       # run the command in CIWF_WORKDIR; write the normalised results
    python -m ciwf.bench compare    # base against head: regressions, summary, verdict, gate

Every runner is reduced to `{benchmark name: {"value", "unit"}}`, lower is better: wall-time tools to
nanoseconds (the median), gungraun to instructions (Ir under Valgrind). Only instruction counts may
gate, and only for benchmarks whose name has a segment that starts with `gating`. CodSpeed is not a runner
here: it has its own workflow, codspeed.yml.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

RUNNERS = ("criterion", "gungraun", "pytest-benchmark", "go", "vitest", "hyperfine")
GATE_RUNNERS = ("gungraun",)  # instruction counts; the others measure wall time
MIN_GATE_THRESHOLD_PCT = 5.0
GATING_PREFIX = "gating"
GUNGRAUN_SUMMARY_VERSION = "7"  # gungraun 0.20
ROWS_SHOWN = 40
ZERO_SHA = "0" * 40

DEFAULT_COMMANDS = {
    "criterion": "cargo bench",
    "gungraun": "cargo bench",
    "pytest-benchmark": 'uv run --with "pytest-benchmark=={pytest_benchmark}" pytest --benchmark-only --benchmark-json "$CIWF_BENCH_OUT/pytest-benchmark.json"',
    "go": "go test -run '^$' -bench . -count 5 ./...",
    "vitest": 'npx --no-install vitest bench --run --reporter=json --outputFile "$CIWF_BENCH_OUT/vitest.json"',
}


# --- Inputs ---------------------------------------------------------------------------------------


def parse_threshold(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise CiwfError(f"threshold-pct must be a number, not '{text}'") from None
    if not math.isfinite(value) or value <= 0:
        raise CiwfError(f"threshold-pct must be above 0, not '{text}'")
    return value


def base_sha(event: str, pr_base: str, merge_group_base: str, push_before: str) -> str:
    """The commit `compare: base` benchmarks first: the PR or merge group base, or the push's previous tip."""
    sha = {"pull_request": pr_base, "merge_group": merge_group_base, "push": push_before}.get(event, "")
    return "" if sha == ZERO_SHA else sha


def locked_gungraun(cargo_lock: str) -> str:
    """The `gungraun` library version a Cargo.lock pins, or "" when it is not locked."""
    m = re.search(r'^name = "gungraun"\nversion = "([^"]+)"', cargo_lock, re.MULTILINE)
    return m.group(1) if m else ""


def gungraun_version(cargo_lock: str) -> str:
    """The version gungraun-runner must have: the one the project locks."""
    version = locked_gungraun(cargo_lock)
    if not version:
        raise CiwfError("gungraun is not in Cargo.lock: add it as a dev-dependency and commit the lockfile")
    return version


def identity(*parts: str) -> str:
    """Eight hex digits that tell apart inputs a readable slug would merge (`a/b` and `a-b`)."""
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:8]


def base_cargo_lock(sha: str, root: str) -> str:
    """Cargo.lock as the base commit has it, or "" when the commit or the file is not there."""
    try:
        return gha.git("show", f"{sha}:{gha.from_root('Cargo.lock', root)}")
    except (subprocess.CalledProcessError, OSError):
        return ""


def plan(env: dict[str, str]) -> dict[str, str]:
    """Validate the inputs and resolve what the workflow runs. A refusal is a CiwfError."""
    runner, compare = env["runner"], env["compare"]
    if runner not in RUNNERS:
        raise CiwfError(f"runner must be one of {', '.join(RUNNERS)}, not '{runner}'")
    if compare not in ("base", "baseline"):
        raise CiwfError(f"compare must be base or baseline, not '{compare}'")
    threshold = parse_threshold(env["threshold"])
    gate = env["gate"] == "true"
    if gate and runner not in GATE_RUNNERS:
        raise CiwfError(
            f"gate: true is not allowed for {runner}: it measures wall time, which is too noisy to gate on a shared "
            f"or pool runner. Only gungraun counts instructions. Run {runner} report-only."
        )
    if gate and threshold < MIN_GATE_THRESHOLD_PCT:
        raise CiwfError(f"threshold-pct must be at least {MIN_GATE_THRESHOLD_PCT:g} when gate is true, not {threshold:g}")
    given = env["command"].strip()
    command = given or DEFAULT_COMMANDS.get(runner, "")
    if not command:
        raise CiwfError(f"{runner} has no default command: set `command`")
    if compare == "baseline" and env["cache"] != "true":
        raise CiwfError("compare: baseline keeps the baseline in the Actions cache, so it needs cache: true")
    slug = gha.slug(env["root"])
    out = {
        "command": command.replace("{pytest_benchmark}", env["pytest_benchmark_version"]),
        # One baseline series per runner, root and command. The artifact name is unique per invocation: two
        # calls with the same inputs in one workflow run would otherwise upload the same name.
        "baseline-id": f"{runner}-{slug}-{identity(runner, env['root'], given)}",
        "artifact-id": f"{runner}-{slug}-{secrets.token_hex(4)}",
    }
    if compare == "base":
        sha = base_sha(env["event"], env["pr_base"], env["merge_group_base"], env["push_before"])
        # The first push of a branch has no previous tip, and a merge group can lack a merge base: benchmark the
        # head and say there is no baseline. A gate that cannot compare must not pass.
        if not sha and env["event"] == "merge_group" and gate:
            raise CiwfError("gate: true, but there is no merge base of the merge group and its base branch to compare with")
        if not sha and env["event"] not in ("push", "merge_group"):
            raise CiwfError("compare: base needs a pull_request, merge_group or push event; use compare: baseline")
        out["base-sha"] = sha
    if runner == "gungraun":
        lock = Path(env["root"]) / "Cargo.lock"
        out["gungraun-version"] = gungraun_version(lock.read_text(encoding="utf-8") if lock.is_file() else "")
        # The base commit may lock another gungraun, and its benchmarks need that runner.
        out["base-gungraun-version"] = locked_gungraun(env["base_cargo_lock"]) if out.get("base-sha") else ""
    return out


# --- Tool output -> {name: {"value", "unit"}} -----------------------------------------------------


def metric(value: float, unit: str) -> dict:
    """A result value. A string, a boolean or a non-finite number is a ValueError: the file is malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"not a finite number: {value!r}")  # noqa: TRY004 (callers catch ValueError)
    try:
        number = float(value)  # an integer beyond the float range overflows here
    except OverflowError:
        raise ValueError("not a finite number: too large") from None
    if not math.isfinite(number):
        raise ValueError(f"not a finite number: {value!r}")
    return {"value": number, "unit": unit}


def read_json(path: Path, unreadable: list[str] | None = None):
    """The parsed file, or None. A file that cannot be read is named in `unreadable`, so a run whose
    results are unreadable is told apart from one that measured nothing."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        gha.annotate("warning", f"cannot read {path.name}: {exc}")
        if unreadable is not None:
            unreadable.append(f"{path.name}: {exc}")
        return None
    if not isinstance(data, dict):
        if unreadable is not None:
            unreadable.append(f"{path.name}: not a JSON object")
        return None
    return data


def note_unreadable(path: Path, problem: str, unreadable: list[str] | None) -> None:
    """Warn about a result file this block cannot use, and record it so the run is not taken for an empty one."""
    gha.annotate("warning", f"{path.name}: {problem}")
    if unreadable is not None:
        unreadable.append(f"{path.name}: {problem}")


def target_dir(workdir: Path) -> Path:
    """Cargo resolves a relative CARGO_TARGET_DIR against the directory it runs in, which is the side's workdir."""
    return workdir / (os.environ.get("CARGO_TARGET_DIR") or "target")


def parse_criterion(directory: Path, unreadable: list[str] | None = None) -> dict[str, dict]:
    """<target>/criterion/**/new/estimates.json: the median in ns, named by the sibling benchmark.json full_id."""
    out: dict[str, dict] = {}
    for est in sorted((directory / "criterion").glob("**/new/estimates.json")):
        data = read_json(est, unreadable)
        info = read_json(est.with_name("benchmark.json"))
        if data is None:
            continue
        if not isinstance(info, dict):
            info = {}
        try:
            value = data["median"]["point_estimate"]
        except (KeyError, TypeError):
            continue
        name = info.get("full_id") or est.parent.parent.relative_to(directory / "criterion").as_posix()
        try:
            out[name] = metric(value, "ns")
        except ValueError as exc:
            note_unreadable(est, f"malformed median ({exc})", unreadable)
    return out


def parse_gungraun(directory: Path, unreadable: list[str] | None = None) -> dict[str, dict]:
    """<target>/gungraun/**/summary.json (schema v7, GUNGRAUN_SAVE_SUMMARY=json): total Ir of the first profile that has it."""
    out: dict[str, dict] = {}
    for path in sorted((directory / "gungraun").glob("**/summary.json")):
        data = read_json(path, unreadable)
        if data is None:
            continue
        if data.get("version") != GUNGRAUN_SUMMARY_VERSION:
            note_unreadable(
                path, f"summary schema v{data.get('version')}; this block reads v{GUNGRAUN_SUMMARY_VERSION}", unreadable
            )
            continue
        profiles = data.get("profiles")
        if not isinstance(profiles, list):
            note_unreadable(path, "no `profiles` list", unreadable)
            continue
        try:
            ir = first_instruction_count(profiles)
        except ValueError as exc:
            note_unreadable(path, str(exc), unreadable)
            continue
        if ir is not None:
            name = data.get("module_path") or path.parent.as_posix()
            if data.get("id"):
                name = f"{name}.{data['id']}"
            out[name] = ir
    return out


def first_instruction_count(profiles: list) -> dict | None:
    """The total Ir of the first profile that counts it (another tool's profile has none); None when no
    profile does. Every profile is checked first: one without `data.total.metrics`, or that counts Ir but not
    as a number, is a ValueError, whatever its position."""
    found: dict | None = None
    for profile in profiles:
        try:
            metrics = profile["data"]["total"]["metrics"]
        except (KeyError, TypeError):
            # The v7 schema requires data.total.metrics in every profile: a profile without it is broken,
            # not a tool that has no instruction count.
            raise ValueError("malformed profile (no data.total.metrics)") from None
        if not isinstance(metrics, dict):
            raise ValueError("malformed profile (data.total.metrics is not an object)")  # noqa: TRY004
        if "Ir" not in metrics:
            continue
        try:
            ir = metric(metrics["Ir"]["values"]["new"], "Ir")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"malformed Ir total ({exc!r})") from None
        if found is None:
            found = ir
    return found


def parse_pytest_benchmark(data: dict) -> dict[str, dict]:
    """--benchmark-json: stats.median is in seconds."""
    return {
        b["fullname"]: metric(b["stats"]["median"] * 1e9, "ns")
        for b in data.get("benchmarks") or []
        if "fullname" in b and "median" in (b.get("stats") or {})
    }


def hyperfine_median(result: dict) -> float | None:
    """Wall time in seconds. hyperfine 2 keeps it in summary.time_wall_clock (its primary metric can be another
    one, such as memory); hyperfine 1 had it on the result. A result without wall time has no median here."""
    if "median" in result:
        return result["median"]
    return ((result.get("summary") or {}).get("time_wall_clock") or {}).get("median")


def parse_hyperfine(data: dict) -> dict[str, dict]:
    """--export-json: median wall time in seconds, named by --command-name or the command."""
    out: dict[str, dict] = {}
    for r in data.get("results") or []:
        seconds = hyperfine_median(r)
        if "command" in r and seconds is not None:
            out[r.get("name") or r["command"]] = metric(seconds * 1e9, "ns")
    return out


def relative_to_workdir(file: str, workdir: Path) -> str:
    """The reporter's absolute test file path relative to the side's worktree, so base and head name a file alike."""
    for root in (workdir, workdir.resolve()):
        try:
            return Path(file).relative_to(root).as_posix()
        except ValueError:
            continue
    return file


def parse_vitest(data: dict, workdir: Path) -> dict[str, dict]:
    """--reporter=json: each test's benchmarks[].tasks[], tinybench latency in ms (the shape of vitest 5.1.2's
    TestBenchmark types; untested against a real run). A task is named file > test > benchmark > task: a test's
    `fullName` is only unique within its file. A task read from a stored baseline (`fromStore`) was not
    measured and is skipped."""
    out: dict[str, dict] = {}
    for file in data.get("testResults") or []:
        path = relative_to_workdir(file.get("name") or "", workdir)
        for test in file.get("assertionResults") or []:
            for b in test.get("benchmarks") or []:
                for task in b.get("tasks") or []:
                    latency = task.get("latency") or {}
                    ms = latency.get("p50", latency.get("mean"))
                    if ms is not None and "name" in task and not task.get("fromStore"):
                        name = f"{path} > {test.get('fullName', '')} > {b.get('name', '')} > {task['name']}"
                        out[name] = metric(ms * 1e6, "ns")
    return out


GO_LINE = re.compile(r"^(Benchmark\S*?)(?:-\d+)?\s+\d+\s+([0-9.]+(?:[eE][+-]?\d+)?) ns/op")


def parse_go(text: str) -> dict[str, dict]:
    """`go test -bench` text, as benchstat reads it: ns/op per line, the median over repeated lines (-count)."""
    samples: dict[str, list[float]] = {}
    package = ""
    for line in text.splitlines():
        if line.startswith("pkg: "):
            package = line[5:].strip()
            continue
        m = GO_LINE.match(line)
        if m:
            name = f"{package}.{m.group(1)}" if package else m.group(1)
            samples.setdefault(name, []).append(float(m.group(2)))
    return {name: metric(statistics.median(values), "ns") for name, values in samples.items()}


JSON_PARSERS = {"pytest-benchmark": parse_pytest_benchmark, "hyperfine": parse_hyperfine}


def collect(runner: str, workdir: Path, out_dir: Path) -> tuple[dict[str, dict], list[str]]:
    """The normalised benchmarks and the result files that could not be read."""
    unreadable: list[str] = []
    if runner == "criterion":
        return parse_criterion(target_dir(workdir), unreadable), unreadable
    if runner == "gungraun":
        return parse_gungraun(target_dir(workdir), unreadable), unreadable
    if runner == "go":
        stdout = out_dir / "stdout.txt"
        return (parse_go(stdout.read_text(encoding="utf-8", errors="replace")) if stdout.is_file() else {}), unreadable
    parse = (lambda data: parse_vitest(data, workdir)) if runner == "vitest" else JSON_PARSERS[runner]
    merged: dict[str, dict] = {}
    for path in sorted(out_dir.glob("*.json")):
        data = read_json(path, unreadable)
        if data is None:
            continue
        try:
            merged.update(parse(data))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            note_unreadable(path, f"malformed result ({exc!r})", unreadable)
    return merged, unreadable


def clean(runner: str, workdir: Path, out_dir: Path) -> None:
    """Drop the previous run's output, so a base run never leaks into the head run's results.
    Only the runner's own result directory goes: another runner's `target/` output is not ours to delete."""
    if runner in ("criterion", "gungraun"):
        shutil.rmtree(target_dir(workdir) / runner, ignore_errors=True)
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)


# --- Comparison -----------------------------------------------------------------------------------


def is_gating(name: str) -> bool:
    """A benchmark is marked gating when a segment of its name (split on `::`, `/`, `.`, `>` and spaces) starts with `gating`."""
    return any(seg.startswith(GATING_PREFIX) for seg in re.split(r"[:/.>\s]+", name))


def compare_rows(base: dict[str, dict], head: dict[str, dict], threshold_pct: float) -> list[dict]:
    """One row per benchmark in both runs: change in percent (positive is slower) and its flags."""
    rows = []
    for name in sorted(base.keys() & head.keys()):
        old, new, unit = base[name]["value"], head[name]["value"], head[name]["unit"]
        if old > 0:
            pct = (new - old) / old * 100
        else:
            pct = 0.0 if new == 0 else math.inf
        rows.append(
            {
                "name": name,
                "base": old,
                "head": new,
                "unit": unit,
                "pct": pct,
                "regression": pct >= threshold_pct,
                "improvement": pct <= -threshold_pct,
                "gating": is_gating(name),
            }
        )
    return rows


def evaluate(base: dict[str, dict] | None, head: dict[str, dict] | None, threshold_pct: float, gate: bool) -> dict:
    """verdict: error (no head results), empty (nothing to compare), fail (a regression at or above the
    threshold) or pass. `gate_failed` is true only for a gate that is on and a regression on a gating benchmark."""
    if head is None:
        return {"verdict": "error", "rows": [], "regressions": [], "gate_failed": False, "new": [], "removed": []}
    base = base or {}
    rows = compare_rows(base, head, threshold_pct)
    regressions = [r for r in rows if r["regression"]]
    verdict = "empty" if not rows else "fail" if regressions else "pass"
    return {
        "verdict": verdict,
        "rows": rows,
        "regressions": regressions,
        "gate_failed": gate and any(r["gating"] for r in regressions),
        "new": sorted(head.keys() - base.keys()),
        "removed": sorted(base.keys() - head.keys()),
    }


def fmt_value(value: float, unit: str) -> str:
    if unit == "ns":
        for limit, divisor, suffix in ((1e9, 1e9, "s"), (1e6, 1e6, "ms"), (1e3, 1e3, "µs")):
            if value >= limit:
                return f"{value / divisor:.3g} {suffix}"
        return f"{value:.3g} ns"
    return f"{value:,.0f} {unit}"


def fmt_pct(pct: float) -> str:
    return "new cost" if math.isinf(pct) else f"{pct:+.1f}%"


def render_summary(result: dict, runner: str, threshold_pct: float, gate: bool, note: str = "") -> str:
    lines = [f"### bench ({runner}): {result['verdict']}", ""]
    if note:
        lines += [note, ""]
    rows = sorted(result["rows"], key=lambda r: (-r["regression"], -r["pct"]))
    if rows:
        regressions, improvements = len(result["regressions"]), sum(r["improvement"] for r in rows)
        lines += [
            f"{len(rows)} compared, {regressions} at or above +{threshold_pct:g}%, {improvements} at or below -{threshold_pct:g}%."
            + (" The gate is on for benchmarks marked `gating`." if gate else " Report only: nothing fails."),
            "",
            "| Benchmark | Base | Head | Change | |",
            "|---|---|---|---|---|",
        ]
        for r in rows[:ROWS_SHOWN]:
            flag = ("regression" if r["regression"] else "improvement" if r["improvement"] else "") + (
                " (gating)" if r["gating"] and gate else ""
            )
            lines.append(
                f"| `{r['name']}` | {fmt_value(r['base'], r['unit'])} | {fmt_value(r['head'], r['unit'])} | {fmt_pct(r['pct'])} | {flag.strip()} |"
            )
        if len(rows) > ROWS_SHOWN:
            lines.append(f"\n{len(rows) - ROWS_SHOWN} more rows are in the `bench-*` artifact.")
    for label, names in (("new", result["new"]), ("removed", result["removed"])):
        if names:
            lines += [
                "",
                f"{len(names)} {label} (not compared): "
                + ", ".join(f"`{n}`" for n in names[:10])
                + (" ..." if len(names) > 10 else ""),
            ]
    return "\n".join(lines)


# --- Commands -------------------------------------------------------------------------------------


def _stream(proc: subprocess.Popen, sink) -> int:
    for line in proc.stdout or []:
        sys.stdout.write(line)
        sink.write(line)
    return proc.wait()


def run_command(command: str, workdir: Path, out_dir: Path, extra_env: dict[str, str]) -> int:
    """Run the command in bash, stream its output and keep stdout in out_dir/stdout.txt (the go parser reads it)."""
    env = {**os.environ, **extra_env, "CIWF_BENCH_OUT": str(out_dir)}
    print(f"::group::{command} (in {workdir})", flush=True)
    with (out_dir / "stdout.txt").open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(
            ["bash", "-c", command], cwd=workdir, env=env, stdout=subprocess.PIPE, text=True, errors="replace"
        )
        rc = _stream(proc, sink)
    print("::endgroup::", flush=True)
    print(f"exit {rc}", flush=True)
    return rc


def cmd_plan() -> int:
    keys = {
        "runner": "CIWF_RUNNER",
        "command": "CIWF_COMMAND",
        "compare": "CIWF_COMPARE",
        "threshold": "CIWF_THRESHOLD",
        "gate": "CIWF_GATE",
        "root": "CIWF_ROOT",
        "cache": "CIWF_CACHE",
        "event": "CIWF_EVENT",
        "pr_base": "CIWF_PR_BASE_SHA",
        "merge_group_base": "CIWF_MERGE_GROUP_BASE_SHA",
        "push_before": "CIWF_PUSH_BEFORE_SHA",
        "pytest_benchmark_version": "CIWF_PYTEST_BENCHMARK_VERSION",
    }
    env = {key: gha.env(name) for key, name in keys.items()}
    env["root"] = gha.normalize_root(env["root"])
    sha = base_sha(env["event"], env["pr_base"], env["merge_group_base"], env["push_before"])
    env["base_cargo_lock"] = base_cargo_lock(sha, env["root"]) if sha and env["runner"] == "gungraun" else ""
    gha.write_outputs(plan(env))
    return 0


def cmd_run() -> int:
    """Run one side (CIWF_LABEL: base or head). The step stays green when the tool fails: compare reports it."""
    runner, label = gha.env("CIWF_RUNNER"), gha.env("CIWF_LABEL")
    workdir, results = Path(gha.env("CIWF_WORKDIR")), Path(gha.env("CIWF_RESULTS"))
    if not workdir.is_dir():
        gha.annotate("warning", f"bench {label}: {workdir} does not exist at this commit")
        return 0
    out_dir = results / f"{label}-raw"
    clean(runner, workdir, out_dir)
    extra = {"GUNGRAUN_SAVE_SUMMARY": "json"} if runner == "gungraun" else {}
    rc = run_command(gha.env("CIWF_COMMAND"), workdir, out_dir, extra)
    benchmarks, unreadable = collect(runner, workdir, out_dir)
    if rc != 0:
        gha.annotate("warning", f"bench {label}: the command exited {rc}")
    side = {"rc": rc, "benchmarks": benchmarks, "unreadable": unreadable}
    (results / f"{label}.json").write_text(json.dumps(side, sort_keys=True), encoding="utf-8")
    print(f"bench {label}: {len(benchmarks)} benchmark(s)")
    return 0


def load_side(path: Path) -> tuple[dict[str, dict] | None, str]:
    """The normalised results and why they are missing: (None, reason) when the side did not run, its
    command failed or its results could not be read; (benchmarks, "") otherwise, even when empty."""
    if not path.is_file():
        return None, "missing"
    data = read_json(path)
    if data is None:
        return None, "unreadable"
    if data.get("rc") != 0:
        return None, f"the command exited {data.get('rc')}"
    if data.get("unreadable"):
        return None, "unreadable: " + "; ".join(data["unreadable"])
    return data.get("benchmarks") or {}, ""


def side_note(runner: str, gate: bool, skipped: bool, base: dict | None, head: dict | None, head_reason: str = "") -> str:
    """The line the summary leads with when a side is missing, and the annotation that goes with it."""
    if skipped:
        return "The benchmark tool is not installed on this runner, so nothing ran. See the notice in the install step."
    if head is None:
        level = "error" if gate else "warning"
        if head_reason.startswith("unreadable"):
            gha.annotate(level, f"bench: the {runner} results on the head could not be read ({head_reason})")
            return f"The {runner} results on the head could not be read ({head_reason}). Nothing was compared."
        gha.annotate(level, f"bench: the {runner} command failed or produced no results on the head")
        return "The benchmark command failed on the head commit; see the step log."
    if base is None:
        gha.annotate("notice", "bench: no baseline results, so nothing was compared")
        return "No baseline results: there is no base commit (a first push, or a merge group without a merge base), the base run failed or its results could not be read, or no baseline is stored yet. Nothing was compared."
    if not head:
        gha.annotate("warning", f"bench: {runner} produced no benchmarks")
        return f"The command ran, but {runner} left no results to read."
    if gate and not any(is_gating(n) for n in head):
        gha.annotate(
            "notice",
            f"bench: gate is on, but no benchmark name has a segment starting with '{GATING_PREFIX}', so nothing can fail it",
        )
    return ""


def regression_json(regressions: list[dict]) -> str:
    """pct is null for a benchmark that cost nothing on the base (JSON has no infinity)."""
    keys = ("name", "base", "head", "unit", "gating")
    rows = [{**{k: r[k] for k in keys}, "pct": None if math.isinf(r["pct"]) else r["pct"]} for r in regressions]
    return json.dumps(rows, separators=(",", ":"))


def cmd_compare() -> int:
    runner, threshold, gate = gha.env("CIWF_RUNNER"), parse_threshold(gha.env("CIWF_THRESHOLD")), gha.env_bool("CIWF_GATE")
    results = Path(gha.env("CIWF_RESULTS"))
    head, head_reason = load_side(results / "head.json")
    base, _ = load_side(Path(gha.env("CIWF_BASE_RESULTS") or results / "base.json"))
    result = evaluate(base, head, threshold, gate)
    skipped = gha.env("CIWF_SKIPPED") == "true"
    if skipped:
        result["verdict"] = "empty"
    setup_failed = gha.env("CIWF_SETUP_FAILED") == "true"
    note = side_note(runner, gate, skipped, base, head, head_reason)
    if setup_failed:
        # A tool or dependency that did not install can leave a base that did not run, or an old tool
        # that still measures: the comparison cannot be trusted either way.
        result["verdict"] = "error"
        gha.annotate("error" if gate else "warning", "bench: a setup step (tool install or dependencies) failed; see the job log")
        note = f"A setup step (tool install or dependencies) failed; see the job log. Nothing is trusted or saved. {note}".strip()
    for r in result["regressions"]:
        gha.annotate(
            "warning",
            f"bench regression: {r['name']} {fmt_pct(r['pct'])} ({fmt_value(r['base'], r['unit'])} to {fmt_value(r['head'], r['unit'])})",
        )
    gha.write_summary(render_summary(result, runner, threshold, gate, note))
    # Only a measured, non-empty head may become the next baseline.
    saveable = head is not None and bool(head) and not skipped and not setup_failed
    gha.write_outputs(
        {
            "verdict": result["verdict"],
            "regressions": regression_json(result["regressions"]),
            "saveable": "true" if saveable else "false",
        }
    )
    print(f"bench verdict: {result['verdict']}, {len(result['regressions'])} regression(s)")
    if result["gate_failed"]:
        names = ", ".join(r["name"] for r in result["regressions"] if r["gating"])
        gha.annotate("error", f"bench gate: {names} regressed by at least {threshold:g}%")
    return 1 if result["gate_failed"] or (result["verdict"] == "error" and gate) else 0


def main() -> int:
    commands = {"plan": cmd_plan, "run": cmd_run, "compare": cmd_compare}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise CiwfError(f"usage: python -m ciwf.bench {'|'.join(commands)}")
    return commands[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
