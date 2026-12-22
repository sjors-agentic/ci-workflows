"""test-report.yml: merge the JUnit files of a run, compare test cost with a baseline, add diff coverage.

    python -m ciwf.testreport baseline        # fetch the default-branch baseline; never fails the job
    python -m ciwf.testreport need-coverage   # choose whether the coverage artifacts are downloaded
    python -m ciwf.testreport plan-coverage   # choose whether diff-cover runs
    python -m ciwf.testreport diff-coverage   # run diff-cover over the planned files
    python -m ciwf.testreport report          # the summary, the outputs and the exit code

The artifacts come from the caller's CI, and a fork pull request writes them: they are data. Files
are size-capped, the JUnit parser refuses a DTD (no entities, so no expansion and no file reads), and
nothing in them is evaluated or run. Coverage XML may carry only the Cobertura DTD declaration, which is
removed before diff-cover reads the file. Test names reach the summary only inside escaped code spans.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

from ciwf import gha
from ciwf.gha import CiwfError

MAX_FILES = 500
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_CASES = 200_000
MAX_DEPTH = 40
MAX_NAME = 300
TOP_N = 20
LIST_CAP = 50

FAILED_TAGS = {"failure", "error"}
FLAKY_TAGS = {"flakyFailure", "flakyError"}
RERUN_TAGS = {"rerunFailure", "rerunError"}
CASE_TAGS = FAILED_TAGS | FLAKY_TAGS | RERUN_TAGS | {"skipped"}
FAIL_ON = ("never", "budget", "coverage", "both")
DIFF_MODES = ("off", "report", "gate")


class ReportError(Exception):
    """An artifact the report cannot read: oversize, not XML, or carrying a DTD."""


class CaseLimitError(ReportError):
    """More test cases than the limit allows."""


class NotJunitError(ReportError):
    """Well-formed XML whose root is not <testsuites> or <testsuite>, such as a Cobertura <coverage> file."""


JUNIT_ROOTS = {"testsuites", "testsuite"}


@dataclass
class Case:
    """One <testcase> element: a single attempt."""

    source: str
    classname: str
    name: str
    time: float
    retry_time: float = 0.0  # time of the failed attempts that <flakyFailure> and <rerunFailure> record
    failed: bool = False
    skipped: bool = False
    flaky_marker: bool = False
    rerun_marker: bool = False
    go: bool = False  # its <testsuite> carries gotestsum's go.version property: a slash in the name marks a subtest


@dataclass
class Test:
    """A test over all its attempts. `time` is the recorded time; `cost` drops the time its subtests already counted."""

    source: str
    classname: str
    name: str
    time: float
    cost: float
    outcome: str  # pass, fail or skip
    attempts: int
    flaky: bool  # passed after at least one failed attempt
    retried: bool
    go: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.classname, self.name)

    @property
    def id(self) -> str:
        return f"{self.classname}::{self.name}" if self.classname else self.name


# --- JUnit parsing --------------------------------------------------------------------------------


def _seconds(raw: str | None) -> float:
    try:
        value = float(raw or 0)
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _reject_dtd(*_args: object) -> None:
    raise ReportError("it declares a DTD or an entity")


def _parser() -> expat.XMLParserType:
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    return parser


def parse_junit(data: bytes, source: str, max_cases: int | None = None) -> list[Case]:
    """Every <testcase> with the markers on its direct children. Streams through expat: no tree, no DTD.

    More than `max_cases` test cases (MAX_CASES by default) is an error, and so is a root other than
    <testsuites> or <testsuite> (NotJunitError).
    """
    limit = MAX_CASES if max_cases is None else max_cases
    cases: list[Case] = []
    depth = 0
    open_case: list[tuple[Case, int]] = []  # the case being read and its depth; never more than one
    go_suite = False  # the current <testsuite> has a go.version property

    def start(tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth, go_suite
        depth += 1
        if depth > MAX_DEPTH:
            raise ReportError(f"elements nest deeper than {MAX_DEPTH}")
        if depth == 1 and tag not in JUNIT_ROOTS:
            raise NotJunitError(f"its root is <{tag}>, not <testsuites> or <testsuite>")
        if tag == "testsuite":
            go_suite = False
        elif tag == "property" and attrs.get("name") == "go.version":
            go_suite = True
        if tag == "testcase" and not open_case:
            if len(cases) >= limit:
                raise CaseLimitError(f"more than {MAX_CASES} test cases")
            case = Case(source, attrs.get("classname", ""), attrs.get("name", ""), _seconds(attrs.get("time")))
            case.go = go_suite
            # GoogleTest writes a disabled test as status="notrun" result="suppressed", with no <skipped> child
            case.skipped = attrs.get("status") == "notrun"
            open_case.append((case, depth))
        elif open_case and depth == open_case[0][1] + 1 and tag in CASE_TAGS:
            case = open_case[0][0]
            if tag in FAILED_TAGS:
                case.failed = True
            elif tag in FLAKY_TAGS:
                case.flaky_marker = True
                case.retry_time += _seconds(attrs.get("time"))
            elif tag in RERUN_TAGS:
                case.rerun_marker = True
                case.retry_time += _seconds(attrs.get("time"))
            else:
                # a skip, whatever its reason says: pytest-rerunfailures writes a retry as a failed and
                # a passed testcase, never as a skip
                case.skipped = True

    def end(_tag: str) -> None:
        nonlocal depth
        if open_case and depth == open_case[0][1]:
            cases.append(open_case.pop()[0])
        depth -= 1

    def doctype(name: str, _system_id: str | None, _public_id: str | None, has_internal_subset: bool) -> None:
        # a DOCTYPE names the root first: a coverage report (Istanbul declares the external Cobertura DTD, which is
        # never fetched) is not JUnit. An internal subset, and any DTD on a JUnit root, is still refused.
        if name not in JUNIT_ROOTS and not has_internal_subset:
            raise NotJunitError(f"its root is <{name}>, not <testsuites> or <testsuite>")
        _reject_dtd()

    parser = _parser()
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise ReportError(f"not well-formed XML ({exc})") from exc
    return cases


COBERTURA_DTDS = {
    "http://cobertura.sourceforge.net/xml/coverage-04.dtd",
    "https://raw.githubusercontent.com/cobertura/web/master/htdocs/xml/coverage-04.dtd",
}
DOCTYPE = re.compile(rb"<!DOCTYPE[^\[>]*>")


def _allow_cobertura_dtd(name: str, system_id: str | None, public_id: str | None, has_internal_subset: bool) -> None:
    if name != "coverage" or system_id not in COBERTURA_DTDS or public_id is not None or has_internal_subset:
        raise ReportError("it declares a DTD or an entity")


def sanitize_coverage_xml(data: bytes) -> bytes:
    """A coverage XML without its DOCTYPE. Istanbul and coverage.py declare the external Cobertura DTD, which
    no parser here fetches; that one declaration is dropped and the result must parse with no DTD at all.
    Any other DOCTYPE, and any entity declaration, is refused."""
    parser = _parser()
    parser.StartDoctypeDeclHandler = _allow_cobertura_dtd
    try:
        parser.Parse(data, True)
        clean = DOCTYPE.sub(b"", data, count=1)
        _parser().Parse(clean, True)
    except expat.ExpatError as exc:
        raise ReportError(f"not well-formed XML ({exc})") from exc
    return clean


def merge(cases: list[Case]) -> list[Test]:
    """Group attempts of one test (same artifact, class and name) and settle its outcome.

    A flaky test passed after a failed attempt, or carries a flaky marker (nextest, surefire, Playwright). A
    last attempt that failed is a failure, whatever came before; so is a failed attempt followed by a skip,
    since no attempt passed. Names are the identity, whole: only the display and the outputs cut them. The time of a test adds the time of the
    failed attempts its markers record: those reporters put only one attempt in the testcase time. A parent that has subtests (gotestsum, recognised by its go.version property,
    reports `TestA` and `TestA/b`) keeps only the time its subtests did not use.
    """
    groups: dict[tuple[str, str, str], list[Case]] = {}
    for case in cases:
        groups.setdefault((case.source, case.classname, case.name), []).append(case)
    tests: list[Test] = []
    for (source, classname, name), attempts in groups.items():
        failed_before = any(a.failed for a in attempts[:-1])
        marked = any(a.flaky_marker for a in attempts)
        rerun = any(a.rerun_marker for a in attempts)
        if attempts[-1].failed or (failed_before and attempts[-1].skipped):
            outcome, flaky = "fail", False
        elif failed_before or marked or rerun:
            outcome, flaky = "pass", True
        elif all(a.skipped for a in attempts):
            outcome, flaky = "skip", False
        else:
            outcome, flaky = "pass", False
        total = sum(a.time + a.retry_time for a in attempts)
        tests.append(
            Test(
                source,
                classname,
                name,
                total,
                total,
                outcome,
                len(attempts),
                flaky,
                flaky or rerun or failed_before,
                any(a.go for a in attempts),
            )
        )
    own_time(tests)
    return tests


def own_time(tests: list[Test]) -> None:
    """Take the time of Go subtests out of their parent. Only gotestsum output counts: a slash is part of a name in
    other runners (Vitest `api > GET /users` and `GET /users/me`)."""
    children: dict[tuple[str, str, str], float] = {}
    present = {(t.source, t.classname, t.name) for t in tests}
    for t in tests:
        parent = t.name.rpartition("/")[0] if t.go else ""
        if parent and (t.source, t.classname, parent) in present:
            key = (t.source, t.classname, parent)
            children[key] = children.get(key, 0.0) + t.time
    for t in tests:
        used = children.get((t.source, t.classname, t.name))
        if used is not None:
            t.cost = max(0.0, t.time - used)


@dataclass
class Loaded:
    tests: list[Test]
    files: int
    errors: list[str]
    not_junit: list[str] = field(default_factory=list)  # XML files that are not JUnit, left out of `files`


def load_dir(root: str) -> Loaded:
    """Parse every .xml under root (one directory per artifact, named for it). A file that cannot be read is
    listed in `errors` and skipped; an XML file that is not JUnit (a coverage report) is listed in `not_junit`
    and not counted, so it never reads as a run of zero tests. The caps end the walk."""
    base = Path(root)
    cases: list[Case] = []
    errors: list[str] = []
    not_junit: list[str] = []
    files = total = 0
    found: list[Path] = []
    for path in base.rglob("*.xml") if base.is_dir() else ():
        if not path.is_file() or path.is_symlink():
            continue
        found.append(path)
        if len(found) > MAX_FILES:
            errors.append(f"more than {MAX_FILES} XML files; the rest were ignored")
            found.pop()
            break
    for path in sorted(found):
        rel = path.relative_to(base)
        source = rel.parts[0] if len(rel.parts) > 1 else ""
        files += 1
        size = path.stat().st_size
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            errors.append(
                f"{rel}: over the size cap ({MAX_FILE_BYTES / 2**20:g} MiB a file, {MAX_TOTAL_BYTES / 2**20:g} MiB in all)"
            )
            continue
        try:
            cases += parse_junit(path.read_bytes(), source, MAX_CASES - len(cases))
        except NotJunitError:
            files -= 1  # its bytes stay charged: they were read
            not_junit.append(str(rel))
        except ReportError as exc:
            errors.append(f"{rel}: {exc}")
            if "test cases" in str(exc):
                errors.append("the rest were ignored")
                break
    return Loaded(merge(cases), files, errors, not_junit)


# --- the report -----------------------------------------------------------------------------------


def is_quarantined(test: Test, pattern: re.Pattern[str]) -> bool:
    return bool(pattern.search(test.id))


def costs(tests: list[Test]) -> dict[tuple[str, str], float]:
    out: dict[tuple[str, str], float] = {}
    for t in tests:
        out[t.key] = out.get(t.key, 0.0) + t.cost
    return out


def compare(current: list[Test], baseline: list[Test] | None, warn_total_pct: float, warn_new_seconds: float) -> dict:
    """Test cost against a baseline: total change, new tests, and the warnings. No baseline means no delta."""
    now = costs(current)
    out: dict = {
        "baseline": baseline is not None,
        "delta_pct": None,
        "new_tests": None,
        "baseline_seconds": None,
        "baseline_tests": None,
        "warnings": [],
    }
    if baseline is None:
        return out
    before = costs(baseline)
    base_seconds = sum(before.values())
    new = sorted(((k, c) for k, c in now.items() if k not in before), key=lambda kc: (-kc[1], kc[0]))
    out["baseline_seconds"] = base_seconds
    out["baseline_tests"] = len(baseline)  # counted as `tests` is: once per artifact
    out["new_tests"] = [{"id": f"{k[0]}::{k[1]}" if k[0] else k[1], "seconds": c} for k, c in new]
    if base_seconds > 0:
        out["delta_pct"] = (sum(now.values()) - base_seconds) / base_seconds * 100
        if out["delta_pct"] > warn_total_pct:
            out["warnings"].append(f"test time grew {out['delta_pct']:.1f}% (warn above {warn_total_pct:g}%)")
    slow = [n for n in out["new_tests"] if n["seconds"] > warn_new_seconds]
    if slow:
        out["warnings"].append(f"{len(slow)} new test(s) cost more than {warn_new_seconds:g} s")
    return out


def build(
    current: list[Test], baseline: list[Test] | None, quarantine: re.Pattern[str], warn_total_pct: float, warn_new_seconds: float
) -> dict:
    """The merged result: counts, the lists the summary shows, and the comparison."""
    ordered = sorted(current, key=lambda t: (-t.cost, t.id))
    return {
        "tests": len(current),
        "failed": sorted(t.id for t in current if t.outcome == "fail"),
        "skipped": sum(1 for t in current if t.outcome == "skip"),
        "flaky": sorted(t.id for t in current if t.flaky),
        "retried_failing": sorted(t.id for t in current if t.retried and t.outcome == "fail"),
        "quarantined": sorted(t.id for t in current if is_quarantined(t, quarantine)),
        "seconds": sum(t.cost for t in current),
        "slowest": [{"id": t.id, "seconds": t.cost} for t in ordered[:TOP_N]],
        "compare": compare(current, baseline, warn_total_pct, warn_new_seconds),
    }


# --- the gates ------------------------------------------------------------------------------------


def percent(lines: int, missing: int) -> float | None:
    return None if lines <= 0 else (lines - missing) / lines * 100


def decide(
    *, report: dict, junit_errors: list[str], budget_minutes: float | None, diff: dict, fail_on: str, fail_under: float
) -> dict:
    """The verdict (error, fail, empty or pass) and whether the job fails.

    The verdict ignores `fail-on`: a budget over its limit, or a diff coverage below `fail-under` in gate
    mode, is `fail`. The job fails only for a gate that `fail-on` names. A problem fails it only for the gate
    it blocks: an unreadable JUnit file blocks the budget, an unreadable or missing coverage file blocks
    the coverage gate. `failing_problems` lists the problems of the gates that are on.
    """
    budget_over = budget_minutes is not None and report["seconds"] > budget_minutes * 60
    measured = diff.get("status") == "measured" and diff.get("percent") is not None
    coverage_low = diff.get("mode") == "gate" and measured and diff["percent"] < fail_under
    coverage_problems = [f"coverage {r}" for r in diff.get("rejected", [])]
    if diff.get("status") == "error":
        coverage_problems.append(f"diff coverage: {diff.get('reason', 'diff-cover failed')}")
    if diff.get("mode") == "gate" and diff.get("status") == "no-coverage":
        coverage_problems.append("diff coverage gate: no coverage artifacts to check")
    budget_gate = budget_minutes is not None and fail_on in ("budget", "both")
    coverage_gate = diff.get("mode") == "gate" and fail_on in ("coverage", "both")
    problems = [*junit_errors, *coverage_problems]
    failing_problems = [*(junit_errors if budget_gate else []), *(coverage_problems if coverage_gate else [])]
    if problems:
        verdict = "error"
    elif budget_over or coverage_low:
        verdict = "fail"
    elif report["tests"] == 0:
        verdict = "empty"
    else:
        verdict = "pass"
    fails = (budget_over and budget_gate) or (coverage_low and coverage_gate) or bool(failing_problems)
    return {
        "verdict": verdict,
        "fail": fails,
        "budget_over": budget_over,
        "coverage_low": coverage_low,
        "problems": problems,
        "failing_problems": failing_problems,
    }


# --- diff coverage --------------------------------------------------------------------------------


def classify_coverage(name: str) -> str | None:
    """lcov and Cobertura go to diff-cover; a Go cover profile is named so the summary can say it is not converted."""
    low = name.lower()
    if low.endswith((".info", ".lcov")):
        return "lcov"
    if low.endswith(".xml"):
        return "xml"
    if low.endswith(".out"):
        return "go"
    return None


def coverage_files(root: str) -> dict[str, list[str]]:
    """Coverage files under root by kind: lcov, xml, ignored (Go profiles and other files) and rejected.

    A candidate (lcov or XML) is rejected when it is over the size cap or an XML with a DTD other than the
    Cobertura one. Caps are for the whole set: more than MAX_FILES candidates or MAX_TOTAL_BYTES in all are
    listed as rejected, so the measurement is reported incomplete rather than made over a subset. An
    accepted XML is rewritten without its DOCTYPE.
    """
    out: dict[str, list[str]] = {"lcov": [], "xml": [], "ignored": [], "rejected": []}
    base = Path(root)
    candidates: list[Path] = []
    if base.is_dir():
        for path in base.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if classify_coverage(path.name) in ("lcov", "xml"):
                candidates.append(path)
                if len(candidates) > MAX_FILES:
                    out["rejected"].append(f"more than {MAX_FILES} coverage files; the rest were ignored")
                    candidates.pop()
                    break
            elif len(out["ignored"]) < LIST_CAP:
                out["ignored"].append(str(path.relative_to(base)))
    out["ignored"].sort()
    total = 0
    for path in sorted(candidates):
        rel = str(path.relative_to(base))
        size = path.stat().st_size
        total += size
        try:
            if size > MAX_FILE_BYTES:
                raise ReportError("over the size cap")
            if total > MAX_TOTAL_BYTES:
                raise ReportError("over the total size cap")
            if classify_coverage(path.name) == "xml":
                path.write_bytes(sanitize_coverage_xml(path.read_bytes()))
        except ReportError as exc:
            out["rejected"].append(f"{rel}: {exc}")
            continue
        out[str(classify_coverage(path.name))].append(str(path))
    return out


def plan_coverage(*, mode: str, root: str, base: str, event: str = "", download_failed: bool = False) -> dict:
    """What `diff-coverage` will do: off, skipped (no base), error (the download failed), no-coverage (nothing
    to read), incomplete (a coverage file was rejected) or ready.

    The event decides first. A merge group reports and never gates, so a `gate` becomes `report` there. An
    event with no base commit is skipped before the artifacts are looked at. An incomplete input is not
    measured: a percentage over a subset of the coverage would read as the whole.
    """
    plan: dict = {"mode": mode, "base": base, "lcov": [], "xml": [], "ignored": [], "rejected": [], "note": ""}
    if mode == "off":
        return {**plan, "status": "off", "reason": ""}
    if mode == "gate" and event == "merge_group":
        plan.update(mode="report", note="A merge group reports diff coverage. Only a pull request gates on it.")
    if not base:
        return {**plan, "status": "skipped", "reason": "this event has no base commit; set compare-branch"}
    if download_failed:
        return {**plan, "status": "error", "reason": "the coverage artifacts could not be downloaded"}
    plan.update(coverage_files(root))
    if not plan["lcov"] and not plan["xml"]:
        return {**plan, "status": "no-coverage", "reason": "no lcov or Cobertura coverage artifacts"}
    if plan["rejected"]:
        return {**plan, "status": "incomplete", "reason": "a coverage file was rejected, so the diff coverage is not measured"}
    return {**plan, "status": "ready", "reason": ""}


def diff_cover_command(version: str, files: list[str], base: str, out: str) -> list[str]:
    """diff-cover diffs `<base>...HEAD`, the merge-base of the base and the checkout. It reads one coverage
    format at a time (it refuses lcov mixed with XML)."""
    return ["uvx", f"diff-cover=={version}", *files, "--compare-branch", base, "--format", f"json:{out}"]


def read_diff_cover(path: str) -> dict[str, dict[str, set[int]]]:
    """The changed lines diff-cover measured, per file: `covered` and `missing` line numbers."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {
            name: {
                "covered": {int(n) for n in stats["covered_lines"]},
                "missing": {int(n) for n in stats["violation_lines"]},
            }
            for name, stats in data["src_stats"].items()
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReportError(f"unreadable diff-cover output ({type(exc).__name__})") from exc


