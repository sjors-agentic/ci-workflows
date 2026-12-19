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
from dataclasses import dataclass, field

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


@dataclass
class Step:
    """One command of the plan, with where its JUnit report lands."""

    label: str
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    junit: str = ""  # path the runner writes; empty when unknown (custom without junit-path)
    junit_glob: str = ""  # nextest: a directory searched for the report
    shell: bool = False


# --- inputs -------------------------------------------------------------------------------------


def choice(name: str, value: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise CiwfError(f"{name} must be one of {', '.join(choices)}, not '{value}'")
    return value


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
    return inp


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
    tool = ["--tool-config-file", f"ciwf:{nextest_tool_config(tmp)}"]
    shard = ["--partition", f"hash:{k}/{n}"] if n > 1 else []
    no_tests = [] if any(a.startswith("--no-tests") for a in extra) else ["--no-tests=fail"]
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
    steps = [Step("nextest", [*base, *tool, *feats, *archive, *shard, *no_tests, *extra], junit_glob=nextest_junit_dir(cwd))]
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


def plan_pytest(inp: Inputs, cwd: str, tmp: str, *, has_split: bool) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else ["uv", "run", "pytest", "-q"]
    junit = os.path.join(tmp, "junit.xml")
    flags = [f"--junitxml={junit}"]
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
    return [Step("pytest", [*base, *flags, *shlex.split(inp.args), *files], junit=junit)]


def plan_vitest(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else [*js_exec(cwd), "vitest", "run"]
    junit = os.path.join(tmp, "junit.xml")
    flags = ["--reporter=default", "--reporter=junit", f"--outputFile.junit={junit}"]
    if inp.coverage != "off":
        reporter = "lcov" if inp.coverage == "lcov" else "cobertura"
        flags += ["--coverage.enabled", f"--coverage.reporter={reporter}", f"--coverage.reportsDirectory={tmp}/coverage"]
    files: list[str] = []
    if n > 1:
        if inp.strategy == "native":
            flags.append(f"--shard={k}/{n}")
        else:
            files = shard_items(test_files(cwd, VITEST_TEST), inp.shard, "vitest files")
    return [Step("vitest", [*base, *flags, *shlex.split(inp.args), *files], junit=junit)]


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
    argv = [*gotestsum(), "--junitfile", junit, "--format", "testname", "--", *base[2:], *shlex.split(inp.args), *targets]
    if base[:2] != ["go", "test"]:
        raise CiwfError("runner go runs go test through gotestsum; command must start with 'go test'")
    return [Step("go", argv, junit=junit)], notes


def plan_playwright(inp: Inputs, cwd: str, tmp: str) -> list[Step]:
    k, n = inp.shard
    base = shlex.split(inp.command) if inp.command else [*js_exec(cwd), "playwright", "test"]
    junit = os.path.join(tmp, "junit.xml")
    if inp.coverage != "off":
        raise CiwfError("runner playwright has no coverage")
    flags = ["--reporter=line,junit"] + ([f"--shard={k}/{n}"] if n > 1 else [])
    return [Step("playwright", [*base, *flags, *shlex.split(inp.args)], env={"PLAYWRIGHT_JUNIT_OUTPUT_FILE": junit}, junit=junit)]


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


def read_junit(path: str) -> Results:
    """Totals and failed test names from a JUnit file. Counts test cases, not the suite attributes,
    which some writers leave out or round."""
    root = ET.parse(path).getroot()
    res = Results()
    for case in root.iter("testcase"):
        res.tests += 1
        name = ".".join(p for p in (case.get("classname", ""), case.get("name", "")) if p)
        if case.find("failure") is not None:
            res.failures += 1
            res.failed_names.append(name)
        elif case.find("error") is not None:
            res.errors += 1
            res.failed_names.append(name)
        elif case.find("skipped") is not None:
            res.skipped += 1
    return res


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


def run() -> int:
    inp = read_inputs()
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    cwd = os.path.join(ws, inp.workdir)
    if not os.path.isdir(cwd):
        raise CiwfError(f"working-directory {inp.workdir} is not a directory")
    tmp = os.path.join(os.environ.get("RUNNER_TEMP") or ws, "ciwf-test", artifact_id(inp))
    os.makedirs(tmp, exist_ok=True)
    steps, notes, cov = plan(inp, cwd, tmp)
    for note in notes:
        gha.annotate("notice", note)
    failed = False
    junit_files: list[str] = []
    total = Results()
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
                res = read_junit(path)
            except ET.ParseError as exc:
                problems.append(f"JUnit report {path} is not valid XML ({exc})")
            junit_files.append(path)
        elif step.label != "doctests" and (step.junit or step.junit_glob):
            problems.append(f"{step.label} wrote no JUnit report")
        if res is not None:
            for attr in ("tests", "failures", "errors", "skipped"):
                setattr(total, attr, getattr(total, attr) + getattr(res, attr))
            total.failed_names += res.failed_names
            if res.tests == 0:
                problems.append(f"{step.label} ran no tests; a filter or shard that selects nothing fails")
            if res.failures or res.errors:
                failed = True
        if rc != 0:
            failed = True
        if problems:
            failed = True
            for p in problems:
                gha.annotate("error", f"test: {p}")
        blocks.append(summary(inp, step.label, res, rc, seconds, problems))
    stats = sccache_stats()
    if stats:
        blocks.append("#### sccache\n\n```text\n" + stats + "\n```")
    if inp.junit != "off":
        gha.write_summary("\n\n".join(blocks))
    upload_junit = bool(junit_files) and (inp.junit == "artifact" or (inp.junit == "summary" and failed))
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
