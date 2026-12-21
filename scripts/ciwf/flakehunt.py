"""flake-hunt.yml: repeat tests to find flaky ones (docs/flake-hunt.md).

`python -m ciwf.flakehunt run` refuses the events a flake hunt must never run on (the workflow
refuses them first, before any install), scopes the tests, builds one command per runner that repeats
them, reads the JUnit reports, counts passes and failures per test, and writes the outputs and the
step summary.

Rules:

- A test is flaky when it passed and failed in the same run. A test that failed every time is
  failing, not flaky. The run reports both and never fails on either; only an error fails the job.
- Nothing retries to pass: nextest runs with `--retries 0`, pytest with `-p no:rerunfailures`, and go has no rerun.
- nightly scopes to the tests in files changed in the last 24 hours, plus the quarantined tests.
  weekly runs every test. Both run the quarantined tests apart from the rest, so a quarantined
  test is always listed as quarantined.
- Repeat: nextest `--stress-count` or `--stress-duration`, pytest-repeat `--count`, go `-count`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.testrun import go_patterns, gotestsum

RUNNERS = ("nextest", "pytest", "go")
MODES = ("nightly", "weekly")
DEFAULT_COUNT = {"nightly": 20, "weekly": 5}
MAX_COUNT = 1000
REFUSED_EVENTS = ("pull_request", "pull_request_target", "merge_group")
WINDOW_HOURS = 24
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# renovate: datasource=pypi depName=pytest-repeat
PYTEST_REPEAT_VERSION = "0.9.4"
NEXTEST_PROFILE = "ciwf-flake-hunt"
NEXTEST_QUARANTINE = "test(/::quarantine::/)"
PYTEST_NO_TESTS_RC = 5
PYTEST_PLUGIN = "ciwf_flake_quarantine"
# The quarantine is selected by deselecting items in pytest_collection_modifyitems, not with -m: a -m on
# the command line replaces the repository's own addopts `-m "not integration"`.
PYTEST_PLUGIN_SOURCE = """def pytest_addoption(parser):
    parser.addoption("--ciwf-quarantine", choices=("only", "skip"))