def combine_diff(parts: list[dict[str, dict[str, set[int]]]]) -> dict:
    """Merge the per-format results by file and line: a line is covered when any format covers it, so a line
    that both formats measure counts once."""
    covered: dict[str, set[int]] = {}
    missing: dict[str, set[int]] = {}
    for part in parts:
        for name, lines in part.items():
            covered.setdefault(name, set()).update(lines["covered"])
            missing.setdefault(name, set()).update(lines["missing"])
    files = {name: sorted(nums - covered[name]) for name, nums in missing.items() if nums - covered[name]}
    lines = sum(len(covered[name] | missing[name]) for name in covered)
    missed = sum(len(nums) for nums in files.values())
    return {"lines": lines, "missing": missed, "percent": percent(lines, missed), "files": files}


def log_tail(path: str, limit: int = 4000) -> str:
    """The end of a tool log as an indented Markdown code block with control characters removed, for the step
    summary. An indented block needs no fence that the text could close."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - limit))
            raw = f.read()
    except OSError:
        return ""
    clean = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", raw.decode("utf-8", errors="replace"))
    return "\n".join(f"    {line}" for line in clean.splitlines())


def run_tool(cmd: list[str], label: str, log_path: str) -> int:
    """Run a tool whose arguments come from artifacts. Its output goes to `log_path` and, when it fails, to the
    step summary, never to stdout: the runner reads runner commands anywhere in a log line (`##[`) as well as at
    its start (`::`), and the output can carry text from a fork. The log shows a fixed label and the exit code.
    127 when the tool is not found."""
    print(f"::group::{label}", flush=True)
    try:
        with open(log_path, "wb") as log:
            rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=False).returncode
    except FileNotFoundError:
        rc = 127
    print("::endgroup::", flush=True)
    print(f"exit {rc}", flush=True)
    if rc != 0:
        tail = log_tail(log_path)
        if tail:
            gha.write_summary(f"#### {label}: exit {rc}\n\n{tail}\n")
    return rc


def run_diff_cover(plan: dict, out_dir: str, run: Callable[[list[str]], int] | None = None) -> dict:
    """Run diff-cover once per coverage format over the plan's files and combine the results."""
    parts: list[dict] = []
    for kind in ("lcov", "xml"):
        if not plan[kind]:
            continue
        out = os.path.join(out_dir, f"diff-cover-{kind}.json")
        cmd = diff_cover_command(gha.env("CIWF_DIFF_COVER_VERSION"), plan[kind], plan["base"], out)
        rc = run(cmd) if run else run_tool(cmd, f"diff-cover on the {kind} coverage files", f"{out}.log")
        if rc != 0:
            return {**plan, "status": "error", "reason": f"diff-cover on {kind} files exited {rc}"}
        try:
            parts.append(read_diff_cover(out))
        except ReportError as exc:
            return {**plan, "status": "error", "reason": str(exc)}
    return {**plan, "status": "measured", "reason": "", **combine_diff(parts)}


