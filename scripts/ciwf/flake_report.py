"""flake-report.yml: find flaky tests in the JUnit artifacts of recent runs (docs/flake-report.md).

    python -m ciwf.flake_report --repo OWNER/REPO --since 7d --json

It lists the completed runs of the chosen events (and workflows) through `gh api` (REST only, pages
of 100, at most `--max-runs` runs, newest first), downloads each artifact whose name matches
`--artifact-glob`, and reads every `.xml` file in it as JUnit. It writes a JSON report and a
Markdown summary. It reports and never gates, unless `--fail-on-flaky` is set.

A test is flaky when one head SHA has both a passing and a failing result for it (across runs,
jobs, shards or re-run attempts), or when one JUnit file shows it passing after a failed attempt.
Tests that fail with no pass in the window, and tests that passed on older SHAs and fail on the
newest one, are reported apart, never as flaky. An artifact or file that cannot be read is listed
under `not_analysed`; data left unread by a cap (an artifact list, a member, a case budget) is listed
under `unread`. Neither is dropped silently. A run listing that fails or is malformed stops the report.

The artifacts are data from the caller's CI: the parser is testreport's (no DTD, no entities),
zips are read in memory with size caps, and names reach the summary only inside escaped code spans.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import io
import json
import lzma
import re
import subprocess
import sys
import urllib.parse
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ciwf import gha, testreport
from ciwf.gha import CiwfError

DEFAULT_EVENTS = ("merge_group", "push", "schedule", "workflow_dispatch")
DEFAULT_GLOB = "junit-*"
DEFAULT_SINCE = "7d"
DEFAULT_MAX_RUNS = 100
DEFAULT_MAX_ARTIFACTS = 300
MAX_RUNS_CAP = 1000  # the runs API returns at most 1,000 results for one query
MAX_ARTIFACTS_CAP = 2000
MAX_LOOKBACK_DAYS = 90  # the longest artifact retention GitHub allows
PER_PAGE = 100
MAX_PAGES = MAX_RUNS_CAP // PER_PAGE
MAX_ARTIFACT_PAGES = 20  # artifacts listed per run: 2,000
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024  # the zip, before download
EVIDENCE_CAP = 5  # SHAs per flaky test, and runs per outcome on one SHA
LIST_CAP = 50  # rows per summary table; the JSON has every test
WORKERS = 4  # gh api calls in flight at once

# --- test ids -------------------------------------------------------------------------------------

# A GitHub workspace prefix: /home/runner/work/<repo>/<repo>/ (hosted Linux and macOS),
# <root>/_work/<repo>/<repo>/ (self-hosted) and D:/a/<repo>/<repo>/ (hosted Windows, after the
# backslashes are turned into slashes). The shortest match wins, so a later `work/` stays.
WORKSPACE = re.compile(r"^(?:[A-Za-z]:)?/(?:.*?/)?(?:_work|work|a)/[^/]+/[^/]+/")
# An object address as Python's repr writes it, inside angle brackets: <Client object at 0x7f3a2c1d0e50>. It is new
# on every run. Literal text such as `[0x100000]` or `[at 0x100000]` is a value, and stays.
ADDRESS = re.compile(r"(<[^<>]*\bat )0x[0-9a-fA-F]{6,}(?=>)")


def test_id(classname: str, name: str) -> str:
    """The identity of a test across runs, jobs, shards and attempts (docs/flake-report.md#test-ids).

    `classname::name`, or `name` alone when there is no classname, after:
    - both are trimmed;
    - a classname gets forward slashes, loses a GitHub workspace prefix and a leading `./`
      (Vitest's file path, absolute or Windows-style on some runners and versions);
    - the address in an angle-bracketed object representation (`<A object at 0x7f3a2c1d0e50>`) in either becomes
      `0x?` (a pytest parameter id that prints an object).
    nextest ids (binary id, test path) are kept as they are: they do not vary by partition or retry.
    """
    cls = classname.strip().replace("\\", "/")
    cls = WORKSPACE.sub("", cls, count=1).removeprefix("./")
    cls = ADDRESS.sub(r"\g<1>0x?", cls)
    test = ADDRESS.sub(r"\g<1>0x?", name.strip())
    return f"{cls}::{test}" if cls else test


# --- the core: observations and their classification ---------------------------------------------


@dataclass(frozen=True)
class Run:
    """The metadata of one workflow run that a result came from."""

    id: int
    head_sha: str
    event: str
    workflow: str
    created_at: str
    url: str = ""


@dataclass(frozen=True)
class Observation:
    """One test's outcome in one JUnit file of one artifact. `retried`: it passed after a failed attempt."""

    test: str
    outcome: str  # pass, fail or skip
    run: Run
    artifact: str
    retried: bool = False


@dataclass(frozen=True)
class NotAnalysed:
    """A run, artifact or file the report did not read, and why. Listed under `not_analysed` (damaged or
    unusable) or `unread` (left out by a cap)."""

    run: int
    artifact: str
    reason: str
    file: str = ""


def observe(run: Run, artifact: str, files: dict[str, bytes]) -> tuple[list[Observation], list[NotAnalysed], list[NotAnalysed]]:
    """The observations in one artifact's JUnit files, the files not analysed and the files left unread.
    A file that does not parse, or is not JUnit, is not analysed; the other files still count. The
    test cases of all the files share one budget (testreport.MAX_CASES): the file that overruns it, and
    the files after it, are unread. Attempts in one file (pytest-rerunfailures writes a testcase per
    attempt, nextest a flakyFailure per failed try) merge into one observation first."""
    observations: list[Observation] = []
    skipped: list[NotAnalysed] = []
    unread: list[NotAnalysed] = []
    if not files:
        return [], [NotAnalysed(run.id, artifact, "the artifact holds no .xml file")], []
    budget = testreport.MAX_CASES
    paths = sorted(files)
    for i, path in enumerate(paths):
        try:
            cases = testreport.parse_junit(files[path], path, budget)
        except testreport.CaseLimitError:
            why = f"over the artifact's budget of {testreport.MAX_CASES} test cases"
            unread.append(NotAnalysed(run.id, artifact, why, path))
            unread += [NotAnalysed(run.id, artifact, f"not read: {why}", later) for later in paths[i + 1 :]]
            break
        except testreport.NotJunitError as exc:
            skipped.append(NotAnalysed(run.id, artifact, f"not JUnit: {exc}", path))
            continue
        except testreport.ReportError as exc:
            skipped.append(NotAnalysed(run.id, artifact, str(exc), path))
            continue
        budget -= len(cases)
        for t in testreport.merge(cases):
            observations.append(Observation(test_id(t.classname, t.name), t.outcome, run, artifact, retried=t.flaky))
    return observations, skipped, unread


def _ref(o: Observation) -> dict[str, Any]:
    return {"run": o.run.id, "event": o.run.event, "workflow": o.run.workflow, "artifact": o.artifact, "url": o.run.url}


def _order(o: Observation) -> tuple[str, int]:
    return (o.run.created_at, o.run.id)


@dataclass
class Classification:
    flaky: list[dict[str, Any]] = field(default_factory=list)
    failing: list[dict[str, Any]] = field(default_factory=list)  # failed with no pass in the window
    new_failures: list[dict[str, Any]] = field(default_factory=list)  # passed on older SHAs, fails on the newest
    recovered: list[dict[str, Any]] = field(default_factory=list)  # failed on older SHAs, passes on the newest
    tests: int = 0


def classify(observations: list[Observation]) -> Classification:
    """Sort each test into one class (docs/flake-report.md#classes). Skips are ignored."""
    by_test: dict[str, list[Observation]] = {}
    for o in observations:
        by_test.setdefault(o.test, []).append(o)
    out = Classification(tests=len(by_test))
    for test in sorted(by_test):
        seen = [o for o in by_test[test] if o.outcome != "skip"]
        if not seen:
            continue
        by_sha: dict[str, list[Observation]] = {}
        for o in seen:
            by_sha.setdefault(o.run.head_sha, []).append(o)
        mixed = [sha for sha, obs in by_sha.items() if {"pass", "fail"} <= {o.outcome for o in obs}]
        retried = [o for o in seen if o.retried]
        passes = sum(o.outcome == "pass" for o in seen)
        fails = sum(o.outcome == "fail" for o in seen)
        newest = max(seen, key=_order)
        base = {
            "test": test,
            "passes": passes,
            "failures": fails,
            "shas": len(by_sha),
            "last_seen": newest.run.created_at,
        }
        if mixed or retried:
            mixed.sort(key=lambda sha: max(_order(o) for o in by_sha[sha]), reverse=True)
            evidence = [
                {
                    "sha": sha,
                    "passed": [_ref(o) for o in by_sha[sha] if o.outcome == "pass"][:EVIDENCE_CAP],
                    "failed": [_ref(o) for o in by_sha[sha] if o.outcome == "fail"][:EVIDENCE_CAP],
                }
                for sha in mixed[:EVIDENCE_CAP]
            ]
            out.flaky.append(
                base
                | {
                    "mixed_shas": len(mixed),
                    "retried": len(retried),
                    "evidence": evidence,
                    "retried_in": [_ref(o) | {"sha": o.run.head_sha} for o in retried][:EVIDENCE_CAP],
                }
            )
        elif fails == 0:
            continue
        elif passes == 0:
            first = min(seen, key=_order)
            out.failing.append(base | {"first_seen": first.run.created_at, "latest": _ref(newest) | {"sha": newest.run.head_sha}})
        else:
            last_pass = max((o for o in seen if o.outcome == "pass"), key=_order)
            last_fail = max((o for o in seen if o.outcome == "fail"), key=_order)
            entry = base | {
                "last_pass": _ref(last_pass) | {"sha": last_pass.run.head_sha},
                "last_failure": _ref(last_fail) | {"sha": last_fail.run.head_sha},
            }
            (out.new_failures if newest.outcome == "fail" else out.recovered).append(entry)
    return out


# --- I/O: runs and artifacts through gh api ---------------------------------------------------------

# One `gh api` GET: endpoint -> response body. Raises GhError.
Gh = Callable[[str], bytes]


class GhError(Exception):
    """A `gh api` call failed or returned something unusable."""


def gh_api(endpoint: str) -> bytes:
    try:
        proc = subprocess.run(["gh", "api", endpoint], capture_output=True, check=False, timeout=180)
    except FileNotFoundError as exc:
        raise GhError("the gh CLI is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"gh api {endpoint.partition('?')[0]} timed out") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise GhError(f"gh api {endpoint.partition('?')[0]} exited {proc.returncode}: {err}")
    return proc.stdout


def _json(gh: Gh, endpoint: str) -> Any:
    try:
        return json.loads(gh(endpoint))
    except ValueError as exc:
        raise GhError(f"gh api {endpoint.partition('?')[0]}: unreadable JSON ({exc})") from exc


def _run_page(doc: Any) -> list[dict[str, Any]]:
    """The runs of one listing page. A page that is not a `workflow_runs` list of runs with an integer id, a
    head_sha and a created_at is unreadable, never an empty page."""
    if not isinstance(doc, dict) or not isinstance(doc.get("workflow_runs"), list):
        raise GhError("the listing has no 'workflow_runs' list")
    for r in doc["workflow_runs"]:
        if not (
            isinstance(r, dict)
            and type(r.get("id")) is int
            and isinstance(r.get("head_sha"), str)
            and r["head_sha"]
            and isinstance(r.get("created_at"), str)
            and r["created_at"]
        ):
            raise GhError("a run in the listing lacks an integer id, a head_sha or a created_at")
    return doc["workflow_runs"]


def list_runs(
    gh: Gh, repo: str, *, workflow: str, event: str, since: datetime, branch: str, limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """The completed runs of one event (and workflow, when set), newest first, at most `limit`.
    True when older runs may have been cut off. A failure is fatal: nothing is known about the window."""
    path = (
        f"repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs"
        if workflow
        else f"repos/{repo}/actions/runs"
    )
    params = {"event": event, "status": "completed", "created": f">={since:%Y-%m-%dT%H:%M:%SZ}", "per_page": PER_PAGE}
    if branch and event == "push":
        params["branch"] = branch
    runs: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        endpoint = f"{path}?{urllib.parse.urlencode(params | {'page': page})}"
        try:
            batch = _run_page(_json(gh, endpoint))
        except GhError as exc:
            raise CiwfError(f"cannot list the {event} runs of {repo}{f' ({workflow})' if workflow else ''}: {exc}") from exc
        runs += batch
        if len(runs) >= limit:
            return runs[:limit], len(runs) > limit or len(batch) == PER_PAGE
        if len(batch) < PER_PAGE:
            return runs, False
    return runs, True


def list_artifacts(gh: Gh, repo: str, run_id: int) -> tuple[list[dict[str, Any]], str]:
    """The artifacts of one run, MAX_ARTIFACT_PAGES pages at most, and "" or what the cap left unlisted."""
    artifacts: list[dict[str, Any]] = []
    seen = 0
    total: Any = None
    for page in range(1, MAX_ARTIFACT_PAGES + 1):
        doc = _json(gh, f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page={PER_PAGE}&page={page}")
        if not isinstance(doc, dict) or not isinstance(doc.get("artifacts"), list):
            raise GhError(f"the artifacts of run {run_id} have no 'artifacts' list")
        artifacts += [a for a in doc["artifacts"] if isinstance(a, dict)]
        seen += len(doc["artifacts"])
        total = doc.get("total_count")
        if len(doc["artifacts"]) < PER_PAGE:
            return artifacts, ""
    if type(total) is int and total > seen:
        return artifacts, f"only {seen} of its {total} artifacts were listed; the rest were not read"
    if type(total) is int:
        return artifacts, ""
    return artifacts, f"only the first {seen} of its artifacts were listed; more may exist and were not read"


# What reading one zip member can raise: a CRC mismatch, damaged deflate or LZMA data, an unsupported method, a
# password, a local-header name that does not decode (a UnicodeError, which is a ValueError).
MEMBER_ERRORS = (zipfile.BadZipFile, zlib.error, lzma.LZMAError, OSError, EOFError, RuntimeError, NotImplementedError, ValueError)


@dataclass
class Members:
    """What unzip_xml found in one artifact zip: each member is read, damaged (`unreadable`) or left out (`unread`)."""

    files: dict[str, bytes] = field(default_factory=dict)
    unreadable: list[tuple[str, str]] = field(default_factory=list)  # (member, reason): it cannot be decompressed
    unread: list[tuple[str, str]] = field(default_factory=list)  # (member, reason): a cap or a duplicate name


def unzip_xml(data: bytes) -> Members:
    """The .xml members of an artifact zip, read in memory. A member that cannot be read (a CRC error, bad
    compressed data) is listed and the others are still read. The cap on files counts the members seen,
    so a duplicate name uses a place; only the first of a name is read. A zip that cannot be opened raises GhError."""
    out = Members()
    names: set[str] = set()
    members = over = 0
    first_over = ""
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".xml"):
                    continue
                members += 1
                if members > testreport.MAX_FILES:
                    over += 1
                    first_over = first_over or info.filename
                    continue
                if info.filename in names:
                    out.unread.append((info.filename, "a member of this name came first; the duplicate was not read"))
                    continue
                names.add(info.filename)
                total += info.file_size
                if info.file_size > testreport.MAX_FILE_BYTES or total > testreport.MAX_TOTAL_BYTES:
                    out.unread.append((info.filename, "over the size cap"))
                    continue
                try:
                    out.files[info.filename] = zf.read(info)
                except MEMBER_ERRORS as exc:
                    out.unreadable.append(
                        (info.filename, f"cannot be read from the zip ({type(exc).__name__}: {str(exc)[:200]})")
                    )
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, RuntimeError) as exc:
        raise GhError(f"not a readable zip ({exc})") from exc
    if over:
        out.unread.append(
            (first_over, f"over the cap of {testreport.MAX_FILES} XML members; this one and {over - 1} more were not read")
        )
    return out


def _run(meta: dict[str, Any]) -> Run:
    return Run(
        id=int(meta["id"]),
        head_sha=str(meta.get("head_sha") or ""),
        event=str(meta.get("event") or ""),
        workflow=str(meta.get("path") or meta.get("name") or "").rpartition("/")[2],
        created_at=str(meta.get("created_at") or ""),
        url=str(meta.get("html_url") or ""),
    )


@dataclass
class Scan:
    runs: list[Run]
    observations: list[Observation]
    not_analysed: list[NotAnalysed]
    artifacts: int
    truncated: list[str]
    unread: list[NotAnalysed] = field(default_factory=list)


def scan(
    gh: Gh,
    repo: str,
    *,
    workflows: list[str],
    events: list[str],
    since: datetime,
    branch: str,
    glob: str,
    max_runs: int,
    max_artifacts: int,
) -> Scan:
    truncated: list[str] = []
    found: dict[int, dict[str, Any]] = {}
    for event in events:
        for workflow in workflows or [""]:
            runs, cut = list_runs(gh, repo, workflow=workflow, event=event, since=since, branch=branch, limit=max_runs)
            if cut:
                truncated.append(f"{event}{f' {workflow}' if workflow else ''}: more than {len(runs)} runs in the window")
            for r in runs:
                found.setdefault(r["id"], r)
    metas = sorted(found.values(), key=lambda r: (str(r.get("created_at") or ""), r["id"]), reverse=True)
    if len(metas) > max_runs:
        truncated.append(f"{len(metas)} runs found; the newest {max_runs} were read (max-runs)")
        metas = metas[:max_runs]
    runs = [_run(m) for m in metas]
    not_analysed: list[NotAnalysed] = []
    unread: list[NotAnalysed] = []

    def artifacts_of(run: Run) -> tuple[list[dict[str, Any]], str] | GhError:
        try:
            return list_artifacts(gh, repo, run.id)
        except GhError as exc:
            return exc

    todo: list[tuple[Run, dict[str, Any]]] = []
    with contextlib.ExitStack() as stack:
        # The gh calls run WORKERS at a time; with one worker, in this thread (no pool to start).
        pmap = stack.enter_context(ThreadPoolExecutor(WORKERS)).map if WORKERS > 1 else map
        for run, listed in zip(runs, pmap(artifacts_of, runs), strict=True):
            if isinstance(listed, GhError):
                not_analysed.append(NotAnalysed(run.id, "", f"cannot list its artifacts: {listed}"))
                continue
            listed, cut = listed
            if cut:
                unread.append(NotAnalysed(run.id, "", cut))
            for art in sorted(listed, key=lambda a: str(a.get("name", ""))):
                name = str(art.get("name", ""))
                if not fnmatch.fnmatchcase(name, glob):
                    continue
                if art.get("expired"):
                    not_analysed.append(NotAnalysed(run.id, name, "the artifact has expired"))
                elif int(art.get("size_in_bytes") or 0) > MAX_ARTIFACT_BYTES:
                    not_analysed.append(NotAnalysed(run.id, name, f"over the {MAX_ARTIFACT_BYTES // 2**20} MiB artifact cap"))
                else:
                    todo.append((run, art))
        if len(todo) > max_artifacts:
            truncated.append(f"{len(todo)} artifacts matched; the {max_artifacts} of the newest runs were read (max-artifacts)")
            todo = todo[:max_artifacts]

        def read(item: tuple[Run, dict[str, Any]]) -> tuple[list[Observation], list[NotAnalysed], list[NotAnalysed]]:
            run, art = item
            name = str(art["name"])
            try:
                members = unzip_xml(gh(f"repos/{repo}/actions/artifacts/{int(art['id'])}/zip"))
            except (GhError, KeyError, TypeError, ValueError) as exc:
                return [], [NotAnalysed(run.id, name, f"cannot download it: {exc}")], []
            damaged = [NotAnalysed(run.id, name, why, f) for f, why in members.unreadable]
            left = [NotAnalysed(run.id, name, why, f) for f, why in members.unread]
            if not members.files and (damaged or left):
                return [], damaged, left
            obs, skipped, over_budget = observe(run, name, members.files)
            return obs, damaged + skipped, left + over_budget

        observations: list[Observation] = []
        for obs, skipped, left in pmap(read, todo):
            observations += obs
            not_analysed += skipped
            unread += left
    return Scan(runs, observations, not_analysed, len(todo), truncated, unread)


# --- the report ---------------------------------------------------------------------------------


def build(scanned: Scan, classes: Classification, *, repo: str, since: datetime, scope: dict[str, Any]) -> dict[str, Any]:
    return {
        "repo": repo,
        "since": f"{since:%Y-%m-%dT%H:%M:%SZ}",
        "scope": scope,
        "scanned": {
            "runs": len(scanned.runs),
            "shas": len({r.head_sha for r in scanned.runs}),
            "artifacts": scanned.artifacts,
            "tests": classes.tests,
            "results": len(scanned.observations),
            "truncated": scanned.truncated,
        },
        "counts": {
            "flaky": len(classes.flaky),
            "failing": len(classes.failing),
            "new_failures": len(classes.new_failures),
            "recovered": len(classes.recovered),
            "not_analysed": len(scanned.not_analysed),
            "unread": len(scanned.unread),
        },
        "flaky": classes.flaky,
        "failing": classes.failing,
        "new_failures": classes.new_failures,
        "recovered": classes.recovered,
        "not_analysed": [
            {"run": n.run, "artifact": n.artifact, "file": n.file, "reason": n.reason} for n in scanned.not_analysed
        ],
        "unread": [{"run": n.run, "artifact": n.artifact, "file": n.file, "reason": n.reason} for n in scanned.unread],
    }


def _rows(title: str, entries: list[dict[str, Any]], header: str, row: Callable[[dict[str, Any]], str]) -> list[str]:
    if not entries:
        return []
    lines = ["", f"### {title} ({len(entries)})", "", header, "|" + "---|" * header.count("|", 1)]
    lines += [row(e) for e in entries[:LIST_CAP]]
    if len(entries) > LIST_CAP:
        lines += ["", f"{len(entries) - LIST_CAP} more in the JSON report."]
    return lines


def _link(ref: dict[str, Any]) -> str:
    label = f"{ref['run']} {testreport.code(ref['artifact'], 80)}"
    return f"[{ref['run']}]({ref['url']}) {testreport.code(ref['artifact'], 80)}" if ref.get("url") else label


def no_junit(report: dict[str, Any]) -> bool:
    """No artifact matched the glob in any run: a wrong glob or a caller that uploads no JUnit, never a clean result."""
    return report["scanned"]["artifacts"] == 0 and report["counts"]["not_analysed"] == 0 and report["counts"]["unread"] == 0


def render(report: dict[str, Any]) -> str:
    s, c = report["scanned"], report["counts"]
    lines = [
        f"## Flake report: {report['repo']}",
        "",
        (
            f"{s['runs']} runs on {s['shas']} SHAs since {report['since']}, {s['artifacts']} artifacts, "
            f"{s['tests']} tests, {s['results']} results. Report-only: a flaky test needs a bead."
        ),
        "",
        "| Class | Tests |",
        "|---|---:|",
        f"| flaky (pass and fail on one SHA, or passed on retry) | {c['flaky']} |",
        f"| failing (no pass in the window) | {c['failing']} |",
        f"| new failure (passed on older SHAs, fails on the newest) | {c['new_failures']} |",
        f"| recovered (failed on older SHAs, passes on the newest) | {c['recovered']} |",
        f"| not analysed (artifacts or files) | {c['not_analysed']} |",
        f"| unread (left out by a cap) | {c['unread']} |",
    ]
    if s["truncated"]:
        lines += ["", "**Truncated:** " + "; ".join(s["truncated"]) + "."]
    if no_junit(report):
        glob = testreport.code(str(report["scope"].get("artifact_glob", "")), 80)
        lines += ["", f"**Nothing was analysed:** no artifact of these runs matches {glob}."]
    lines += _rows(
        "Flaky",
        report["flaky"],
        "| Test | Mixed SHAs | Retried | Passes | Failures | Evidence |",
        lambda e: (
            f"| {testreport.code(e['test'])} | {e['mixed_shas']} | {e['retried']} | {e['passes']} | {e['failures']} | "
            + "; ".join(
                [f"`{ev['sha'][:10]}` fail {', '.join(_link(r) for r in ev['failed'][:2])}" for ev in e["evidence"][:2]]
                + [f"retried in {_link(r)}" for r in e["retried_in"][:1]]
            )
            + " |"
        ),
    )
    lines += _rows(
        "Failing",
        report["failing"],
        "| Test | Failures | SHAs | Latest |",
        lambda e: f"| {testreport.code(e['test'])} | {e['failures']} | {e['shas']} | {_link(e['latest'])} |",
    )
    lines += _rows(
        "New failures",
        report["new_failures"],
        "| Test | Last pass | Last failure |",
        lambda e: f"| {testreport.code(e['test'])} | `{e['last_pass']['sha'][:10]}` | {_link(e['last_failure'])} |",
    )
    lines += _rows(
        "Not analysed",
        report["not_analysed"],
        "| Run | Artifact | File | Reason |",
        lambda n: (
            f"| {n['run']} | {testreport.code(n['artifact'], 80)} | {testreport.code(n['file'], 120)} | "
            f"{testreport.code(n['reason'], 200)} |"
        ),
    )
    lines += _rows(
        "Unread (left out by a cap)",
        report["unread"],
        "| Run | Artifact | File | Reason |",
        lambda n: (
            f"| {n['run']} | {testreport.code(n['artifact'], 80)} | {testreport.code(n['file'], 120)} | "
            f"{testreport.code(n['reason'], 200)} |"
        ),
    )
    return "\n".join(lines) + "\n"


# --- the command line ---------------------------------------------------------------------------

SINCE = re.compile(r"^(\d+)([dh])$")


def parse_since(value: str, now: datetime) -> datetime:
    """`7d`, `72h` or an ISO date or time (UTC when it has no zone, else converted to UTC). At most MAX_LOOKBACK_DAYS back."""
    value = value.strip()
    if m := SINCE.match(value):
        amount = int(m.group(1))
        start = now - (timedelta(days=amount) if m.group(2) == "d" else timedelta(hours=amount))
    else:
        try:
            start = datetime.fromisoformat(value)
        except ValueError:
            raise CiwfError(f"since must be like 7d, 72h or 2026-01-31, not '{value}'") from None
        start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
    if start < now - timedelta(days=MAX_LOOKBACK_DAYS):
        raise CiwfError(f"since reaches back more than {MAX_LOOKBACK_DAYS} days, past any artifact retention")
    if start >= now:
        raise CiwfError(f"since '{value}' is not in the past")
    return start


def split(value: str) -> list[str]:
    return list(dict.fromkeys(part for part in re.split(r"[\s,]+", value) if part))


def bounded(name: str, value: int, cap: int) -> int:
    if not 1 <= value <= cap:
        raise CiwfError(f"{name} must be between 1 and {cap}, not {value}")
    return value


def main(argv: list[str] | None = None, gh: Gh = gh_api, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m ciwf.flake_report",
        description="Find flaky tests in the JUnit artifacts of recent runs (docs/flake-report.md).",
    )
    ap.add_argument("--repo", default=gha.env("GITHUB_REPOSITORY"), help="OWNER/REPO (default: $GITHUB_REPOSITORY)")
    ap.add_argument("--since", default=DEFAULT_SINCE, help="lookback: 7d, 72h or an ISO date (default 7d)")
    ap.add_argument("--workflows", default="", help="workflow files or ids, comma- or space-separated (default: all)")
    ap.add_argument("--events", default=",".join(DEFAULT_EVENTS), help="run events, comma- or space-separated")
    ap.add_argument("--artifact-glob", default=DEFAULT_GLOB, help="artifact name glob (default junit-*)")
    ap.add_argument("--branch", default="", help="push runs only from this branch (default: the default branch)")
    ap.add_argument("--max-runs", type=int, default=DEFAULT_MAX_RUNS, help=f"newest runs read (1-{MAX_RUNS_CAP})")
    ap.add_argument("--max-artifacts", type=int, default=DEFAULT_MAX_ARTIFACTS, help=f"artifacts read (1-{MAX_ARTIFACTS_CAP})")
    ap.add_argument("--out", default="", help="write the JSON report to this file")
    ap.add_argument("--json", action="store_true", help="print the JSON report instead of the Markdown summary")
    ap.add_argument("--fail-on-flaky", action="store_true", help="exit 1 when a test is flaky (default: report only)")
    args = ap.parse_args(argv)

    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo or ""):
        raise CiwfError(f"repo must be OWNER/REPO, not '{args.repo}'")
    events = split(args.events)
    if not events or any(not re.fullmatch(r"[a-z_]+", e) for e in events):
        raise CiwfError(f"events must be event names such as merge_group,push, not '{args.events}'")
    workflows = split(args.workflows)
    glob = args.artifact_glob.strip()
    if not glob:
        raise CiwfError("artifact-glob must not be empty")
    max_runs = bounded("max-runs", args.max_runs, MAX_RUNS_CAP)
    max_artifacts = bounded("max-artifacts", args.max_artifacts, MAX_ARTIFACTS_CAP)
    since = parse_since(args.since, now or datetime.now(UTC))
    branch = args.branch.strip()
    if not branch and "push" in events:
        try:
            branch = str(_json(gh, f"repos/{args.repo}")["default_branch"])
        except (GhError, KeyError, TypeError) as exc:
            raise CiwfError(f"cannot read the default branch of {args.repo}: {exc}") from exc

    scanned = scan(
        gh,
        args.repo,
        workflows=workflows,
        events=events,
        since=since,
        branch=branch,
        glob=glob,
        max_runs=max_runs,
        max_artifacts=max_artifacts,
    )
    classes = classify(scanned.observations)
    scope = {"workflows": workflows, "events": events, "artifact_glob": glob, "push_branch": branch}
    report = build(scanned, classes, repo=args.repo, since=since, scope=scope | {"max_runs": max_runs})
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    summary = render(report)
    gha.write_summary(summary)
    counts = report["counts"]
    if gha.env("GITHUB_ACTIONS") == "true":
        # Test, file and artifact names come from the caller's artifacts, and the runner reads commands anywhere
        # in a log line: the step summary and the JSON keep the details, the log gets only these counts.
        print(
            f"flake-report: {counts['flaky']} flaky, {counts['failing']} failing, {counts['new_failures']} new failures, "
            f"{counts['recovered']} recovered, {counts['not_analysed']} not analysed, {counts['unread']} unread; "
            "details are in the step summary and the JSON report"
        )
        notes = sys.stdout
    else:
        sys.stdout.write(text if args.json else summary)
        notes = sys.stderr if args.json else sys.stdout  # --json keeps stdout for the JSON
    if counts["not_analysed"] or counts["unread"]:
        print(
            f"::warning::flake-report: {counts['not_analysed']} artifacts or files were not analysed, "
            f"{counts['unread']} were left unread by a cap",
            file=notes,
        )
    if no_junit(report):
        print(f"::warning::flake-report: no artifact of the {len(scanned.runs)} runs matches the artifact glob", file=notes)
    if gha.env("GITHUB_OUTPUT"):
        gha.write_outputs(
            {"flaky": str(counts["flaky"]), "not-analysed": str(counts["not_analysed"]), "unread": str(counts["unread"])}
        )
    return 1 if args.fail_on_flaky and counts["flaky"] else 0


if __name__ == "__main__":
    gha.run_main(main)
