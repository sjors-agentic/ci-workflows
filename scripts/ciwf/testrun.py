"""actions/test: one runner, one shard, JUnit results and coverage (design §5.1, docs/test.md).

`python -m ciwf.testrun run` builds the command for the runner, applies the shard, runs it in
`working-directory`, reads the JUnit report and writes the outputs and the step summary. The
composite's later steps upload the JUnit and coverage files that the outputs name.

Rules (§5.1):

- A shard is `k/n`. `native` uses the runner's own partition (nextest `--partition hash:k/n`,
  vitest and Playwright `--shard`, pytest-split when installed). Runners without one, and
  `shard-strategy: hash`, hash test files (or Go packages) into n buckets; an empty bucket fails.
- A run that executes no tests fails: nextest `--no-tests=fail`, pytest exit 5, and for every runner
  a JUnit report with zero tests.
- `coverage-upload: codecov` needs `id-token: write`, a write grant, so it refuses the pool.
- `flaky` (per-test retries) runs on `merge_group` only, and `affected` (changed-only selection) on
  pull requests outside the heavy tier only. `apply_policy` forces both off elsewhere, with a notice.
- Every run reads JUnit: the slowest tests, the retried tests and the quarantined tests go to the
  step summary, and a trusted default-branch run uploads the JUnit file as the `test-report` baseline.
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
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from ciwf import gha
from ciwf.gha import CiwfError

RUNNERS = ("nextest", "pytest", "vitest", "bun", "go", "playwright", "custom")
# renovate: datasource=github-releases depName=gotestyourself/gotestsum
GOTESTSUM_VERSION = "1.13.0"
SHARD = re.compile(r"^([1-9][0-9]*)/([1-9][0-9]*)$")
PY_TEST = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
JS_TEST = re.compile(r"(^|/)[^/]*[._-](test|spec)\.[cm]?[jt]sx?$")
VITEST_TEST = re.compile(r"(^|/)[^/]*\.(test|spec)\.[cm]?[jt]sx?$")
MAX_LISTED = 50
FLAKY_MODES = ("off", "report", "fail")
QUARANTINE_MODES = ("exclude", "only", "include")
AFFECTED_MODES = ("off", "auto")
XDIST_MODES = ("off", "auto")
XDIST_DIST = ("load", "loadgroup", "loadscope", "worksteal")
RETRY_RUNNERS = ("nextest", "pytest", "vitest", "go", "playwright")
QUARANTINE_RUNNERS = ("nextest", "pytest", "vitest", "playwright")
AFFECTED_RUNNERS = ("vitest", "playwright", "bun")
# The files a JS module graph follows. --changed selects the tests whose imports reach a changed file, so any other
# changed file (a fixture a test opens, a JSON a test reads with fs, a snapshot) has readers the graph does not know.
GRAPH_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
# bun test --changed[=<ref>] arrived in Bun 1.3.13.
BUN_CHANGED_SINCE = (1, 3, 13)
BASE_SHA = re.compile(r"^[0-9a-f]{7,64}$")
RETRY_TAGS = ("flakyFailure", "flakyError", "rerunFailure", "rerunError")
QUARANTINE_TAG = "@quarantine"
NEXTEST_PRESET = ".config/ciwf/nextest.toml"
GO_RERUN_MAX_FAILURES = 10
PYTEST_PLUGIN = "ciwf_pytest_events"
LIST_PREFIX = "ciwf-item "
# One pytest plugin does three jobs. pytest-rerunfailures hands every rerun to pytest_runtest_logreport
# with outcome "rerun", while its JUnit output differs by version (16.1 writes one testcase for a
# fail-then-pass test, 16.7 writes two); under xdist the worker and the controller both log one. And
# a collect-only run with CIWF_LIST_PREFIX set prints one prefixed line per collected node id
# through the terminal reporter, which writes at any verbosity (`-q` in the repository's addopts turns the node ids into counts).
# And with CIWF_QUARANTINE set it deselects the tests marked `quarantine` (exclude), or all the others (only),
# because a `-m` flag would replace the repository's own `-m` in addopts: pytest uses the last one.
PYTEST_PLUGIN_SOURCE = """import os


def pytest_runtest_logreport(report):
    path = os.environ.get("CIWF_RERUN_FILE")
    if path and report.outcome == "rerun":
        with open(path, "a", encoding="utf-8") as f:
            f.write(report.nodeid + "\\n")