# --- the baseline ---------------------------------------------------------------------------------

Gh = Callable[[list[str]], tuple[int, str]]
BASELINE_EVENTS = ("push", "schedule")
RUNS_PER_EVENT = 5


def workflow_file(workflow_ref: str) -> str:
    """`owner/repo/.github/workflows/ci.yml@refs/heads/main` -> `ci.yml`."""
    return workflow_ref.partition("@")[0].rpartition("/")[2]


def newest_baseline_run(runs: list[dict], current_run_id: int) -> dict | None:
    """The newest successful push or schedule run by creation time, never this run."""
    keep = [r for r in runs if r.get("event") in BASELINE_EVENTS and r.get("databaseId") != current_run_id]
    return max(keep, key=lambda r: str(r.get("createdAt", "")), default=None)


def list_runs(gh: Gh, *, workflow: str, branch: str, event: str) -> list[dict] | None:
    """The successful runs of one event. None when the lookup failed: that is not the same as no runs."""
    rc, out = gh(
        [
            "run",
            "list",
            "--workflow",
            workflow,
            "--branch",
            branch,
            "--status",
            "success",
            "--event",
            event,
            "--limit",
            str(RUNS_PER_EVENT),
            "--json",
            "databaseId,event,headSha,createdAt",
        ]
    )
    if rc != 0:
        return None
    try:
        runs = json.loads(out)
    except ValueError:
        return None
    return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else None


