"""bench.yml: read each benchmark tool's own output, compare base and head, decide the gate (docs/bench.md).

    python -m ciwf.bench plan      # validate the inputs; resolve the command and the base commit
    python -m ciwf.bench run       # run the command in CIWF_WORKDIR; write the normalised results
    python -m ciwf.bench compare    # base against head: regressions, summary, verdict, gate

Every runner is reduced to `{benchmark name: {"value", "unit"}}`, lower is better: wall-time tools to
nanoseconds (the median), gungraun to instructions (Ir under Valgrind). Only instruction counts may
gate, and only for benchmarks whose name has a segment that starts with `gating`.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

RUNNERS = ("criterion", "gungraun", "pytest-benchmark", "go", "vitest", "hyperfine", "codspeed")
GATE_RUNNERS = ("gungraun", "codspeed")  # instruction counts; the others measure wall time
NEEDS_COMMAND = ("hyperfine", "codspeed")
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


def gungraun_version(cargo_lock: str) -> str:
    """The `gungraun` library version a Cargo.lock pins. gungraun-runner must be the same version."""
    m = re.search(r'^name = "gungraun"\nversion = "([^"]+)"', cargo_lock, re.MULTILINE)
    if not m:
        raise CiwfError("gungraun is not in Cargo.lock: add it as a dev-dependency and commit the lockfile")
    return m.group(1)


def plan(env: dict[str, str]) -> dict[str, str]:
    """Validate the inputs and resolve what the workflow runs. A refusal is a CiwfError."""
    runner, compare = env["runner"], env["compare"]
    if runner not in RUNNERS:
        raise CiwfError(f"runner must be one of {', '.join(RUNNERS)}, not '{runner}'")
    if compare not in ("base", "artifact"):
        raise CiwfError(f"compare must be base or artifact, not '{compare}'")
    threshold = parse_threshold(env["threshold"])
    gate = env["gate"] == "true"
    if gate and runner not in GATE_RUNNERS:
        raise CiwfError(
            f"gate: true is not allowed for {runner}: it measures wall time, which is too noisy to gate on a shared "
            f"or pool runner. Only gungraun and codspeed (simulation) count instructions. Run {runner} report-only."
        )
    if gate and threshold < MIN_GATE_THRESHOLD_PCT:
        raise CiwfError(f"threshold-pct must be at least {MIN_GATE_THRESHOLD_PCT:g} when gate is true, not {threshold:g}")
    if runner == "codspeed" and env["runner_environment"] != "github-hosted":
        raise CiwfError("codspeed runs on a GitHub-hosted runner only: it needs its own token. Set runs-on to a hosted label.")
    command = env["command"].strip() or DEFAULT_COMMANDS.get(runner, "")
    if not command:
        raise CiwfError(f"{runner} has no default command: set `command`")
    command = command.replace("{pytest_benchmark}", env["pytest_benchmark_version"])
    out = {"mode": "codspeed" if runner == "codspeed" else "run", "command": command, "slug": gha.slug(env["root"])}
    if runner == "codspeed":
        return out
    if compare == "artifact" and env["cache"] != "true":
        raise CiwfError("compare: artifact keeps the baseline in the Actions cache, so it needs cache: true")
    if compare == "base":
        sha = base_sha(env["event"], env["pr_base"], env["merge_group_base"], env["push_before"])
        if not sha:
            raise CiwfError("compare: base needs a pull_request, merge_group or push event; use compare: artifact")
        out["base-sha"] = sha
    if runner == "gungraun":
        lock = Path(env["root"]) / "Cargo.lock"
        out["gungraun-version"] = gungraun_version(lock.read_text(encoding="utf-8") if lock.is_file() else "")
    return out


# --- Tool output -> {name: {"value", "unit"}} -----------------------------------------------------


def metric(value: float, unit: str) -> dict:
    return {"value": float(value), "unit": unit}


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        gha.annotate("warning", f"cannot read {path.name}: {exc}")
        return None


def target_dir(workdir: Path) -> Path:
    return Path(os.environ.get("CARGO_TARGET_DIR") or workdir / "target")


def parse_criterion(directory: Path) -> dict[str, dict]:
    """<target>/criterion/**/new/estimates.json: the median in ns, named by the sibling benchmark.json full_id."""
    out: dict[str, dict] = {}
    for est in sorted((directory / "criterion").glob("**/new/estimates.json")):
        data = read_json(est)
        info = read_json(est.with_name("benchmark.json"))
        if not isinstance(data, dict):
            continue
        if not isinstance(info, dict):
            info = {}
        try:
            value = data["median"]["point_estimate"]
        except (KeyError, TypeError):
            continue
        name = info.get("full_id") or est.parent.parent.relative_to(directory / "criterion").as_posix()
        out[name] = metric(value, "ns")
    return out


def parse_gungraun(directory: Path) -> dict[str, dict]:
    """<target>/gungraun/**/summary.json (schema v7, GUNGRAUN_SAVE_SUMMARY=json): total Ir of the first profile that has it."""
    out: dict[str, dict] = {}
    for path in sorted((directory / "gungraun").glob("**/summary.json")):
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        if data.get("version") != GUNGRAUN_SUMMARY_VERSION:
            gha.annotate(
                "warning", f"{path.name} is summary schema v{data.get('version')}; this block reads v{GUNGRAUN_SUMMARY_VERSION}"
            )
            continue
        for profile in data.get("profiles") or []:
            try:
                ir = profile["data"]["total"]["metrics"]["Ir"]["values"]["new"]
            except (KeyError, TypeError):
                continue
            name = data.get("module_path") or path.parent.as_posix()
            if data.get("id"):
                name = f"{name}.{data['id']}"
            out[name] = metric(ir, "Ir")
            break
    return out


def parse_pytest_benchmark(data: dict) -> dict[str, dict]:
    """--benchmark-json: stats.median is in seconds."""
    return {
        b["fullname"]: metric(b["stats"]["median"] * 1e9, "ns")
        for b in data.get("benchmarks") or []
        if "fullname" in b and "median" in (b.get("stats") or {})
    }


def hyperfine_median(data: dict, result: dict) -> float | None:
    """Seconds. hyperfine 2 (schema_version 2) keeps it in summary.<primary_metric>; hyperfine 1 had it on the result."""
    if "median" in result:
        return result["median"]
    summary = result.get("summary") or {}
    return (summary.get(data.get("primary_metric", "time_wall_clock")) or {}).get("median")


def parse_hyperfine(data: dict) -> dict[str, dict]:
    """--export-json: median wall time in seconds, named by --command-name or the command."""
    out: dict[str, dict] = {}
    for r in data.get("results") or []:
        seconds = hyperfine_median(data, r)
        if "command" in r and seconds is not None:
            out[r.get("name") or r["command"]] = metric(seconds * 1e9, "ns")
    return out


def parse_vitest(data: dict) -> dict[str, dict]:
    """--reporter=json: the benchmarks of each test, tinybench results in ms. untested against a real vitest 5 run."""
    out: dict[str, dict] = {}
    for file in data.get("testResults") or []:
        for test in file.get("assertionResults") or []:
            for b in test.get("benchmarks") or []:
                latency = b.get("latency") or {}
                ms = latency.get("p50", latency.get("mean", b.get("mean")))
                if ms is not None and "name" in b:
                    out[f"{test.get('fullName', '')} > {b['name']}"] = metric(ms * 1e6, "ns")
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


JSON_PARSERS = {"pytest-benchmark": parse_pytest_benchmark, "hyperfine": parse_hyperfine, "vitest": parse_vitest}


def collect(runner: str, workdir: Path, out_dir: Path) -> dict[str, dict]:
    if runner == "criterion":
        return parse_criterion(target_dir(workdir))
    if runner == "gungraun":
        return parse_gungraun(target_dir(workdir))
    if runner == "go":
        stdout = out_dir / "stdout.txt"
        return parse_go(stdout.read_text(encoding="utf-8", errors="replace")) if stdout.is_file() else {}
    merged: dict[str, dict] = {}
    for path in sorted(out_dir.glob("*.json")):
        data = read_json(path)
        if isinstance(data, dict):
            merged.update(JSON_PARSERS[runner](data))
    return merged


def clean(runner: str, workdir: Path, out_dir: Path) -> None:
    """Drop the previous run's output, so a base run never leaks into the head run's results."""
    for directory in (target_dir(workdir) / "criterion", target_dir(workdir) / "gungraun", out_dir):
        shutil.rmtree(directory, ignore_errors=True)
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
        "runner_environment": "CIWF_RUNNER_ENVIRONMENT",
        "event": "CIWF_EVENT",
        "pr_base": "CIWF_PR_BASE_SHA",
        "merge_group_base": "CIWF_MERGE_GROUP_BASE_SHA",
        "push_before": "CIWF_PUSH_BEFORE_SHA",
        "pytest_benchmark_version": "CIWF_PYTEST_BENCHMARK_VERSION",
    }
    env = {key: gha.env(name) for key, name in keys.items()}
    env["root"] = gha.normalize_root(env["root"])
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
    benchmarks = collect(runner, workdir, out_dir)
    if rc != 0:
        gha.annotate("warning", f"bench {label}: the command exited {rc}")
    (results / f"{label}.json").write_text(json.dumps({"rc": rc, "benchmarks": benchmarks}, sort_keys=True), encoding="utf-8")
    print(f"bench {label}: {len(benchmarks)} benchmark(s)")
    return 0


def load_side(path: Path) -> dict[str, dict] | None:
    """Normalised results, or None when the side did not run or its command failed."""
    if not path.is_file():
        return None
    data = read_json(path)
    if not isinstance(data, dict) or data.get("rc") != 0:
        return None
    return data.get("benchmarks") or {}


def codspeed_report(runner: str, threshold: float, gate: bool) -> int:
    """CodSpeed compares the run itself (its PR comment and check); there is nothing to read here."""
    note = "CodSpeed ran in simulation mode. It compares the run itself: read its PR comment and check. `threshold-pct` is set in CodSpeed, not here."
    if gate:
        gha.annotate("notice", "gate: true cannot fail this job for codspeed; require the CodSpeed status check instead")
    result = evaluate({}, {}, threshold, False)
    result["verdict"] = "pass"
    gha.write_summary(render_summary(result, runner, threshold, gate, note))
    gha.write_outputs({"verdict": "pass", "regressions": "[]"})
    return 0


def side_note(runner: str, gate: bool, skipped: bool, base: dict | None, head: dict | None) -> str:
    """The line the summary leads with when a side is missing, and the annotation that goes with it."""
    if skipped:
        return "The benchmark tool is not installed on this runner, so nothing ran. See the notice in the install step."
    if head is None:
        gha.annotate("error" if gate else "warning", f"bench: the {runner} command failed or produced no results on the head")
        return "The benchmark command failed on the head commit; see the step log."
    if base is None:
        gha.annotate("notice", "bench: no baseline results, so nothing was compared")
        return "No baseline results: the base run failed or no baseline is stored yet. Nothing was compared."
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
    if gha.env("CIWF_MODE") == "codspeed":
        return codspeed_report(runner, threshold, gate)
    results = Path(gha.env("CIWF_RESULTS"))
    head = load_side(results / "head.json")
    base = load_side(Path(gha.env("CIWF_BASE_RESULTS") or results / "base.json"))
    result = evaluate(base, head, threshold, gate)
    skipped = gha.env("CIWF_SKIPPED") == "true"
    if skipped:
        result["verdict"] = "empty"
    note = side_note(runner, gate, skipped, base, head)
    for r in result["regressions"]:
        gha.annotate(
            "warning",
            f"bench regression: {r['name']} {fmt_pct(r['pct'])} ({fmt_value(r['base'], r['unit'])} to {fmt_value(r['head'], r['unit'])})",
        )
    gha.write_summary(render_summary(result, runner, threshold, gate, note))
    gha.write_outputs({"verdict": result["verdict"], "regressions": regression_json(result["regressions"])})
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