def pytest_collection_modifyitems(config, items):
    mode = os.environ.get("CIWF_QUARANTINE")
    if mode not in ("exclude", "only"):
        return
    keep, drop = [], []
    for item in items:
        quarantined = item.get_closest_marker("quarantine") is not None
        (keep if quarantined == (mode == "only") else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def pytest_collection_finish(session):
    prefix = os.environ.get("CIWF_LIST_PREFIX")
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if prefix and reporter is not None:
        for item in session.items:
            reporter.write_line(prefix + item.nodeid)
"""
# vitest: TestCase.diagnostic().retryCount counts the retries one test used; TestCase.id is stable per
# project. The reporter writes one JSON line per retried test and a final {"done": n} line, so a run
# whose reporter never finished is told apart from a run with no retry.
VITEST_REPORTER = "ciwf-vitest-retries.mjs"
VITEST_REPORTER_SOURCE = """import { appendFileSync } from "node:fs";

export default class CiwfRetries {
  onTestCaseResult(testCase) {
    const retries = testCase.diagnostic()?.retryCount ?? 0;
    if (retries > 0) {
      const line = { id: testCase.id, project: testCase.project.name, file: testCase.module.moduleId, name: testCase.fullName };
      appendFileSync(process.env.CIWF_RETRY_FILE, JSON.stringify(line) + "\\n");
    }
  }

  onTestRunEnd(testModules) {
    appendFileSync(process.env.CIWF_RETRY_FILE, JSON.stringify({ done: testModules.length }) + "\\n");
  }
}
"""


@dataclass
class Inputs:
    runner: str
    command: str = ""
    args: str = ""
    shard: tuple[int, int] = (1, 1)
    strategy: str = "native"
    junit: str = "summary"
    coverage: str = "off"
    coverage_upload: str = "artifact"
    workdir: str = "."
    doctests: bool = False
    features: str = ""
    archive: str = ""
    junit_path: str = ""
    coverage_path: str = ""
    name: str = ""
    pool: bool = False
    durations: int = 20
    flaky: str = "off"
    retries: int = 2
    no_retry: bool = False  # flaky was asked for and forced off: pass the runner's zero-retry flag
    quarantine: str = "include"
    quarantine_file: str = ""
    affected: str = "off"
    affected_base: str = ""
    heavy_tier: bool = False
    xdist: str = "off"
    xdist_dist: str = "load"
    uv_compile_bytecode: bool = True
    event: str = ""
    ref: str = ""
    default_branch: str = ""


@dataclass
class Step:
    """One command of the plan, with where its JUnit report lands."""

    label: str
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    junit: str = ""  # path the runner writes; empty when unknown (custom without junit-path)
    junit_glob: str = ""  # nextest: a directory searched for the report
    shell: bool = False
    retry_report: str = ""  # vitest and Playwright: a report that marks retried tests (JUnit does not)
    rerun_file: str = ""  # pytest: node ids the rerun plugin appends, one line per rerun
    list_argv: list[str] = field(default_factory=list)  # lists the quarantined tests
    list_env: dict[str, str] = field(default_factory=dict)
    list_parser: Callable[[str], list[str]] | None = None


# --- inputs -------------------------------------------------------------------------------------


def choice(name: str, value: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise CiwfError(f"{name} must be one of {', '.join(choices)}, not '{value}'")
    return value


def parse_count(name: str, raw: str, low: int, high: int) -> int:
    text = raw.strip()
    if not text.isdigit() or not low <= int(text) <= high:
        raise CiwfError(f"{name} must be a whole number from {low} to {high}, not '{raw}'")
    return int(text)


def parse_shard(raw: str) -> tuple[int, int]:
    m = SHARD.match(raw.strip() or "1/1")
    if not m or int(m.group(1)) > int(m.group(2)):
        raise CiwfError(f"shard must be k/n with 1 <= k <= n, for example 2/3; got '{raw}'")
    return int(m.group(1)), int(m.group(2))


def read_inputs() -> Inputs:
    runner = choice("runner", gha.env("CIWF_RUNNER"), RUNNERS)
    inp = Inputs(
        runner=runner,
        command=gha.env("CIWF_COMMAND"),
        args=gha.env("CIWF_ARGS"),
        shard=parse_shard(gha.env("CIWF_SHARD", "1/1")),
        strategy=choice("shard-strategy", gha.env("CIWF_SHARD_STRATEGY", "native"), ("native", "hash")),
        junit=choice("junit", gha.env("CIWF_JUNIT", "summary"), ("summary", "artifact", "off")),
        coverage=choice("coverage", gha.env("CIWF_COVERAGE", "off"), ("off", "lcov", "cobertura")),
        coverage_upload=choice("coverage-upload", gha.env("CIWF_COVERAGE_UPLOAD", "artifact"), ("artifact", "codecov")),
        workdir=gha.normalize_root(gha.env("CIWF_WORKDIR", ".")),
        doctests=gha.env_bool("CIWF_DOCTESTS"),
        features=gha.env("CIWF_FEATURES"),
        archive=gha.env("CIWF_ARCHIVE"),
        junit_path=gha.env("CIWF_JUNIT_PATH"),
        coverage_path=gha.env("CIWF_COVERAGE_PATH"),
        name=gha.env("CIWF_NAME"),
        pool=gha.env("CIWF_RUNNER_ENVIRONMENT") == "self-hosted" and os.path.isdir(gha.env("CIWF_POOL_CACHE", "/pool-cache")),
        durations=parse_count("durations", gha.env("CIWF_DURATIONS", "20"), 0, 1000),
        flaky=choice("flaky", gha.env("CIWF_FLAKY", "off"), FLAKY_MODES),
        retries=parse_count("retries", gha.env("CIWF_RETRIES", "2"), 1, 10),
        quarantine=choice("quarantine", gha.env("CIWF_QUARANTINE", "include"), QUARANTINE_MODES),
        quarantine_file=gha.env("CIWF_QUARANTINE_FILE"),
        affected=choice("affected", gha.env("CIWF_AFFECTED", "off"), AFFECTED_MODES),
        affected_base=gha.env("CIWF_AFFECTED_BASE"),
        heavy_tier=gha.env_bool("CIWF_HEAVY_TIER"),
        xdist=choice("xdist", gha.env("CIWF_XDIST", "off"), XDIST_MODES),
        xdist_dist=choice("xdist-dist", gha.env("CIWF_XDIST_DIST", "load"), XDIST_DIST),
        uv_compile_bytecode=gha.env_bool("CIWF_UV_COMPILE_BYTECODE", True),
        event=gha.env("CIWF_EVENT"),
        ref=gha.env("CIWF_REF"),
        default_branch=gha.env("CIWF_DEFAULT_BRANCH"),
    )
    self_hosted = gha.env("CIWF_RUNNER_ENVIRONMENT") != "github-hosted"
    if runner == "custom" and not inp.command:
        raise CiwfError("runner custom needs a command; {k} and {n} are replaced with the shard")
    if inp.doctests and runner != "nextest":
        raise CiwfError("doctests is for runner nextest (nextest does not run doctests); other runners run their own")
    if inp.features and runner != "nextest":
        raise CiwfError("features is for runner nextest; pass other runners' options in args")
    if inp.archive and runner != "nextest":
        raise CiwfError("archive is a nextest archive (cargo nextest archive) and needs runner nextest")
    if inp.coverage_upload == "codecov" and inp.coverage == "off":
        raise CiwfError("coverage-upload codecov needs coverage lcov or cobertura")
    if inp.coverage_upload == "codecov" and (inp.pool or self_hosted):
        raise CiwfError(
            "actions/test needs a hosted runner (Codecov OIDC is a write grant, id-token: write); route this job to "
            "ubuntu-latest, or upload coverage as an artifact and send it from a hosted job"
        )
    if inp.name and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", inp.name):
        raise CiwfError(f"name may hold letters, digits, '.', '_' and '-' only, not '{inp.name}'")
    if inp.xdist != "off" and runner != "pytest":
        raise CiwfError("xdist is for runner pytest (pytest-xdist)")
    if runner == "go" and inp.coverage != "off" and inp.flaky != "off":
        raise CiwfError(
            "runner go cannot combine coverage with flaky: gotestsum reruns write the cover profile again, "
            "so the profile would hold only the rerun; set flaky: off, or run coverage in a separate job"
        )
    if inp.quarantine_file and runner != "nextest":
        raise CiwfError(
            "quarantine-file is a nextest filterset file; pytest uses the quarantine marker, vitest and playwright the @quarantine tag"
        )
    if inp.quarantine == "only" and runner not in QUARANTINE_RUNNERS:
        raise CiwfError(
            f"quarantine only needs a runner with a quarantine filter ({', '.join(QUARANTINE_RUNNERS)}), not {runner}"
        )
    for field_name, text in (("args", inp.args), ("command", inp.command)):
        if inp.affected == "auto" and (own := own_changed_flag(runner, text)):
            raise CiwfError(
                f"affected: auto adds {own} itself; a second one in {field_name} would select tests the full-run fallback "
                f"must run. Drop it from {field_name}, or set affected: off to choose the selection yourself"
            )
    return inp


def own_changed_flag(runner: str, args: str) -> str:
    """The changed-only flag that `args` or `command` already holds for a runner affected: auto selects with."""
    flag = {"vitest": "--changed", "bun": "--changed", "playwright": "--only-changed"}.get(runner)
    if flag is None:
        return ""
    for word in shlex.split(args):
        if word == flag or word.startswith(f"{flag}="):
            return flag
    return ""


def apply_policy(inp: Inputs) -> tuple[Inputs, list[str]]:
    """Force the event-bound inputs off where they do not apply, and say why: (inputs, notices).

    Retries run on merge_group only, because a retry in a pull request hides a flake from its
    author. A retry mode forced off also sets no_retry, so the runner gets a zero-retry flag and a
    retry count in the repository's own config (a nextest override, a pytest addopts) cannot apply.
    Changed-only selection runs on pull requests outside the heavy tier only, so the queue,
    pushes, schedules and heavy runs always run every test."""
    notes: list[str] = []
    out = replace(inp)
    if out.flaky != "off":
        if out.event != "merge_group":
            notes.append(
                f"flaky: {out.flaky} is honoured on merge_group only; this run is {out.event or 'an unknown event'}, so no test is retried"
            )
            out.flaky = "off"
            out.no_retry = True
        elif out.runner not in RETRY_RUNNERS:
            notes.append(f"flaky: runner {out.runner} has no per-test retry; no test is retried")
            out.flaky = "off"
    if out.affected == "auto":
        reason = ""
        if out.heavy_tier:
            reason = "the heavy tier runs every test"
        elif out.event != "pull_request":
            reason = f"it selects on pull_request only, and {out.event or 'this event'} runs every test"
        elif out.runner not in AFFECTED_RUNNERS:
            reason = f"runner {out.runner} has no native changed-only mode"
        elif not BASE_SHA.match(out.affected_base):
            reason = "the pull request has no base sha"
        if reason:
            notes.append(f"affected: off, because {reason}")
            out.affected = "off"
    if out.quarantine != "include":
        if out.runner not in QUARANTINE_RUNNERS:
            notes.append(f"quarantine: runner {out.runner} has no quarantine filter; every test runs")
            out.quarantine = "include"
        elif out.runner == "nextest" and not out.quarantine_file:
            notes.append("quarantine: nextest has no quarantine-file, so nothing is quarantined")
            out.quarantine = "include"
    if out.runner == "nextest" and out.doctests and out.quarantine == "only":
        notes.append("doctests: off, because quarantine only runs the filterset and cargo test --doc cannot apply it")
        out.doctests = False
    return out, notes


def quarantine_active(inp: Inputs) -> bool:
    """True when a quarantine filter applies or the quarantined tests are listed. The listing runs in
    every mode, include too, because tagged tests that run still need their bead."""
    if inp.runner not in QUARANTINE_RUNNERS:
        return False
    return bool(inp.quarantine_file) if inp.runner == "nextest" else True


def empty_run_allowed(inp: Inputs) -> bool:
    """A selection that can legitimately pick no test: a quarantine-only run, or changed-only files."""
    return inp.affected == "auto" or (inp.quarantine == "only" and quarantine_active(inp))


# --- sharding -----------------------------------------------------------------------------------


def bucket(item: str, n: int) -> int:
    """0-based bucket of a test file or package: stable across runs, runners and Python versions."""
    return int(hashlib.sha256(item.encode()).hexdigest(), 16) % n


def shard_items(items: list[str], shard: tuple[int, int], what: str) -> list[str]:
    k, n = shard
    chosen = sorted(i for i in items if bucket(i, n) == k - 1)
    if not items:
        raise CiwfError(f"no {what} found to shard")
    if not chosen:
        raise CiwfError(f"shard {k}/{n} has no {what} ({len(items)} in total); lower shards, or use a native partition")
    return chosen


def list_files(cwd: str) -> list[str]:
    """Tracked files under cwd, relative to it; os.walk when cwd is not in a git work tree."""
    try:
        out = gha.git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".", cwd=cwd)
        return [p for p in out.split("\0") if p]
    except (subprocess.CalledProcessError, FileNotFoundError):
        found = []
        for root, dirs, names in os.walk(cwd):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "target", ".venv")]
            found += [os.path.relpath(os.path.join(root, n), cwd).replace(os.sep, "/") for n in names]
        return found


def test_files(cwd: str, pattern: re.Pattern[str]) -> list[str]:
    return [f for f in list_files(cwd) if pattern.search(f) and "node_modules/" not in f]


# --- commands per runner ------------------------------------------------------------------------


def js_exec(cwd: str) -> list[str]:
    """The package manager's exec form, from the lockfile in cwd."""
    if os.path.isfile(os.path.join(cwd, "pnpm-lock.yaml")):
        return ["pnpm", "exec"]
    if any(os.path.isfile(os.path.join(cwd, f)) for f in ("bun.lock", "bun.lockb")):
        return ["bun", "x"]
    return ["npx", "--no-install"]


def has_package_flag(args: list[str]) -> bool:
    return any(a in ("-p", "--package") or a.startswith("--package=") or (a.startswith("-p") and len(a) > 2) for a in args)


def feature_args(features: str) -> list[str]:
    text = features.strip()
    if not text:
        return []
    if text in ("all", "all-features", "--all-features"):
        return ["--all-features"]
    names = [f for f in re.split(r"[\s,]+", text) if f]
    bad = [f for f in names if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_/+.-]*$", f)]
    if bad:
        raise CiwfError(f"features: {', '.join(bad)} is not a feature name; use all-features or a comma list")
    return ["--features", ",".join(names)]


def retry_flags(runner: str, mode: str, retries: int) -> list[str]:
    """The runner's own per-test retry. go retries through gotestsum (plan_go), not here.

    mode off adds nothing. `retry_args` turns a forced-off mode into a zero count."""
    if mode == "off":
        return []
    fail = mode == "fail"
    if runner == "nextest":
        return ["--retries", str(retries), *(["--flaky-result", "fail"] if fail else [])]
    if runner == "pytest":
        return ["--reruns", str(retries)]
    if runner == "vitest":
        return ["--retry", str(retries)]
    if runner == "playwright":
        return [f"--retries={retries}", *(["--fail-on-flaky-tests"] if fail else [])]
    return []


def retry_args(inp: Inputs, runner: str) -> list[str]:
    """Retry flags for the plan; zero retries when the mode was forced off, so the repository's config cannot retry.

    pytest-rerunfailures lets a `flaky` marker beat `--reruns 0`; `--force-reruns 0` beats the marker. A
    per-test setting in vitest or Playwright beats their zero flag too: retries_tracked catches those."""
    if inp.no_retry and inp.flaky == "off":
        return ["--force-reruns", "0"] if runner == "pytest" else retry_flags(runner, "report", 0)
    return retry_flags(runner, inp.flaky, inp.retries)


def read_filterset(path: str) -> str:
    """The nextest filterset in a quarantine file: its lines joined, `#` comment lines dropped."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except OSError as exc:
        raise CiwfError(f"quarantine-file {path} cannot be read ({exc.strerror})") from exc
    if not lines:
        raise CiwfError(f"quarantine-file {path} holds no filterset expression")
    return " ".join(lines)


def quarantine_flags(runner: str, mode: str, filterset: str = "") -> list[str]:
    """exclude: skip the quarantined tests. only: run just them. include: no flag."""
    if mode == "include":
        return []
    only = mode == "only"
    if runner == "nextest":
        return ["-E", f"({filterset})" if only else f"not ({filterset})"]
    if runner == "vitest":  # no invert option: a negative lookahead on the full test name
        return [f"--testNamePattern={QUARANTINE_TAG}" if only else f"--testNamePattern=^(?!.*{QUARANTINE_TAG})"]
    if runner == "playwright":
        return [f"--grep={QUARANTINE_TAG}" if only else f"--grep-invert={QUARANTINE_TAG}"]
    return []


def affected_flags(runner: str, base: str) -> list[str]:
    """Changed-only selection against the pull request base sha."""
    if runner == "vitest":
        return [f"--changed={base}"]
    if runner == "playwright":
        return [f"--only-changed={base}"]
    if runner == "bun":
        return [f"--changed={base}"]
    return []


def changed_paths(cwd: str, base: str) -> list[str] | None:
    """The pull request's own changes, `git diff --name-only base...HEAD` (three dots), relative to the repository
    root. `--no-relative` keeps a `diff.relative` setting from dropping the changes outside the working directory.
    None when git fails: the caller then runs every test."""
    done = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "--no-relative", "--no-renames", "--name-only", "-z", f"{base}...HEAD"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    return [p.decode("utf-8", "replace") for p in done.stdout.split(b"\0") if p]


def outside_the_graph(paths: list[str]) -> list[str]:
    """Changed files a JS module graph does not follow, so --changed cannot know which tests read them."""
    return [p for p in paths if not p.endswith(GRAPH_SUFFIXES)]


SCRIPT_DIRS = frozenset({"bin", "scripts"})


def repo_root(cwd: str) -> str | None:
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def entry_points(root: str, paths: list[str]) -> list[str]:
    """Changed scripts a test can spawn (`bun x.ts`, `node x.js`) without importing them, so the module graph does
    not map them to their tests: a path under a `bin/` or `scripts/` directory, a file with the executable bit, or a
    file whose first line is a shebang."""
    found = []
    for path in paths:
        if not path.endswith(GRAPH_SUFFIXES):
            continue
        if SCRIPT_DIRS.intersection(path.split("/")[:-1]):
            found.append(path)
            continue
        full = os.path.join(root, path)
        try:
            with open(full, "rb") as f:
                shebang = f.read(2) == b"#!"
            executable = os.stat(full).st_mode & 0o111 != 0
        except OSError:
            continue  # deleted: a test that spawned it fails on its own, and one that imported it is in the graph
        if shebang or executable:
            found.append(path)
    return found


def bun_launcher(command: str) -> str:
    """The Bun executable a command starts with: `bun`, or a path ending in `/bun`. Empty for any other launcher
    (npx, bunx, a wrapper script), whose --version is not Bun's."""
    first = (shlex.split(command) or ["bun"])[0]
    return first if first == "bun" or first.endswith("/bun") else ""


def bun_version(cwd: str, launcher: str) -> tuple[int, ...] | None:
    try:
        out = subprocess.run([launcher, "--version"], cwd=cwd, capture_output=True, text=True, check=False).stdout
    except OSError:
        return None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", out.strip())
    return tuple(int(x) for x in match.groups()) if match else None


def affected_fallback(inp: Inputs, cwd: str) -> str:
    """Why changed-only selection must run every test after all; empty when it may select. A missing base, a diff
    git cannot give, a changed file outside the module graph, a changed entry-point script and a Bun without --changed
    all run every test."""
    if not base_commit_present(cwd, inp.affected_base):
        return f"the base commit {inp.affected_base} is not in the checkout (fetch-depth: 0 fetches it)"
    if inp.runner == "playwright":
        return ""  # --only-changed reads the diff itself
    paths = changed_paths(cwd, inp.affected_base)
    if paths is None:
        return f"git diff {inp.affected_base}...HEAD failed"
    if inp.runner in ("vitest", "bun"):
        outside = outside_the_graph(paths)
        if outside:
            more = f" and {len(outside) - 1} more" if len(outside) > 1 else ""
            return f"{outside[0]}{more} changed, and the module graph does not say which tests read it"
        root = repo_root(cwd)
        spawned = entry_points(root, paths) if root else paths
        if spawned:
            more = f" and {len(spawned) - 1} more" if len(spawned) > 1 else ""
            return f"{spawned[0]}{more} changed, a script a test can run without importing it"
    if inp.runner == "bun":
        if inp.shard[1] > 1:
            return "a sharded bun run passes its own test files, which --changed would not narrow"
        launcher = bun_launcher(inp.command)
        if not launcher:
            return f"the command starts with {shlex.split(inp.command)[0]}, not bun, so the Bun version is unknown"
        version = bun_version(cwd, launcher)
        if version is None or version < BUN_CHANGED_SINCE:
            found = ".".join(map(str, version)) if version else "an unknown version"
            return f"bun test --changed needs Bun 1.3.13 or later, not {found}"
    return ""


def empty_selection_flags(inp: Inputs) -> list[str]:
    """The flag that lets a run with no selected test pass, for a quarantine-only or changed-only run."""
    if not empty_run_allowed(inp):
        return []
    return {"vitest": ["--passWithNoTests"], "playwright": ["--pass-with-no-tests"]}.get(inp.runner, [])


def xdist_flags(mode: str, dist: str) -> list[str]:
    return ["-n", "auto", "--dist", dist] if mode == "auto" else []


def reject_args(extra: list[str], names: tuple[str, ...], why: str) -> None:
    if any(a in names or any(a.startswith(n + "=") for n in names if n.startswith("--")) for a in extra):
        raise CiwfError(why)


def forwarded_args(extra: list[str], names: tuple[str, ...]) -> list[str]:
    """The options in `names` with their values, as the caller wrote them: `--config p`, `--config=p`,
    `-c p` and `-cp` all forward. A listing command must read the same config as the test run."""
    found: list[str] = []
    i = 0
    while i < len(extra):
        arg = extra[i]
        if arg in names:
            found += extra[i : i + 2]
            i += 1
        elif any(arg.startswith(n + "=") if n.startswith("--") else len(arg) > len(n) and arg.startswith(n) for n in names):
            found.append(arg)
        i += 1
    return found


def quarantine_listed(inp: Inputs) -> bool:
    """True when the quarantine inventory runs. A replacement command is not asked to list: a wrapper
    that does not forward `--list` would run the whole suite a second time."""
    return quarantine_active(inp) and not inp.command


def nextest_tool_config(tmp: str) -> str:
    """A tool config that adds JUnit to the `ci` profile. The repository's .config/nextest.toml keeps
    precedence key by key, so a repo that already sets [profile.ci.junit] keeps its own path."""
    path = os.path.join(tmp, "ciwf-nextest.toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write('[profile.ci]\nfail-fast = false\n\n[profile.ci.junit]\npath = "junit.xml"\n')
    return path


def plan_nextest(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    k, n = inp.shard
    extra = shlex.split(inp.args)
    feats = feature_args(inp.features)
    ws = [] if has_package_flag(extra) else ["--workspace"]
    # Earlier tool configs win: the repository's copy of the preset, then this action's defaults.
    preset = os.path.join(cwd, NEXTEST_PRESET)
    tool = ["--tool-config-file", f"ciwf-preset:{preset}"] if os.path.isfile(preset) else []
    tool += ["--tool-config-file", f"ciwf:{nextest_tool_config(tmp)}"]
    shard = ["--partition", f"hash:{k}/{n}"] if n > 1 else []
    no_tests = (
        [] if any(a.startswith("--no-tests") for a in extra) else [f"--no-tests={'pass' if empty_run_allowed(inp) else 'fail'}"]
    )
    expr = read_filterset(os.path.join(cwd, inp.quarantine_file)) if quarantine_active(inp) else ""
    if expr and inp.quarantine != "include":
        reject_args(extra, ("-E", "--filterset"), "quarantine builds the nextest -E filterset; remove -E from args")
    selection = [*retry_args(inp, "nextest"), *quarantine_flags("nextest", inp.quarantine, expr)]
    archive = []
    if inp.archive:
        if not os.path.isfile(inp.archive):
            raise CiwfError(f"archive {inp.archive} not found; download the nextest archive first")
        archive = ["--archive-file", os.path.abspath(inp.archive), "--workspace-remap", cwd]
        ws, feats = [], []  # the archive fixes the build; cargo options do not apply
    if inp.coverage != "off":
        if inp.command:
            raise CiwfError("coverage with runner nextest uses cargo llvm-cov nextest; leave command empty")
        if inp.archive:
            raise CiwfError("coverage needs a build in this job; drop archive or coverage")
        out = coverage_file(inp, tmp)
        fmt = ["--lcov"] if inp.coverage == "lcov" else ["--cobertura"]
        base = ["cargo", "llvm-cov", "nextest", *ws, "--locked", "--profile", "ci", *fmt, "--output-path", out]
    elif inp.command:
        base = shlex.split(inp.command)
    else:
        base = ["cargo", "nextest", "run", *ws, "--locked", "--profile", "ci"]
    step = Step(
        "nextest", [*base, *tool, *feats, *archive, *shard, *no_tests, *selection, *extra], junit_glob=nextest_junit_dir(cwd)
    )
    if expr and not inp.command:
        pkgs = [a for i, a in enumerate(extra) if a in ("-p", "--package") or (i and extra[i - 1] in ("-p", "--package"))]
        step.list_argv = [
            "cargo",
            "nextest",
            "list",
            *ws,
            *pkgs,
            "--locked",
            "--profile",
            "ci",
            *tool,
            *feats,
            *archive,
            "--message-format",
            "json",
            "-E",
            expr,
        ]
        step.list_parser = parse_nextest_list
    steps = [step]
    if inp.doctests and k == 1:
        doc_ws = [] if has_package_flag(extra) else ["--workspace"]
        pkgs = [a for i, a in enumerate(extra) if a in ("-p", "--package") or (i and extra[i - 1] in ("-p", "--package"))]
        steps.append(Step("doctests", ["cargo", "test", *doc_ws, *pkgs, "--doc", "--locked", *feature_args(inp.features)]))
    return steps


def nextest_junit_dir(cwd: str) -> str:
    target = os.path.join(cwd, "target")
    try:
        meta = subprocess.run(
            ["cargo", "metadata", "--offline", "--no-deps", "--format-version", "1"],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        target = json.loads(meta)["target_directory"]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        pass
    return os.path.join(target, "nextest", "ci")


def coverage_file(inp: Inputs, tmp: str) -> str:
    ext = {"lcov": "lcov.info", "cobertura": "cobertura.xml"}[inp.coverage]
    return os.path.join(tmp, ext)


def retries_tracked(inp: Inputs) -> bool:
    """True when the run records retried tests: retries are on, or were forced off and a per-test
    setting could still retry (that run then fails)."""
    return inp.flaky != "off" or inp.no_retry


def pytest_plugin(tmp: str) -> tuple[str, str]:
    """Write the pytest plugin; (its directory for PYTHONPATH, the file it appends reruns to)."""
    plugin_dir = os.path.join(tmp, "pytest-plugin")
    os.makedirs(plugin_dir, exist_ok=True)
    with open(os.path.join(plugin_dir, f"{PYTEST_PLUGIN}.py"), "w", encoding="utf-8") as f:
        f.write(PYTEST_PLUGIN_SOURCE)
    rerun_file = os.path.join(tmp, "pytest-reruns.txt")
    if os.path.exists(rerun_file):
        os.remove(rerun_file)
    return plugin_dir, rerun_file


def plan_pytest(inp: Inputs, cwd: str, tmp: str, *, has_split: bool) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else ["uv", "run", "pytest", "-q"]
    extra = shlex.split(inp.args)
    junit = os.path.join(tmp, "junit.xml")
    flags = [f"--junitxml={junit}", *([f"--durations={inp.durations}"] if inp.durations else [])]
    if inp.xdist != "off":
        reject_args(extra, ("-n", "--numprocesses", "--dist"), "xdist sets -n and --dist; remove them from args")
    flags += xdist_flags(inp.xdist, inp.xdist_dist)
    flags += retry_args(inp, "pytest")
    plugin_dir, rerun_file = pytest_plugin(tmp)
    plugin_env = {"PYTHONPATH": os.pathsep.join(p for p in (plugin_dir, os.environ.get("PYTHONPATH", "")) if p)}
    env: dict[str, str] = {}
    if retries_tracked(inp) or inp.quarantine != "include":
        flags += ["-p", PYTEST_PLUGIN]
        env = dict(plugin_env)
    if retries_tracked(inp):  # pytest-rerunfailures marks a rerun in no JUnit field that every version writes
        env["CIWF_RERUN_FILE"] = rerun_file
    else:
        rerun_file = ""
    if inp.quarantine != "include":  # the plugin deselects; a `-m` flag would replace the repository's own
        env["CIWF_QUARANTINE"] = inp.quarantine
    if inp.coverage == "lcov":
        flags += ["--cov", f"--cov-report=lcov:{coverage_file(inp, tmp)}"]
    elif inp.coverage == "cobertura":
        flags += ["--cov", f"--cov-report=xml:{coverage_file(inp, tmp)}"]
    files: list[str] = []
    if n > 1:
        if inp.strategy == "native" and has_split:
            flags += ["--splits", str(n), "--group", str(k)]
        else:
            files = shard_items(test_files(cwd, PY_TEST), inp.shard, "pytest files")
    step = Step("pytest", [*base, *flags, *extra, *files], env=env, junit=junit, rerun_file=rerun_file)
    if quarantine_listed(inp):
        config = forwarded_args(extra, ("-c", "--config-file", "--rootdir"))
        step.list_argv = [*base, *config, "-p", PYTEST_PLUGIN, "--collect-only"]
        step.list_env = {**plugin_env, "CIWF_LIST_PREFIX": LIST_PREFIX, "CIWF_QUARANTINE": "only"}
        step.list_parser = parse_pytest_list
    return [step]


def plan_vitest(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else [*js_exec(cwd), "vitest", "run"]
    junit = os.path.join(tmp, "junit.xml")
    flags = ["--reporter=default", "--reporter=junit", f"--outputFile.junit={junit}"]
    retry_report = ""
    env: dict[str, str] = {}
    if retries_tracked(inp):  # vitest's JUnit does not mark a retried test; a reporter reads the retry count
        retry_report = os.path.join(tmp, "vitest-retries.jsonl")
        reporter = os.path.join(tmp, VITEST_REPORTER)
        with open(reporter, "w", encoding="utf-8") as f:
            f.write(VITEST_REPORTER_SOURCE)
        if os.path.exists(retry_report):
            os.remove(retry_report)
        flags.append(f"--reporter={reporter}")
        env["CIWF_RETRY_FILE"] = retry_report
    flags += retry_args(inp, "vitest")
    flags += quarantine_flags("vitest", inp.quarantine)
    if inp.affected == "auto":
        flags += affected_flags("vitest", inp.affected_base)
    flags += empty_selection_flags(inp)
    if inp.coverage != "off":
        reporter = "lcov" if inp.coverage == "lcov" else "cobertura"
        flags += ["--coverage.enabled", f"--coverage.reporter={reporter}", f"--coverage.reportsDirectory={tmp}/coverage"]
    files: list[str] = []
    if n > 1:
        if inp.strategy == "native":
            flags.append(f"--shard={k}/{n}")
        else:
            files = shard_items(test_files(cwd, VITEST_TEST), inp.shard, "vitest files")
    step = Step("vitest", [*base, *flags, *shlex.split(inp.args), *files], env=env, junit=junit, retry_report=retry_report)
    if quarantine_listed(inp):
        config = forwarded_args(shlex.split(inp.args), ("-c", "--config"))
        step.list_argv = [*base[:-1], "list", "--json", f"--testNamePattern={QUARANTINE_TAG}", *config]
        step.list_parser = lambda text: parse_vitest_list(text, cwd)
    return [step]


def plan_bun(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    base = shlex.split(inp.command) if inp.command else ["bun", "test"]
    junit = os.path.join(tmp, "junit.xml")
    flags = ["--reporter=junit", f"--reporter-outfile={junit}"]
    if inp.coverage == "cobertura":
        raise CiwfError("bun test writes lcov or text coverage, not cobertura; use coverage lcov")
    if inp.coverage == "lcov":
        flags += ["--coverage", "--coverage-reporter=lcov", f"--coverage-dir={tmp}/coverage"]
    files: list[str] = []
    if inp.shard[1] > 1:
        # bun test has no shard option (untested upstream); it takes paths, and ./ marks a path, not a filter.
        files = ["./" + f for f in shard_items(test_files(cwd, JS_TEST), inp.shard, "bun test files")]
    if inp.affected == "auto":
        # bun test --changed exits 0 when no test is affected, so it needs no pass-with-no-tests flag.
        flags += affected_flags("bun", inp.affected_base)
    return [Step("bun", [*base, *flags, *shlex.split(inp.args), *files], junit=junit)]


def cgo_available(cwd: str) -> bool:
    try:
        out = subprocess.run(["go", "env", "CGO_ENABLED", "CC"], cwd=cwd, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return False
    lines = out.split("\n")
    cc = (lines[1] if len(lines) > 1 else "").strip().split()
    return lines[0].strip() == "1" and bool(cc) and shutil.which(cc[0]) is not None


def go_patterns(cwd: str) -> list[str]:
    """./... for a module; one dir/... per module of a go.work."""
    if not os.path.isfile(os.path.join(cwd, "go.work")):
        return ["./..."]
    out = subprocess.run(["go", "list", "-m", "-f", "{{.Dir}}"], cwd=cwd, check=True, capture_output=True, text=True).stdout
    pats = []
    for d in out.split():
        rel = os.path.relpath(d, cwd).replace(os.sep, "/")
        pats.append("./..." if rel == "." else f"./{rel}/...")
    return pats


def go_packages(cwd: str, patterns: list[str]) -> list[str]:
    out = subprocess.run(["go", "list", *patterns], cwd=cwd, check=True, capture_output=True, text=True).stdout
    return [p for p in out.split() if p]


def gotestsum() -> list[str]:
    """mise first: a mise shim named gotestsum on PATH fails when no version is configured."""
    if shutil.which("mise"):
        return ["mise", "exec", f"gotestsum@{GOTESTSUM_VERSION}", "--", "gotestsum"]
    if shutil.which("gotestsum"):
        return ["gotestsum"]
    return ["go", "run", f"gotest.tools/gotestsum@v{GOTESTSUM_VERSION}"]


def plan_go(inp: Inputs, cwd: str, tmp: str, *, cgo: bool) -> tuple[list[Step], list[str]]:
    notes = []
    base = shlex.split(inp.command) if inp.command else ["go", "test"]
    if not inp.command:
        if cgo:
            base.append("-race")
        else:
            notes.append("go: -race not run (cgo unavailable: CGO_ENABLED=0 or no C compiler)")
    if inp.coverage != "off":
        base.append(f"-coverprofile={os.path.join(tmp, 'cover.out')}")
        notes.append("go: coverage is a Go cover profile (cover.out), whatever format is asked")
    patterns = go_patterns(cwd)
    targets = shard_items(go_packages(cwd, patterns), inp.shard, "Go packages") if inp.shard[1] > 1 else patterns
    junit = os.path.join(tmp, "junit.xml")
    # gotestsum reruns only the failed tests, and needs the packages as --packages, not after `--`.
    rerun = (
        [f"--rerun-fails={inp.retries}", f"--rerun-fails-max-failures={GO_RERUN_MAX_FAILURES}", "--packages", " ".join(targets)]
        if inp.flaky != "off"
        else []
    )
    argv = [
        *gotestsum(),
        "--junitfile",
        junit,
        "--format",
        "testname",
        *rerun,
        "--",
        *base[2:],
        *shlex.split(inp.args),
        *([] if rerun else targets),
    ]
    if base[:2] != ["go", "test"]:
        raise CiwfError("runner go runs go test through gotestsum; command must start with 'go test'")
    return [Step("go", argv, junit=junit)], notes


def plan_playwright(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else [*js_exec(cwd), "playwright", "test"]
    junit = os.path.join(tmp, "junit.xml")
    if inp.coverage != "off":
        raise CiwfError("runner playwright has no coverage")
    env = {"PLAYWRIGHT_JUNIT_OUTPUT_FILE": junit}
    reporters = "line,junit"
    retry_report = ""
    if retries_tracked(inp):  # the JUnit report does not mark a flaky test; the JSON report has every attempt
        retry_report = os.path.join(tmp, "playwright.json")
        env["PLAYWRIGHT_JSON_OUTPUT_FILE"] = retry_report
        reporters += ",json"
    flags = [f"--reporter={reporters}", *([f"--shard={k}/{n}"] if n > 1 else [])]
    flags += retry_args(inp, "playwright")
    flags += quarantine_flags("playwright", inp.quarantine)
    if inp.affected == "auto":
        flags += affected_flags("playwright", inp.affected_base)
    flags += empty_selection_flags(inp)
    step = Step("playwright", [*base, *flags, *shlex.split(inp.args)], env=env, junit=junit, retry_report=retry_report)
    if quarantine_listed(inp):
        # --reporter=list: the parser reads list-reporter text, and a configured json or file reporter must not run
        config = forwarded_args(shlex.split(inp.args), ("-c", "--config"))
        step.list_argv = [*base, "--list", "--reporter=list", f"--grep={QUARANTINE_TAG}", *config]
        step.list_parser = parse_playwright_list
    return [step]


def plan_custom(inp: Inputs, cwd: str) -> list[Step]:
    k, n = inp.shard
    cmd = inp.command.replace("{k}", str(k)).replace("{n}", str(n))
    if inp.args:
        cmd += " " + inp.args
    junit = os.path.join(cwd, inp.junit_path) if inp.junit_path else ""
    return [Step("custom", ["bash", "-c", cmd], junit=junit, shell=True)]


def plan(inp: Inputs, cwd: str, tmp: str) -> tuple[list[Step], list[str], str]:
    """(steps, notes, coverage path)."""
    notes: list[str] = []
    if inp.runner == "nextest":
        steps = plan_nextest(inp, cwd, tmp)
    elif inp.runner == "pytest":
        steps = plan_pytest(inp, cwd, tmp, has_split=inp.shard[1] > 1 and pytest_split_installed(cwd, inp))
    elif inp.runner == "vitest":
        steps = plan_vitest(inp, cwd, tmp)
    elif inp.runner == "bun":
        steps = plan_bun(inp, cwd, tmp)
    elif inp.runner == "go":
        steps, notes = plan_go(inp, cwd, tmp, cgo=cgo_available(cwd))
    elif inp.runner == "playwright":
        steps = plan_playwright(inp, cwd, tmp)
    else:
        steps = plan_custom(inp, cwd)
    return steps, notes, coverage_path(inp, cwd, tmp)


def coverage_path(inp: Inputs, cwd: str, tmp: str) -> str:
    if inp.runner == "custom":
        return os.path.join(cwd, inp.coverage_path) if inp.coverage_path else ""
    if inp.coverage == "off":
        return ""
    if inp.runner == "go":
        return os.path.join(tmp, "cover.out")
    if inp.runner in ("vitest", "bun"):
        name = "lcov.info" if inp.coverage == "lcov" else "cobertura-coverage.xml"
        return os.path.join(tmp, "coverage", name)
    return coverage_file(inp, tmp)


def pytest_split_installed(cwd: str, inp: Inputs) -> bool:
    if inp.strategy != "native" or inp.command:
        return False
    try:
        proc = subprocess.run(["uv", "run", "python", "-c", "import pytest_split"], cwd=cwd, capture_output=True, check=False)
        return proc.returncode == 0
    except OSError:
        return False


# --- JUnit ----------------------------------------------------------------------------------------


@dataclass
class Results:
    tests: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    failed_names: list[str] = field(default_factory=list)
    retried: list[str] = field(default_factory=list)  # tests that ran more than once
    times: list[tuple[str, float]] = field(default_factory=list)  # (test id, seconds)


def case_id(case: ET.Element) -> str:
    return ".".join(p for p in (case.get("classname", ""), case.get("name", "")) if p)


def failed_case(case: ET.Element) -> bool:
    return case.find("failure") is not None or case.find("error") is not None


def case_seconds(case: ET.Element) -> float:
    try:
        return float(case.get("time") or 0)
    except ValueError:
        return 0.0


def read_junit(path: str, *, repeats_are_retries: bool = False) -> Results:
    """Totals, failed names, retried names and timings from a JUnit file. Counts test cases, not the
    suite attributes, which some writers leave out or round.

    nextest marks a retried test with flakyFailure, flakyError, rerunFailure or rerunError children.
    pytest-rerunfailures and gotestsum write one testcase per attempt instead: with
    repeats_are_retries, the last attempt is the result, and the test counts as retried when an
    earlier attempt failed. A test that passes on every attempt (`-count=2`) was repeated, not retried."""
    root = ET.parse(path).getroot()
    res = Results()
    named = [(case_id(c), c) for c in root.iter("testcase")]
    if repeats_are_retries:
        last: dict[str, ET.Element] = {}
        for name, case in named:
            if name in last and failed_case(last[name]) and name not in res.retried:
                res.retried.append(name)
            last[name] = case
        named = list(last.items())
    for name, case in named:
        res.tests += 1
        res.times.append((name, case_seconds(case)))
        if any(case.find(tag) is not None for tag in RETRY_TAGS) and name not in res.retried:
            res.retried.append(name)
        if case.find("failure") is not None:
            res.failures += 1
            res.failed_names.append(name)
        elif case.find("error") is not None:
            res.errors += 1
            res.failed_names.append(name)
        elif case.find("skipped") is not None:
            res.skipped += 1
    return res


def slowest(times: list[tuple[str, float]], n: int) -> list[tuple[str, float]]:
    return sorted((t for t in times if t[1] > 0), key=lambda t: (-t[1], t[0]))[:n]


def flaky_from_vitest_events(text: str, cwd: str) -> list[str]:
    """Tests that used a retry, from the lines the vitest reporter wrote (one per retried test, then
    `{"done": n}`). Raises ValueError without the closing line as the last nonblank record, or with a
    closing line whose count is not a nonnegative integer: the reporter never finished, so the file says nothing about the tests
    that ran after it stopped. Tests are told apart by the vitest test id. A name is the file relative
    to cwd, the full test name and, when the project has a name, `[project]`; tests that share a name
    (`test.each` rows with one title) get the test id appended."""
    names: dict[str, str] = {}
    done = False
    for line in text.splitlines():
        if not line.strip():
            continue
        if done:
            raise ValueError("vitest retry report has a record after its closing line")
        event = json.loads(line)
        if not isinstance(event, dict):
            raise TypeError("vitest retry line is not an object")
        if "done" in event:
            count = event["done"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("vitest retry report closing line has no test module count")
            done = True
            continue
        rel = os.path.relpath(event["file"], cwd)
        project = event.get("project")
        names[str(event["id"])] = f"{rel}.{event['name']}" + (f" [{project}]" if project else "")
    if not done:
        raise ValueError("vitest retry report has no closing line")
    shared = {n for n in names.values() if list(names.values()).count(n) > 1}
    return sorted(f"{n} (id {i})" if n in shared else n for i, n in names.items())


def flaky_from_playwright_json(text: str) -> list[str]:
    """Tests with more than one attempt, from the JSON report (status `flaky`, or `unexpected` after
    the last retry). An id holds the file, the describe titles, the test title and the project name.
    Projects are told apart by `projectId`, which Playwright makes unique: tests that share every
    other part of the id (projects with one name, or none) get the project id appended.

    Raises TypeError or KeyError when the document is not a Playwright report: `suites` must be a list, and every
    test must have `results`, a list of attempt objects. Anything else holds no evidence about the test."""
    found: dict[tuple[str, str], str] = {}  # (path, project id) -> display id

    def walk(suite: dict, titles: list[str]) -> None:
        for spec in suite.get("specs", []):
            for t in spec["tests"]:
                attempts = t["results"]
                if not isinstance(attempts, list) or not all(isinstance(a, dict) for a in attempts):
                    raise TypeError("playwright test results are not a list of attempts")
                if len(attempts) > 1:
                    path = " › ".join([spec.get("file", ""), *titles, spec.get("title", "")])
                    shown = f"{path} [{t['projectName']}]" if t.get("projectName") else path
                    found[(path, str(t.get("projectId", t.get("projectName", ""))))] = shown
        for child in suite.get("suites", []):
            walk(child, [*titles, child.get("title", "")])

    report = json.loads(text)
    if not isinstance(report, dict) or not isinstance(report.get("suites"), list):
        raise TypeError("playwright report has no suites list")
    for top in report["suites"]:
        walk(top, [])  # a top-level suite is the file, which each spec names
    shown_all = list(found.values())
    return sorted(
        f"{shown} (project id {json.dumps(pid)})" if shown_all.count(shown) > 1 else shown for (_, pid), shown in found.items()
    )


def read_rerun_events(path: str) -> list[str]:
    """The node ids the pytest rerun plugin wrote, once each; none when nothing was rerun."""
    try:
        with open(path, encoding="utf-8") as f:
            return sorted({ln.strip() for ln in f if ln.strip()})
    except FileNotFoundError:
        return []


def parse_nextest_list(text: str) -> list[str]:
    """`cargo nextest list --message-format json -E <expr>`: the tests the filterset matches."""
    ids = []
    for binary, suite in json.loads(text).get("rust-suites", {}).items():
        for name, case in suite.get("testcases", {}).items():
            if case.get("filter-match", {}).get("status") == "matches":
                ids.append(f"{binary}.{name}")
    return sorted(ids)


def parse_pytest_list(text: str) -> list[str]:
    """`pytest --collect-only` with the ciwf plugin: the node ids on lines that start with LIST_PREFIX."""
    return [ln[len(LIST_PREFIX) :].strip() for ln in text.splitlines() if ln.startswith(LIST_PREFIX)]


def parse_vitest_list(text: str, cwd: str) -> list[str]:
    """`vitest list --json`: [{name, file}]; the file is shown relative to the working directory."""
    start = text.find("[")
    if start < 0:
        return []
    return sorted(f"{os.path.relpath(t['file'], cwd)}.{t['name']}" for t in json.loads(text[start:]) if t.get("file"))


def parse_playwright_list(text: str) -> list[str]:
    """`playwright test --list`: lines like `  a.spec.ts:3:1 › title`, after a `Listing tests:` header."""
    return [ln.strip() for ln in text.splitlines() if ln.startswith("  ") and " › " in ln]


def find_junit(step: Step, started: float) -> str:
    if step.junit:
        return step.junit if os.path.isfile(step.junit) else ""
    if step.junit_glob and os.path.isdir(step.junit_glob):
        found = [
            os.path.join(step.junit_glob, f)
            for f in os.listdir(step.junit_glob)
            if f.endswith(".xml") and os.path.getmtime(os.path.join(step.junit_glob, f)) >= started - 1
        ]
        return max(found, key=os.path.getmtime) if found else ""
    return ""


# --- run --------------------------------------------------------------------------------------------


def resolve(argv: list[str]) -> list[str]:
    return [shutil.which(argv[0]) or argv[0], *argv[1:]]


def run_step(step: Step, cwd: str) -> int:
    print(f"::group::{shlex.join(step.argv)}", flush=True)
    print("::endgroup::", flush=True)
    env = {**os.environ, **step.env}
    try:
        return subprocess.run(resolve(step.argv), cwd=cwd, env=env, check=False).returncode
    except FileNotFoundError:
        gha.annotate("error", f"test: {step.argv[0]} not found on PATH; install it with setup-ci")
        return 127


def sccache_stats() -> str:
    if "sccache" not in os.environ.get("RUSTC_WRAPPER", "") or not shutil.which("sccache"):
        return ""
    try:
        return subprocess.run(["sccache", "--show-stats"], capture_output=True, text=True, check=False).stdout.strip()
    except OSError:
        return ""


def artifact_id(inp: Inputs) -> str:
    k, n = inp.shard
    base = inp.name or f"{inp.runner}-{gha.slug(inp.workdir)}"
    return f"{base}-{gha.env('CIWF_OS', 'os').lower()}-{gha.env('CIWF_ARCH', 'arch').lower()}-{k}of{n}"


def summary(inp: Inputs, label: str, res: Results | None, rc: int, seconds: float, problems: list[str]) -> str:
    k, n = inp.shard
    head = f"### test: {label}, shard {k}/{n}, exit {rc}, {seconds:.0f} s"
    lines = [head, ""]
    if res is not None:
        lines.append(f"{res.tests} tests: {res.failures} failed, {res.errors} errors, {res.skipped} skipped.")
        if res.failed_names:
            lines += ["", "Failed:", ""] + [f"- `{x}`" for x in res.failed_names[:MAX_LISTED]]
            if len(res.failed_names) > MAX_LISTED:
                lines.append(f"- … and {len(res.failed_names) - MAX_LISTED} more")
    lines += [f"- {p}" for p in problems]
    return "\n".join(lines)


def read_retry_report(step: Step, cwd: str) -> list[str] | None:
    """Retried tests from the report a runner wrote besides its JUnit file. None when the step
    expected a report and it is missing, unreadable or not shaped like that runner's report, which
    is no evidence of a clean run. An empty list is a valid report with no retried test."""
    if step.rerun_file:
        return read_rerun_events(step.rerun_file)
    if not step.retry_report:
        return []
    try:
        with open(step.retry_report, encoding="utf-8") as f:
            text = f.read()
        return flaky_from_vitest_events(text, cwd) if step.label == "vitest" else flaky_from_playwright_json(text)
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def slowest_block(times: list[tuple[str, float]], n: int) -> str:
    rows = slowest(times, n)
    if not rows:
        return ""
    return "\n".join(
        [
            f"#### Slowest tests ({len(rows)})",
            "",
            "| seconds | test |",
            "| ---: | --- |",
            *[f"| {sec:.3f} | `{name}` |" for name, sec in rows],
        ]
    )


def listed_block(title: str, note: str, ids: list[str], cap: int | None = MAX_LISTED) -> str:
    shown = ids if cap is None else ids[:cap]
    lines = [f"#### {title} ({len(ids)})", "", note, ""] + [f"- `{x}`" for x in shown]
    if cap is not None and len(ids) > cap:
        lines.append(f"- … and {len(ids) - cap} more")
    return "\n".join(lines)


FLAKY_NOTE = "A retry is a stopgap, not a fix. Every test below needs a bead before this PR merges."


def flaky_block(ids: list[str]) -> str:
    """Every retried test, never capped: each needs its own bead."""
    return listed_block("Retried or flaky tests", FLAKY_NOTE, ids, cap=None)


QUARANTINE_NOTE = "Each quarantined test needs a bead and an owner; a quarantine that is not tracked hides a failing test."


def list_quarantined(step: Step, cwd: str) -> list[str] | None:
    """The quarantined tests, or None when the runner could not list them (the summary then says so)."""
    if not step.list_argv or step.list_parser is None:
        return None
    try:
        env = {**os.environ, **step.list_env}
        proc = subprocess.run(resolve(step.list_argv), cwd=cwd, env=env, capture_output=True, text=True, check=False)
        return step.list_parser(proc.stdout) if proc.returncode == 0 else None
    except (OSError, ValueError, KeyError):
        return None


def baseline_run(event: str, ref: str, default_branch: str) -> bool:
    """A trusted run on the default branch: a push to it, or a schedule (which always runs there)."""
    if event == "schedule":
        return True
    return event == "push" and bool(default_branch) and ref == f"refs/heads/{default_branch}"


def base_commit_present(cwd: str, base: str) -> bool:
    try:
        return (
            subprocess.run(["git", "cat-file", "-e", f"{base}^{{commit}}"], cwd=cwd, capture_output=True, check=False).returncode
            == 0
        )
    except OSError:
        return False


def extra_blocks(
    inp: Inputs, times: list[tuple[str, float]], flaky: list[str], quarantined: list[str] | None, listed: bool
) -> list[str]:
    """Summary sections after the per-step ones: slowest, retried or flaky, quarantined."""
    blocks = []
    if inp.durations and slowest(times, 1):
        blocks.append(slowest_block(times, inp.durations))
    if flaky:
        blocks.append(flaky_block(flaky))
    if quarantine_active(inp):
        if quarantined:
            blocks.append(listed_block("Quarantined tests", QUARANTINE_NOTE, quarantined))
        elif inp.quarantine == "include":
            pass  # nothing tagged, or no listing: not worth a section on every run
        elif listed:
            blocks.append("#### Quarantined tests\n\nNone, or the runner could not list them.")
        else:
            blocks.append("#### Quarantined tests\n\nNot listed: `command` replaces the default command.")
    return blocks


def run() -> int:
    inp = read_inputs()
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    cwd = os.path.join(ws, inp.workdir)
    if not os.path.isdir(cwd):
        raise CiwfError(f"working-directory {inp.workdir} is not a directory")
    if inp.uv_compile_bytecode:
        os.environ.setdefault("UV_COMPILE_BYTECODE", "1")
    inp, policy_notes = apply_policy(inp)
    if inp.affected == "auto" and (why := affected_fallback(inp, cwd)):
        policy_notes.append(f"affected: off, because {why}; every test runs")
        inp = replace(inp, affected="off")
    tmp = os.path.join(os.environ.get("RUNNER_TEMP") or ws, "ciwf-test", artifact_id(inp))
    os.makedirs(tmp, exist_ok=True)
    steps, notes, cov = plan(inp, cwd, tmp)
    for note in [*policy_notes, *notes]:
        gha.annotate("notice", note)
    if inp.flaky != "off":  # presets/vitest/vitest.junit.ts retries when CI_EVENT is merge_group
        os.environ.setdefault("CI_EVENT", inp.event)
    empty_ok = empty_run_allowed(inp)
    failed = False
    junit_files: list[str] = []
    total = Results()
    flaky: set[str] = set()
    quarantined: list[str] | None = None
    quarantine_listed = False
    blocks = []
    for step in steps:
        t0 = time.time()
        rc = run_step(step, cwd)
        seconds = time.time() - t0
        problems: list[str] = []
        res = None
        path = find_junit(step, t0)
        if path:
            try:
                res = read_junit(path, repeats_are_retries=inp.flaky != "off" and inp.runner in ("pytest", "go"))
            except ET.ParseError as exc:
                problems.append(f"JUnit report {path} is not valid XML ({exc})")
            junit_files.append(path)
        elif step.label != "doctests" and (step.junit or step.junit_glob) and not (empty_ok and rc == 0):
            problems.append(f"{step.label} wrote no JUnit report")
        if res is not None:
            for attr in ("tests", "failures", "errors", "skipped"):
                setattr(total, attr, getattr(total, attr) + getattr(res, attr))
            total.failed_names += res.failed_names
            total.times += res.times
            if inp.runner != "pytest":  # pytest's retried tests come from the rerun plugin
                flaky.update(res.retried)
            if res.tests == 0 and not empty_ok:
                problems.append(f"{step.label} ran no tests; a filter or shard that selects nothing fails")
            if res.failures or res.errors:
                failed = True
        found = read_retry_report(step, cwd)
        if found is not None:
            flaky.update(found)
        elif inp.flaky == "fail" or inp.no_retry:  # fail closed: without the report, a retried test could have passed unseen
            problems.append(
                f"{step.label} wrote no usable retry report ({step.retry_report}), so the action cannot confirm that no test was retried"
            )
        else:
            gha.annotate(
                "warning",
                f"test: {step.retry_report} is not a usable retry report; retried tests may be missing from the summary",
            )
        # pytest exits 5 when it collects nothing, which a quarantine-only or changed-only run may do.
        if rc != 0 and not (rc == 5 and inp.runner == "pytest" and empty_ok):
            failed = True
        if problems:
            failed = True
            for p in problems:
                gha.annotate("error", f"test: {p}")
        blocks.append(summary(inp, step.label, res, rc, seconds, problems))
        if step.list_argv:
            quarantine_listed = True
            quarantined = list_quarantined(step, cwd)
    blocks += extra_blocks(inp, total.times, sorted(flaky), quarantined, quarantine_listed)
    if flaky:
        gha.annotate("warning", f"test: {len(flaky)} test(s) were retried or flaky; each needs a bead (see the step summary)")
        if inp.flaky == "fail":
            gha.annotate("error", f"test: flaky is fail, and {len(flaky)} test(s) were retried")
            failed = True
        elif inp.no_retry:  # a per-test retry setting beat the zero-retry flag
            gha.annotate(
                "error",
                f"test: retries are off on {inp.event or 'this event'}, but {len(flaky)} test(s) were retried by a per-test setting; "
                "remove it, or the author never sees the flake",
            )
            failed = True
    stats = sccache_stats()
    if stats:
        blocks.append("#### sccache\n\n```text\n" + stats + "\n```")
    if inp.junit != "off":
        gha.write_summary("\n\n".join(blocks))
    elif flaky:  # junit: off drops the test summary, not the retry list
        gha.write_summary(flaky_block(sorted(flaky)))
    baseline = inp.durations > 0 and baseline_run(inp.event, inp.ref, inp.default_branch)
    upload_junit = bool(junit_files) and inp.junit != "off" and (inp.junit == "artifact" or failed or baseline)
    cov_present = bool(cov) and os.path.isfile(cov)
    if inp.coverage != "off" and not cov_present and not failed:
        gha.annotate("error", f"test: coverage {inp.coverage} was asked, but {cov or 'no file'} was not written")
        failed = True
    ident = artifact_id(inp)
    gha.write_outputs(
        {
            "failed": str(failed).lower(),
            "tests": str(total.tests),
            "junit-path": junit_files[0] if len(junit_files) == 1 else "\n".join(junit_files),
            "coverage-path": cov if cov_present else "",
            "id": ident,
            "flaky": json.dumps(sorted(flaky)),
            "upload-junit": str(upload_junit).lower(),
            "upload-coverage": str(cov_present and inp.coverage_upload == "artifact").lower(),
            "codecov": str(cov_present and inp.coverage_upload == "codecov").lower(),
        }
    )
    print(f"test: {total.tests} tests, failed={str(failed).lower()}")
    return 1 if failed else 0


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] != "run":
        raise CiwfError("usage: python -m ciwf.testrun run")
    return run()


if __name__ == "__main__":
    gha.run_main(main)