def fetch_baseline(gh: Gh, *, workflow: str, branch: str, current_run_id: int, pattern: str, dest: str) -> dict | None:
    """Download the junit artifacts of the last successful default-branch push or schedule run of this workflow.

    One `gh run list` per event (push, schedule: a manual run cannot hide either), then one `gh run download`
    of the newest run. A newest run without junit artifacts means no baseline: an older run is not
    substituted. None when there is no usable run, or when either lookup failed (the newest run could be in the
    one that failed): a missing baseline is a notice, never a failure.
    """
    lookups = [list_runs(gh, workflow=workflow, branch=branch, event=event) for event in BASELINE_EVENTS]
    if any(found is None for found in lookups):
        return None
    run = newest_baseline_run([r for found in lookups for r in found or []], current_run_id)
    if run is None:
        return None
    rc, _ = gh(["run", "download", str(run["databaseId"]), "--pattern", pattern, "--dir", dest])
    if rc == 0 and any(Path(dest).rglob("*.xml")):
        return {"run": run["databaseId"], "sha": run.get("headSha", ""), "event": run["event"]}
    return None


def gh_cli(args: list[str]) -> tuple[int, str]:
    """Run gh. The log shows the subcommand and the exit code; what gh printed is never logged."""
    print(f"::group::gh {' '.join(args[:2])}", flush=True)
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"gh failed to run: {type(exc).__name__}")
        rc, out = 127, ""
    else:
        rc, out = proc.returncode, proc.stdout
        print(f"exit {rc}")
    print("::endgroup::", flush=True)
    return rc, out