def pytest_collection_modifyitems(config, items):
    mode = config.getoption("--ciwf-quarantine")
    if not mode:
        return
    drop = [i for i in items if (i.get_closest_marker("quarantine") is not None) == (mode == "skip")]
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = [i for i in items if i not in drop]
"""
JUNIT_COUNTS = ("tests", "failures", "errors")
# Exit statuses that mean the runner ran the tests, whatever the outcome (pytest 5: nothing collected;
# nextest 100: a test failed). Any other status is an execution error, with or without a JUnit report:
# a pytest collection error is exit 2 and still writes a report that holds one failing "test". A
# failure status (not 0, not pytest 5) must also be explained by a failed test in the report.
RUN_EXITS = {"nextest": (0, 100), "pytest": (0, 1, PYTEST_NO_TESTS_RC), "go": (0, 1)}
DURATION = re.compile(r"^[1-9][0-9]*[smh]$")
PY_TEST = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
GO_TEST = re.compile(r"_test\.go$")
CARGO_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
GO_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_LISTED = 50


@dataclass
class Inputs:
    mode: str
    runner: str
    count: int
    duration: str = ""
    quarantine_file: str = ""
    root: str = "."
    event: str = ""


@dataclass
class Quarantine:
    """What the runner selects as quarantined. Empty when the runner has no quarantine to run."""

    nextest_filter: str = ""
    go_names: list[str] = field(default_factory=list)
    marker: bool = False  # pytest marker `quarantine`


@dataclass
class Step:
    label: str
    argv: list[str]
    junit: str
    quarantine: bool = False  # selects the quarantined tests
    env: dict[str, str] = field(default_factory=dict)  # added to the environment of the step


@dataclass
class Tally:
    passed: int = 0
    failed: int = 0
    quarantined: bool = False


# --- inputs ---------------------------------------------------------------------------------------


def refuse_event(event: str) -> None:
    if event in REFUSED_EVENTS:
        raise CiwfError(
            f"flake-hunt reports flaky tests and never gates a change: it does not run on {event}. "
            "Call it from a schedule or workflow_dispatch job, and do not make it a required check"
        )


def parse_count(raw: str, mode: str) -> int:
    text = raw.strip() or "0"
    if not re.fullmatch(r"[0-9]+", text) or int(text) > MAX_COUNT:
        raise CiwfError(f"count must be a whole number from 0 to {MAX_COUNT}, not '{raw}'")
    return int(text) or DEFAULT_COUNT[mode]


def read_inputs() -> Inputs:
    mode = gha.env("CIWF_MODE")
    runner = gha.env("CIWF_RUNNER")
    if mode not in MODES:
        raise CiwfError(f"mode must be one of {', '.join(MODES)}, not '{mode}'")
    if runner not in RUNNERS:
        raise CiwfError(f"runner must be one of {', '.join(RUNNERS)}, not '{runner}'")
    duration = gha.env("CIWF_DURATION")
    raw_count = gha.env("CIWF_COUNT")
    if duration:
        if not DURATION.match(duration):
            raise CiwfError(f"duration must be a number and s, m or h, for example 90m, not '{duration}'")
        if runner != "nextest":
            raise CiwfError("duration is for runner nextest (--stress-duration); the other runners take count")
        if raw_count not in ("", "0"):
            raise CiwfError("set count or duration, not both")
    quarantine_file = gha.env("CIWF_QUARANTINE_FILE")
    if quarantine_file:
        quarantine_file = gha.normalize_root(quarantine_file)
    return Inputs(
        mode=mode,
        runner=runner,
        count=parse_count(raw_count, mode),
        duration=duration,
        quarantine_file=quarantine_file,
        root=gha.normalize_root(gha.env("CIWF_ROOT", ".")),
        event=gha.env("CIWF_EVENT"),
    )


# --- changed files and scope ----------------------------------------------------------------------


def since_commit(cwd: str, hours: int = WINDOW_HOURS, now: datetime | None = None) -> str:
    """The newest commit at or before `hours` ago. The empty tree (every file counts as changed) when history starts later."""
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=hours)
    out = gha.git("rev-list", "-1", f"--before={cutoff.isoformat(timespec='seconds')}", "HEAD", cwd=cwd)
    return out.strip() or EMPTY_TREE


def changed_files(cwd: str, hours: int = WINDOW_HOURS, now: datetime | None = None) -> tuple[str, list[str]]:
    """(base commit, repository-relative paths changed since it, deleted files left out)."""
    base = since_commit(cwd, hours, now)
    out = gha.git("diff", "--name-only", "-z", "--diff-filter=d", base, "HEAD", "--", cwd=cwd)
    return base, [p for p in out.split("\0") if p]


def cargo_packages(cwd: str) -> dict[str, str]:
    """Directory (relative to cwd, '.' for the root) -> package name, for every tracked Cargo.toml with a [package]."""
    found = {}
    for path in gha.tracked_files(".", cwd=cwd):
        if os.path.basename(path) != "Cargo.toml":
            continue
        try:
            with open(os.path.join(cwd, path), "rb") as f:
                package = tomllib.load(f).get("package", {})
        except (OSError, tomllib.TOMLDecodeError):
            continue
        name = package.get("name", "") if isinstance(package, dict) else ""
        if CARGO_NAME.match(str(name)):
            found[os.path.dirname(path) or "."] = name
    return found


def owning_package(path: str, packages: dict[str, str]) -> str | None:
    """The package whose directory is the deepest one containing path; the root package ('.') is depth 0."""
    best = None
    for directory, name in packages.items():
        inside = directory == "." or path.startswith(directory + "/")
        depth = 0 if directory == "." else directory.count("/") + 1
        if inside and (best is None or depth > best[0]):
            best = (depth, name)
    return best[1] if best else None


def scope(runner: str, files: list[str], packages: dict[str, str]) -> list[str]:
    """Changed root-relative paths -> the selectors that run the tests in them, sorted and unique.

    nextest: package names of changed .rs files and package manifests. pytest: the changed test
    files. go: the package directories of changed _test.go files."""
    if runner == "nextest":
        names = {owning_package(f, packages) for f in files if f.endswith(".rs") or os.path.basename(f) == "Cargo.toml"}
        return sorted(n for n in names if n)
    if runner == "pytest":
        return sorted(f for f in files if PY_TEST.search(f))
    return sorted({"./" + os.path.dirname(f) if os.path.dirname(f) else "." for f in files if GO_TEST.search(f)})


def to_root_files(files: list[str], root: str) -> list[str]:
    return [p for p in (gha.to_root(f, root) for f in files) if p is not None]


# --- quarantine -----------------------------------------------------------------------------------


def read_list(path: str) -> list[str]:
    """Non-empty lines of a file, comments (#) removed."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = [line.split("#", 1)[0].strip() for line in f]
    except OSError as exc:
        raise CiwfError(f"quarantine-file {path} is not readable ({exc.strerror})") from exc
    return [line for line in lines if line]


def load_quarantine(inp: Inputs, cwd: str) -> tuple[Quarantine, list[str]]:
    """(quarantine, notices). nextest: a filterset from the file, else test(/::quarantine::/). go: test names from
    the file. pytest: the marker, fixed; a file there is ignored with a notice."""
    if inp.runner not in ("nextest", "go"):
        notes = []
        if inp.quarantine_file:
            notes.append("quarantine-file is ignored for pytest: it selects quarantined tests by the marker `quarantine`")
        return Quarantine(marker=True), notes
    lines = read_list(os.path.join(cwd, inp.quarantine_file)) if inp.quarantine_file else []
    if inp.quarantine_file and not lines:
        raise CiwfError(f"quarantine-file {inp.quarantine_file} lists nothing; remove the input or add the quarantine")
    if inp.runner == "nextest":
        return Quarantine(nextest_filter=" ".join(lines) or NEXTEST_QUARANTINE), []
    bad = [n for n in lines if not GO_NAME.match(n)]
    if bad:
        raise CiwfError(f"quarantine-file for go lists top-level test names, one per line; not a test name: {bad[0]}")
    return Quarantine(go_names=lines), []


def has_quarantine(q: Quarantine) -> bool:
    return bool(q.nextest_filter or q.go_names or q.marker)


# --- commands -------------------------------------------------------------------------------------


def nextest_tool_config(path: str, junit: str) -> None:
    """A tool config with a profile of our own: JUnit at an absolute path, no fail-fast, whatever the repository's
    profiles say. The repository's retries are overridden by --retries 0 on the command line."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'[profile.{NEXTEST_PROFILE}]\nfail-fast = false\n\n[profile.{NEXTEST_PROFILE}.junit]\npath = "{junit}"\n')


def nextest_expression(packages: list[str], q: Quarantine, quarantined: bool) -> str:
    if quarantined:
        return f"({q.nextest_filter})"
    parts = [f"({' | '.join(f'package(={p})' for p in packages)})"] if packages else []
    return " & ".join([*parts, f"not ({q.nextest_filter})"])


def split_duration(duration: str, parts: int) -> str:
    """A duration such as 3h shared by `parts` runs: whole seconds when they divide evenly, else milliseconds."""
    millis = int(duration[:-1]) * {"s": 1000, "m": 60_000, "h": 3_600_000}[duration[-1]] // parts
    return f"{millis // 1000}s" if millis % 1000 == 0 else f"{millis}ms"


def plan_nextest(inp: Inputs, selectors: list[str], q: Quarantine, tmp: str) -> list[Step]:
    """One nextest run for the changed tests and one for the quarantine; a duration is shared between them."""
    wanted = [("changed", inp.mode == "weekly" or bool(selectors)), ("quarantine", True)]
    runs = [(label, label == "quarantine") for label, on in wanted if on]
    duration = split_duration(inp.duration, len(runs)) if inp.duration and runs else inp.duration
    repeat = ["--stress-duration", duration] if inp.duration else ["--stress-count", str(inp.count)]
    steps = []
    for label, quarantined in runs:
        junit = os.path.join(tmp, f"nextest-{label}.xml")
        config = os.path.join(tmp, f"nextest-{label}.toml")
        nextest_tool_config(config, junit)
        expr = nextest_expression(selectors if inp.mode == "nightly" else [], q, quarantined)
        argv = [
            *["cargo", "nextest", "run", "--workspace", "--locked", "--profile", NEXTEST_PROFILE],
            *["--tool-config-file", f"ciwf:{config}", "--no-fail-fast", "--retries", "0", "--no-tests=pass"],
            *repeat,
            # The repository's profile.default.default-filter may exclude slow or quarantined tests, and our profile
            # inherits it; both selections here are explicit.
            *["--ignore-default-filter", "-E", expr],
        ]
        steps.append(Step(label, argv, junit, quarantine=quarantined))
    return steps


def write_pytest_plugin(tmp: str) -> str:
    """Write the quarantine plugin; -> its directory, for PYTHONPATH."""
    with open(os.path.join(tmp, f"{PYTEST_PLUGIN}.py"), "w", encoding="utf-8") as f:
        f.write(PYTEST_PLUGIN_SOURCE)
    return tmp


def dot_slash(path: str) -> str:
    """A relative path as a selector that cannot be read as an option when it starts with a dash."""
    return "./" + path


def plan_pytest(inp: Inputs, selectors: list[str], tmp: str) -> list[Step]:
    # -p no:rerunfailures: a rerun or a `flaky` mark would retry an iteration to green. A `--reruns` in the
    # repository's addopts then fails the run with a usage error (exit 4), which is an error verdict.
    base = ["uv", "run", "--with", f"pytest-repeat=={PYTEST_REPEAT_VERSION}", "pytest", "-q", "-p", "no:rerunfailures"]
    base += ["--count", str(inp.count), "-p", PYTEST_PLUGIN]
    plugin_dir = write_pytest_plugin(tmp)
    env = {"PYTHONPATH": os.pathsep.join(p for p in (plugin_dir, os.environ.get("PYTHONPATH", "")) if p)}
    steps = []
    for label, quarantined in (("changed", False), ("quarantine", True)):
        if inp.mode == "nightly" and not quarantined and not selectors:
            continue
        junit = os.path.join(tmp, f"pytest-{label}.xml")
        select = ["--ciwf-quarantine", "only" if quarantined else "skip"]
        paths = [] if quarantined or inp.mode == "weekly" else [dot_slash(s) for s in selectors]
        steps.append(Step(label, [*base, f"--junitxml={junit}", *select, *paths], junit, quarantine=quarantined, env=env))
    return steps


def plan_go(inp: Inputs, cwd: str, selectors: list[str], q: Quarantine, tmp: str) -> list[Step]:
    names = "^(" + "|".join(q.go_names) + ")$"
    steps = []
    for label, quarantined in (("changed", False), ("quarantine", True)):
        if quarantined and not q.go_names:
            continue
        if inp.mode == "nightly" and not quarantined and not selectors:
            continue
        junit = os.path.join(tmp, f"go-{label}.xml")
        pick = [] if not q.go_names else ["-run", names] if quarantined else ["-skip", names]
        targets = selectors if inp.mode == "nightly" and not quarantined else go_patterns(cwd)
        argv = [*gotestsum(), "--junitfile", junit, "--format", "testname", "--", f"-count={inp.count}", *pick, *targets]
        steps.append(Step(label, argv, junit, quarantine=quarantined))
    return steps


def plan(inp: Inputs, cwd: str, selectors: list[str], q: Quarantine, tmp: str) -> list[Step]:
    if inp.runner == "nextest":
        return plan_nextest(inp, selectors, q, tmp)
    if inp.runner == "pytest":
        return plan_pytest(inp, selectors, tmp)
    return plan_go(inp, cwd, selectors, q, tmp)


# --- JUnit ----------------------------------------------------------------------------------------


def strip_repeat(name: str, count: int) -> str:
    """pytest-repeat renames test_x to test_x[k-N] and test_x[p] to test_x[p-k-N]; give back the original name."""
    m = re.search(rf"\[(?:(.*)-)?[0-9]+-{count}\]$", name)
    if not m:
        return name
    return name[: m.start()] + (f"[{m.group(1)}]" if m.group(1) else "")


def junit_count(element: ET.Element, attribute: str) -> int:
    raw = element.get(attribute, "")
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"<{element.tag}> has no whole-number {attribute} attribute")
    return int(raw)


def read_junit(path: str, runner: str, count: int) -> tuple[list[tuple[str, bool]], int]:
    """(test id and passed for every executed test case, errors the report counts outside its test cases).
    Skipped cases are not counted. Raises ET.ParseError or ValueError unless the report has the shape its writer
    always gives it: nextest and gotestsum put the whole-number `tests`, `failures` and `errors` counts on the
    root `testsuites`, pytest on each `testsuite`. An empty or foreign document is no evidence that nothing failed.
    Only gotestsum's `errors` is read as a count of its own: it counts the packages that did not build or run,
    and those have no test case."""
    root = ET.parse(path).getroot()
    if root.tag != "testsuites":
        raise ValueError(f"the root element is <{root.tag}>, not <testsuites>")
    counted = list(root.findall("testsuite")) if runner == "pytest" else [root]
    if not counted:
        raise ValueError("no <testsuite> element")
    for element in counted:
        for attribute in JUNIT_COUNTS:
            junit_count(element, attribute)
    out = []
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            continue
        name = case.get("name", "")
        if runner == "pytest":
            name = strip_repeat(name, count)
        classname = case.get("classname", "")
        test_id = ".".join(p for p in (classname, name) if p)
        out.append((test_id, case.find("failure") is None and case.find("error") is None))
    return out, junit_count(root, "errors") if runner == "go" else 0


def aggregate(outcomes: Iterable[tuple[str, bool, bool]]) -> dict[str, Tally]:
    """(test id, passed, quarantined) -> one tally per test."""
    tallies: dict[str, Tally] = {}
    for test_id, passed, quarantined in outcomes:
        t = tallies.setdefault(test_id, Tally())
        if passed:
            t.passed += 1
        else:
            t.failed += 1
        t.quarantined = t.quarantined or quarantined
    return tallies


def classify(tallies: dict[str, Tally]) -> dict[str, list[dict]]:
    """flaky: passed and failed. failing: failed every run. quarantined: every quarantined test, with its counts."""

    def entry(test_id: str, t: Tally) -> dict:
        return {"test": test_id, "passed": t.passed, "failed": t.failed, "quarantined": t.quarantined}

    ordered = sorted(tallies.items(), key=lambda kv: (-kv[1].failed, kv[0]))
    return {
        "flaky": [entry(i, t) for i, t in ordered if t.passed and t.failed],
        "failing": [entry(i, t) for i, t in ordered if t.failed and not t.passed],
        "quarantined": [entry(i, t) for i, t in ordered if t.quarantined],
    }


def verdict(classes: dict[str, list[dict]], tests: int, errors: list[str]) -> str:
    if errors:
        return "error"
    if tests == 0:
        return "empty"
    return "fail" if classes["flaky"] or classes["failing"] else "pass"


def summary(inp: Inputs, classes: dict[str, list[dict]], tests: int, base: str, selectors: list[str], problems: list[str]) -> str:
    repeat = f"for {inp.duration}" if inp.duration else f"{inp.count} times"
    since = "the start of history" if base == EMPTY_TREE else base[:12]
    where = "every test"
    if inp.mode == "nightly":
        where = f"{len(selectors)} changed selector(s) since {since}, and the quarantine"
    lines = [f"### flake-hunt: {inp.mode}, {inp.runner}, {repeat}", "", f"{tests} tests ran: {where}.", ""]

    def listing(title: str, items: list[dict], note: str, cap: int | None = MAX_LISTED) -> None:
        if not items:
            return
        lines.extend([f"**{title}** ({len(items)})", ""])
        lines.extend(
            f"- `{e['test']}`: {e['passed']} passed, {e['failed']} failed{' (quarantined)' if e['quarantined'] else ''}. {note}".rstrip()
            for e in items[:cap]
        )
        if cap is not None and len(items) > cap:
            lines.append(f"- and {len(items) - cap} more, in the `results` output")
        lines.append("")

    listing("Flaky", classes["flaky"], "Needs a bead.", cap=None)
    listing("Failed every run", classes["failing"], "Broken, not flaky.")
    quiet = [e for e in classes["quarantined"] if not e["failed"]]
    listing("Quarantined, no failure in this run", quiet, "A candidate to leave quarantine.")
    if not classes["flaky"] and not classes["failing"]:
        lines.extend(["No flaky tests.", ""])
    lines.extend(f"- {p}" for p in problems)
    return "\n".join(lines)


# --- run ------------------------------------------------------------------------------------------


def run_step(step: Step, cwd: str) -> int:
    print(f"::group::{step.label}: {shlex.join(step.argv)}", flush=True)
    print("::endgroup::", flush=True)
    if os.path.isfile(step.junit):
        os.remove(step.junit)  # a report left by an earlier run is no evidence for this one
    try:
        argv = [shutil.which(step.argv[0]) or step.argv[0], *step.argv[1:]]
        return subprocess.run(argv, cwd=cwd, env={**os.environ, **step.env}, check=False).returncode
    except FileNotFoundError:
        gha.annotate("error", f"flake-hunt: {step.argv[0]} not found on PATH; install it with setup")
        return 127


def collect(inp: Inputs, steps: list[Step], cwd: str) -> tuple[list[tuple[str, bool, bool]], list[str], list[str]]:
    """Run each step. -> (outcomes, problems that make the verdict `error`, notices)."""
    outcomes: list[tuple[str, bool, bool]] = []
    errors: list[str] = []
    notices: list[str] = []
    for step in steps:
        rc = run_step(step, cwd)
        bad_exit = rc not in RUN_EXITS[inp.runner]
        if bad_exit:
            errors.append(f"{step.label}: {inp.runner} exited {rc}; it did not finish running the tests")
        if not os.path.isfile(step.junit):
            # Every runner writes a report when it runs no test (nextest and gotestsum with zero tests, pytest with
            # none collected), so only pytest's own exit status confirms that no test ran.
            if inp.runner == "pytest" and rc == PYTEST_NO_TESTS_RC:
                notices.append(f"{step.label}: no tests ran (exit {rc})")
            elif not bad_exit:
                errors.append(f"{step.label}: no JUnit report was written (exit {rc})")
            continue
        try:
            read, suite_errors = read_junit(step.junit, inp.runner, inp.count)
        except (ET.ParseError, ValueError) as exc:
            errors.append(f"{step.label}: the JUnit report is not valid ({exc})")
            continue
        outcomes += [(i, ok, step.quarantine) for i, ok in read]
        if suite_errors:
            errors.append(
                f"{step.label}: {inp.runner} counted {suite_errors} error(s) outside its tests; a package did not build or run"
            )
        failure_exit = rc != 0 and not (inp.runner == "pytest" and rc == PYTEST_NO_TESTS_RC)
        if failure_exit and not bad_exit and not suite_errors and not any(not ok for _, ok in read):
            errors.append(f"{step.label}: {inp.runner} exited {rc} but its report lists no failed test; the run itself failed")
    return outcomes, errors, notices


def run() -> int:
    inp = read_inputs()
    refuse_event(inp.event)
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    cwd = os.path.join(ws, inp.root)
    if not os.path.isdir(cwd):
        raise CiwfError(f"root {inp.root} is not a directory")
    tmp = os.path.join(os.environ.get("RUNNER_TEMP") or ws, "ciwf-flake-hunt")
    os.makedirs(tmp, exist_ok=True)
    base, selectors = "", []
    if inp.mode == "nightly":
        base, changed = changed_files(cwd)
        selectors = scope(inp.runner, to_root_files(changed, inp.root), cargo_packages(cwd) if inp.runner == "nextest" else {})
    quarantine, notices = load_quarantine(inp, cwd)
    steps = plan(inp, cwd, selectors, quarantine, tmp)
    outcomes, errors, more = collect(inp, steps, cwd)
    notices += more
    for n in notices:
        gha.annotate("notice", f"flake-hunt: {n}")
    for e in errors:
        gha.annotate("error", f"flake-hunt: {e}")
    tallies = aggregate(outcomes)
    classes = classify(tallies)
    result = verdict(classes, len(tallies), errors)
    results = {
        "mode": inp.mode,
        "runner": inp.runner,
        "since": base,
        "selectors": selectors,
        "tests": len(tallies),
        **classes,
        "errors": errors,
    }
    gha.write_summary(summary(inp, classes, len(tallies), base, selectors, [*errors, *notices]))
    gha.write_outputs(
        {
            "verdict": result,
            "flaky": json.dumps(classes["flaky"], separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
        }
    )
    print(f"flake-hunt: {result}, {len(tallies)} tests, {len(classes['flaky'])} flaky, {len(classes['failing'])} failing")
    return 1 if result == "error" else 0


def main() -> int:
    if sys.argv[1:] != ["run"]:
        raise CiwfError("usage: python -m ciwf.flakehunt run")
    try:
        return run()
    except CiwfError:
        gha.write_outputs({"verdict": "error", "flaky": "[]", "results": "{}"})
        raise


if __name__ == "__main__":
    gha.run_main(main)