# --- summary --------------------------------------------------------------------------------------


def code(text: str, limit: int = MAX_NAME) -> str:
    """A name from an artifact as an inline code span: no control characters, backticks or table pipes."""
    clean = re.sub(r"[\x00-\x1f\x7f`]", " ", text)[:limit].replace("|", "\\|")
    return f"`{clean}`"


def shown(names: list[str]) -> list[str]:
    """The names a machine-readable output carries: the first LIST_CAP, each cut to MAX_NAME."""
    return [n[:MAX_NAME] for n in names[:LIST_CAP]]


def listing(title: str, names: list[str], note: str = "") -> list[str]:
    if not names:
        return []
    lines = ["", f"#### {title} ({len(names)})", ""]
    if note:
        lines += [note, ""]
    lines += [f"- {code(n)}" for n in names[:LIST_CAP]]
    if len(names) > LIST_CAP:
        lines.append(f"- and {len(names) - LIST_CAP} more")
    return lines


def render(
    report: dict,
    decision: dict,
    diff: dict,
    baseline_meta: dict | None,
    run_url: str,
    fail_under: float,
    *,
    no_comparison: str = "",
) -> str:
    cmp = report["compare"]
    lines = [
        f"### test-report: {decision['verdict']}",
        "",
        "| Tests | Failed | Skipped | Flaky | Quarantined | Test time |",
        "|---|---|---|---|---|---|",
        (
            f"| {report['tests']} | {len(report['failed'])} | {report['skipped']} | {len(report['flaky'])} | "
            f"{len(report['quarantined'])} | {report['seconds']:.1f} s |"
        ),
    ]
    lines += ["", "Test time is the sum of the time of each test, so a parallel runner reports more than the wall-clock time."]
    if decision["problems"]:
        lines += ["", *[f"> **Problem:** {code(p, 400)}" for p in decision["problems"]]]
    lines += listing("Failed tests", report["failed"])
    lines += listing(
        "Retried or flaky tests",
        sorted(set(report["flaky"]) | set(report["retried_failing"])),
        "Every flaky test needs a bead: file one, and put its ID in the quarantine marker's reason. "
        "A test that failed after retries is listed under failed tests too.",
    )
    lines += listing(
        "Quarantined tests",
        report["quarantined"],
        "Quarantined tests stay visible here. Each carries a bead or issue ID in its marker.",
    )
    lines += ["", "#### Test cost"]
    if no_comparison:
        lines += ["", no_comparison]
    elif not cmp["baseline"] and baseline_meta:
        lines += ["", f"The baseline run {baseline_meta['run']} could not be read, so there is no delta."]
    elif not cmp["baseline"]:
        lines += [
            "",
            (
                "No baseline: no successful default-branch run with junit artifacts was found, so there is no delta. "
                "The baseline needs `junit: artifact` on push and schedule runs."
            ),
        ]
    else:
        ref = f"[run {baseline_meta['run']}]({run_url}/{baseline_meta['run']})" if baseline_meta else "the baseline"
        delta = f"{cmp['delta_pct']:+.1f}%" if cmp["delta_pct"] is not None else "n/a"
        lines += [
            "",
            (
                f"Against {ref}: {cmp['baseline_tests']} tests in {cmp['baseline_seconds']:.1f} s, now {report['tests']} tests "
                f"in {report['seconds']:.1f} s ({delta})."
            ),
        ]
        lines += [f"- **Warning:** {w}" for w in cmp["warnings"]]
        if cmp["new_tests"]:
            lines += ["", f"#### New tests ({len(cmp['new_tests'])})", "", "| Test | Time |", "|---|---|"]
            lines += [f"| {code(n['id'])} | {n['seconds']:.2f} s |" for n in cmp["new_tests"][:TOP_N]]
    if report["slowest"]:
        lines += ["", f"#### Slowest {len(report['slowest'])} tests", "", "| Test | Time |", "|---|---|"]
        lines += [f"| {code(n['id'])} | {n['seconds']:.2f} s |" for n in report["slowest"]]
    if diff.get("mode", "off") != "off":
        lines += ["", f"#### Diff coverage ({diff['mode']})", ""]
        if diff["status"] == "measured" and diff["percent"] is None:
            lines.append("The diff touches no line with coverage information.")
        elif diff["status"] == "measured":
            lines.append(
                f"{diff['percent']:.1f}% of {diff['lines']} changed lines covered ({diff['missing']} missing)"
                + (f"; the gate needs {fail_under:g}%." if diff["mode"] == "gate" else ".")
            )
            lines += [""] if diff["files"] else []
            lines += [f"- {code(f)}: lines {', '.join(map(str, nums[:20]))}" for f, nums in list(diff["files"].items())[:10]]
        else:
            lines.append(diff.get("reason") or diff["status"])
        if diff.get("note"):
            lines += ["", diff["note"]]
        if diff.get("ignored"):
            lines += [
                "",
                (
                    f"Not read: {', '.join(code(n) for n in diff['ignored'][:10])}. "
                    "Go cover profiles are not converted to Cobertura here."
                ),
            ]
    return "\n".join(lines)


# --- commands -------------------------------------------------------------------------------------


def number(name: str, default: str) -> float:
    raw = gha.env(name, default)
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise CiwfError(f"{name.lower().removeprefix('ciwf_').replace('_', '-')} must be a number of 0 or more, not '{raw}'")
    return value


def choice(name: str, allowed: tuple[str, ...], default: str) -> str:
    value = gha.env(name, default)
    if value not in allowed:
        raise CiwfError(
            f"{name.lower().removeprefix('ciwf_').replace('_', '-')} must be one of {', '.join(allowed)}, not '{value}'"
        )
    return value


def cmd_baseline() -> int:
    dest, meta = gha.env("CIWF_BASELINE_DIR"), gha.env("CIWF_BASELINE_META")
    if choice("CIWF_BASELINE", ("default-branch", "none"), "default-branch") == "none":
        return 0
    found = fetch_baseline(
        gh_cli,
        workflow=workflow_file(gha.env("CIWF_WORKFLOW_REF")),
        branch=gha.env("CIWF_DEFAULT_BRANCH"),
        current_run_id=int(gha.env("CIWF_RUN_ID", "0") or 0),
        pattern=gha.env("CIWF_PATTERN", "junit-*"),
        dest=dest,
    )
    if found is None:
        gha.annotate(
            "notice",
            "no baseline: no successful default-branch push or schedule run with junit artifacts (needs junit: artifact)",
        )
        return 0
    Path(meta).write_text(json.dumps(found), encoding="utf-8")
    print(f"baseline: run {found['run']} ({found['event']}) at {found['sha']}")
    return 0


def coverage_base() -> str:
    return gha.env("CIWF_COMPARE_BRANCH") or gha.env("CIWF_PR_BASE") or gha.env("CIWF_MQ_BASE")


def cmd_need_coverage() -> int:
    """Decide before the download whether the event reads coverage at all: a push with no base never does."""
    mode = choice("CIWF_DIFF_COVERAGE", DIFF_MODES, "report")
    gha.write_outputs({"needed": str(mode != "off" and bool(coverage_base())).lower()})
    return 0


def cmd_plan_coverage() -> int:
    mode = choice("CIWF_DIFF_COVERAGE", DIFF_MODES, "report")
    plan = plan_coverage(
        mode=mode,
        root=gha.env("CIWF_COVERAGE_DIR"),
        base=coverage_base(),
        event=gha.env("CIWF_EVENT"),
        download_failed=gha.env("CIWF_COVERAGE_DOWNLOAD") == "failure",
    )
    Path(gha.env("CIWF_DIFF_FILE")).write_text(json.dumps(plan), encoding="utf-8")
    if plan["status"] in ("no-coverage", "skipped"):
        gha.annotate("notice", f"diff coverage not run: {plan['reason']}")
    elif plan["status"] in ("error", "incomplete"):
        gha.annotate("warning", f"diff coverage not run: {plan['reason']}")
    gha.write_outputs({"run": str(plan["status"] == "ready").lower()})
    return 0


def cmd_diff_coverage() -> int:
    path = Path(gha.env("CIWF_DIFF_FILE"))
    plan = json.loads(path.read_text(encoding="utf-8"))
    result = run_diff_cover(plan, str(path.parent))
    path.write_text(json.dumps(result), encoding="utf-8")
    if result["status"] == "error":
        gha.annotate("error", result["reason"])
    return 0


def read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def cmd_report() -> int:
    warn_total = number("CIWF_WARN_TOTAL_PCT", "10")
    warn_new = number("CIWF_WARN_NEW_TEST_SECONDS", "2")
    fail_under = number("CIWF_FAIL_UNDER", "80")
    budget_raw = gha.env("CIWF_BUDGET_MINUTES")
    budget = number("CIWF_BUDGET_MINUTES", budget_raw) if budget_raw else None
    fail_on = choice("CIWF_FAIL_ON", FAIL_ON, "both")
    try:
        quarantine = re.compile(gha.env("CIWF_QUARANTINE_PATTERN", "quarantine"), re.IGNORECASE)
    except re.error as exc:
        raise CiwfError(f"quarantine-pattern is not a regular expression ({exc})") from exc
    current = load_dir(gha.env("CIWF_JUNIT_DIR"))
    if gha.env("CIWF_JUNIT_DOWNLOAD") == "failure":
        current.errors.append("the JUnit artifacts could not be downloaded")
    meta = read_json(gha.env("CIWF_BASELINE_META"))
    baseline = load_dir(gha.env("CIWF_BASELINE_DIR")) if meta else None
    no_comparison = ""
    if current.errors:
        # a subset of the tests against the whole baseline would read as a drop in cost
        no_comparison = "The JUnit results are incomplete, so they are not compared with the baseline."
    elif current.files == 0:
        # a download that matched no artifact succeeds: zero tests against the baseline would read as -100%
        no_comparison = "No JUnit files were found, so the tests are not compared with the baseline."
    if budget is not None and current.files == 0 and not current.errors:
        # a gate that has nothing to measure must not pass
        current.errors.append("no JUnit files were found, so the time budget could not be checked")
    if no_comparison:
        baseline = None
    elif baseline is not None and (baseline.errors or not baseline.files):
        gha.annotate("notice", "baseline unreadable: no comparison")
        baseline = None
    report = build(current.tests, baseline.tests if baseline else None, quarantine, warn_total, warn_new)
    diff = read_json(gha.env("CIWF_DIFF_FILE")) or {"mode": "off", "status": "off"}
    decision = decide(
        report=report, junit_errors=current.errors, budget_minutes=budget, diff=diff, fail_on=fail_on, fail_under=fail_under
    )
    if current.files == 0:
        gha.annotate("notice", "no JUnit files matched the pattern")
    for label, loaded in (("", current), ("baseline: ", baseline)):
        if loaded is not None and loaded.not_junit:
            more = " and more" if len(loaded.not_junit) > 5 else ""
            gha.annotate("notice", f"{label}not JUnit, ignored: {', '.join(loaded.not_junit[:5])}{more}")
    for msg in decision["problems"]:
        gha.annotate("error" if msg in decision["failing_problems"] else "warning", msg)
    if decision["budget_over"]:
        gha.annotate(
            "error" if decision["fail"] else "warning",
            f"test time {report['seconds']:.1f} s is over the {budget:g} minute budget",
        )
    if decision["coverage_low"]:
        gha.annotate("error" if decision["fail"] else "warning", f"diff coverage {diff['percent']:.1f}% is under {fail_under:g}%")
    for warning in report["compare"]["warnings"]:
        gha.annotate("warning", warning)
    for name in report["flaky"][:10]:
        gha.annotate("warning", f"flaky test, needs a bead: {name[:200]}")
    cmp = report["compare"]
    pct = diff.get("percent") if diff.get("status") == "measured" else None
    results = {
        "tests": report["tests"],
        "failed": shown(report["failed"]),
        "skipped": report["skipped"],
        "flaky": shown(report["flaky"]),
        "quarantined": shown(report["quarantined"]),
        "seconds": round(report["seconds"], 3),
        "delta_pct": cmp["delta_pct"],
        "new_tests": None if cmp["new_tests"] is None else len(cmp["new_tests"]),
        "diff_coverage": {
            "status": diff.get("status"),
            "percent": pct,
            "lines": diff.get("lines"),
            "missing": diff.get("missing"),
        },
    }
    server = gha.env("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{gha.env('GITHUB_REPOSITORY')}/actions/runs"
    summary = render(report, decision, diff, meta, run_url, fail_under, no_comparison=no_comparison)
    gha.write_summary(summary)
    gha.write_outputs(
        {
            "tests": str(report["tests"]),
            "duration-s": f"{report['seconds']:.1f}",
            "delta-pct": "" if cmp["delta_pct"] is None else f"{cmp['delta_pct']:.1f}",
            "new-tests": "" if cmp["new_tests"] is None else str(len(cmp["new_tests"])),
            "flaky": str(len(report["flaky"])),
            "quarantined": str(len(report["quarantined"])),
            "diff-coverage": "" if pct is None else f"{pct:.1f}",
            "verdict": decision["verdict"],
            "results": json.dumps(results, separators=(",", ":")),
        }
    )
    return 1 if decision["fail"] else 0


COMMANDS = {
    "baseline": cmd_baseline,
    "need-coverage": cmd_need_coverage,
    "plan-coverage": cmd_plan_coverage,
    "diff-coverage": cmd_diff_coverage,
    "report": cmd_report,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.testreport {'|'.join(COMMANDS)}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
