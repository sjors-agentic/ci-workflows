"""ciwf.flake_report (flake-report.yml): flaky tests from the JUnit artifacts of recent runs. Every gh call is a fake."""

from __future__ import annotations

import functools
import io
import json
import urllib.parse
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ciwf import flake_report as fr
from ciwf.gha import CiwfError

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "flake-report"
REPO = "o/r"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
S0, S1 = "0" * 40, "1" * 40


@pytest.fixture(autouse=True)
def one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake gh answers at once: starting a thread pool would cost more than the test."""
    monkeypatch.setattr(fr, "WORKERS", 1)


@functools.cache
def xml(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def zipped(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def run(rid: int, sha: str, created: str, event: str = "merge_group") -> fr.Run:
    return fr.Run(rid, sha, event, "ci.yml", created, f"https://github.com/o/r/actions/runs/{rid}")


def obs(test: str, outcome: str, r: fr.Run, artifact: str = "junit-1", retried: bool = False) -> fr.Observation:
    return fr.Observation(test, outcome, r, artifact, retried)


# --- test ids ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("classname", "name", "expected"),
    [
        ("demo::bin/demo", "tests::adds", "demo::bin/demo::tests::adds"),  # nextest: unchanged
        ("D:\\a\\web\\web\\src\\math.test.ts", "math > adds", "src/math.test.ts::math > adds"),  # vitest on Windows
        ("/home/runner/work/web/web/src/a.test.ts", "a", "src/a.test.ts::a"),  # vitest, absolute path
        ("/srv/pool/_work/web/web/src/work/x/y/a.test.ts", "a", "src/work/x/y/a.test.ts::a"),  # self-hosted
        ("./src/a.test.ts", " a ", "src/a.test.ts::a"),
        (
            "tests.test_api",
            "test_object[<Client object at 0x7f3a2c1d0e50>]",
            "tests.test_api::test_object[<Client object at 0x?>]",
        ),
        ("", "TestBare", "TestBare"),
    ],
)
def test_test_id_strips_runner_variations(classname: str, name: str, expected: str) -> None:
    assert fr.test_id(classname, name) == expected


# --- observe ---------------------------------------------------------------------------------------


def test_observe_reads_retries_inside_one_file_as_one_retried_pass() -> None:
    r = run(1, S1, "2026-12-20T10:00:00Z")
    nextest, _ = fr.observe(r, "junit-shard-1", {"junit.xml": xml("nextest-shard-1.xml")})
    pytest_obs, _ = fr.observe(r, "junit-pytest", {"pytest-junit.xml": xml("pytest.xml")})
    by_id = {o.test: o for o in nextest + pytest_obs}
    assert by_id["demo::bin/demo::tests::fetches"].retried  # nextest flakyFailure
    assert (by_id["tests.test_api::test_retry[1]"].outcome, by_id["tests.test_api::test_retry[1]"].retried) == ("pass", True)
    assert not by_id["demo::bin/demo::tests::adds"].retried
    assert by_id["tests.test_api::test_later"].outcome == "skip"
    assert "tests.test_api::test_object[<Client object at 0x?>]" in by_id


def test_observe_lists_malformed_and_non_junit_files_and_keeps_the_rest() -> None:
    r = run(1, S1, "2026-12-20T10:00:00Z")
    files = {"a/vitest.xml": xml("vitest.xml"), "b/cut.xml": xml("malformed.xml"), "c/coverage.xml": b"<coverage/>"}
    found, skipped = fr.observe(r, "junit-web", files)
    assert {o.test for o in found} == {"src/math.test.ts::math > adds", "src/math.test.ts::math > divides"}
    assert [(n.file, n.reason.split(" ")[0]) for n in skipped] == [("b/cut.xml", "not"), ("c/coverage.xml", "not")]
    assert "well-formed" in skipped[0].reason and "JUnit" in skipped[1].reason


def test_observe_an_artifact_without_xml_is_not_analysed() -> None:
    _, skipped = fr.observe(run(1, S1, "t"), "junit-empty", {})
    assert [n.reason for n in skipped] == ["the artifact holds no .xml file"]


# --- classify ----------------------------------------------------------------------------------------


def test_classify_pass_and_fail_on_one_sha_across_shards_or_attempts_is_flaky() -> None:
    a, b = run(1, S1, "2026-12-20T10:00:00Z"), run(2, S1, "2026-12-20T11:00:00Z", "push")
    out = fr.classify(
        [
            obs("t::shard", "pass", a, "junit-1"),
            obs("t::shard", "fail", a, "junit-2"),
            obs("t::runs", "pass", a),
            obs("t::runs", "fail", b),
        ]
    )
    assert [e["test"] for e in out.flaky] == ["t::runs", "t::shard"]
    runs = out.flaky[0]["evidence"][0]
    assert (runs["sha"], [p["run"] for p in runs["passed"]], [f["run"] for f in runs["failed"]]) == (S1, [1], [2])
    assert not out.failing and not out.new_failures


def test_classify_a_pass_after_retry_is_flaky_on_its_own() -> None:
    out = fr.classify([obs("t", "pass", run(1, S1, "x"), retried=True)])
    assert (out.flaky[0]["test"], out.flaky[0]["mixed_shas"], out.flaky[0]["retried"]) == ("t", 0, 1)


def test_classify_outcomes_on_different_shas_are_not_flaky() -> None:
    old, new = run(1, S0, "2026-12-19T10:00:00Z"), run(2, S1, "2026-12-20T10:00:00Z")
    out = fr.classify(
        [
            obs("always", "fail", old),
            obs("always", "fail", new),
            obs("regressed", "pass", old),
            obs("regressed", "fail", new),
            obs("fixed", "fail", old),
            obs("fixed", "pass", new),
            obs("green", "pass", new),
            obs("ignored", "skip", new),
        ]
    )
    assert out.flaky == []
    assert [(e["test"], e["failures"], e["shas"]) for e in out.failing] == [("always", 2, 2)]
    assert [(e["test"], e["last_pass"]["sha"], e["last_failure"]["sha"]) for e in out.new_failures] == [("regressed", S0, S1)]
    assert [e["test"] for e in out.recovered] == ["fixed"]
    assert out.tests == 5


# --- scan, through a fake gh api ----------------------------------------------------------------------


def run_meta(rid: int, sha: str, created: str, event: str) -> dict[str, Any]:
    return {
        "id": rid,
        "head_sha": sha,
        "event": event,
        "path": ".github/workflows/ci.yml",
        "created_at": created,
        "html_url": f"u/{rid}",
    }


def art(aid: int, name: str, expired: bool = False) -> dict[str, Any]:
    return {"id": aid, "name": name, "expired": expired, "size_in_bytes": 1000}


class FakeGh:
    """Answers `gh api` endpoints from tables; records the calls. An unknown endpoint is an API error."""

    def __init__(
        self, runs: dict[str, list[dict[str, Any]]], artifacts: dict[int, list[dict[str, Any]]], zips: dict[int, bytes]
    ) -> None:
        self.runs, self.artifacts, self.zips = runs, artifacts, zips
        self.calls: list[str] = []

    def __call__(self, endpoint: str) -> bytes:
        self.calls.append(endpoint)
        path, _, query = endpoint.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        if path == f"repos/{REPO}":
            return json.dumps({"default_branch": "main"}).encode()
        if path == f"repos/{REPO}/actions/runs":
            page, size = int(q["page"]), int(q["per_page"])
            batch = self.runs.get(q["event"], [])[(page - 1) * size : page * size]
            return json.dumps({"workflow_runs": batch}).encode()
        parts = path.split("/")
        if parts[3:5] == ["actions", "runs"] and parts[-1] == "artifacts" and int(parts[5]) in self.artifacts:
            return json.dumps({"artifacts": self.artifacts[int(parts[5])]}).encode()
        if parts[-1] == "zip" and int(parts[-2]) in self.zips:
            return self.zips[int(parts[-2])]
        raise fr.GhError(f"gh api {path} exited 1: HTTP 404")


@functools.cache
def fixture_zips() -> dict[int, bytes]:
    return {
        11: zipped({"junit.xml": xml("nextest-shard-1.xml")}),
        12: zipped({"junit.xml": xml("nextest-shard-2.xml")}),
        13: zipped({"pytest-junit.xml": xml("pytest.xml")}),
        14: zipped({"vitest.xml": xml("vitest.xml"), "cut.xml": xml("malformed.xml")}),
        21: zipped({"junit.xml": xml("nextest-shard-1-rerun.xml")}),
        22: b"not a zip",
    }


def fixture_gh() -> FakeGh:
    return FakeGh(
        runs={
            "merge_group": [run_meta(1, S1, "2026-12-20T10:00:00Z", "merge_group")],
            "push": [run_meta(2, S1, "2026-12-20T11:00:00Z", "push"), run_meta(3, S0, "2026-12-20T09:00:00Z", "push")],
        },
        artifacts={
            1: [
                art(11, "junit-shard-1"),
                art(12, "junit-shard-2"),
                art(13, "junit-pytest"),
                art(14, "junit-web"),
                art(15, "coverage-lcov"),
                art(16, "junit-old", expired=True),
            ],
            2: [art(21, "junit-shard-1"), art(22, "junit-bad")],
        },
        zips=fixture_zips(),
    )


def main_json(gh: FakeGh, *args: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = fr.main(["--repo", REPO, "--since", "3d", "--events", "merge_group,push", "--json", *args], gh=gh, now=NOW)
    return rc, json.loads(capsys.readouterr().out)


def test_main_classifies_fixture_artifacts_and_lists_what_it_could_not_read(capsys: pytest.CaptureFixture[str]) -> None:
    gh = fixture_gh()
    rc, report = main_json(gh, capsys=capsys)
    assert rc == 0  # report-only by default
    assert [e["test"] for e in report["flaky"]] == [
        "demo::bin/demo::tests::fetches",  # nextest retry in run 1
        "demo::bin/demo::tests::races",  # passed in run 1, failed in run 2, both on S1
        "tests.test_api::test_retry[1]",  # pytest-rerunfailures in run 1
    ]
    assert [e["test"] for e in report["failing"]] == ["demo::parser::tests::broken", "demo::parser::tests::regressed"]
    reasons = {(n["run"], n["artifact"], n["file"]): n["reason"] for n in report["not_analysed"]}
    assert set(reasons) == {(1, "junit-old", ""), (1, "junit-web", "cut.xml"), (2, "junit-bad", ""), (3, "", "")}
    assert "expired" in reasons[(1, "junit-old", "")] and "zip" in reasons[(2, "junit-bad", "")]
    assert "cannot list its artifacts" in reasons[(3, "", "")]
    assert report["scanned"] | {"truncated": None} == {
        "runs": 3,
        "shas": 2,
        "artifacts": 6,
        "tests": 11,
        "results": 14,
        "truncated": None,
    }
    assert not any("/15/" in c for c in gh.calls)  # coverage-lcov does not match junit-*
    push = next(c for c in gh.calls if "event=push" in c)
    assert "branch=main" in push and "status=completed" in push and "created=%3E%3D2026-12-18T12%3A00%3A00Z" in push


def test_main_fail_on_flaky_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    rc, report = main_json(fixture_gh(), "--fail-on-flaky", capsys=capsys)
    assert (rc, report["counts"]["flaky"]) == (1, 3)


def test_main_warns_when_no_artifact_matches_the_glob(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGh(
        runs={"push": [run_meta(1, S1, "2026-12-20T10:00:00Z", "push")]}, artifacts={1: [art(11, "rust-count-1")]}, zips={}
    )
    assert fr.main(["--repo", REPO, "--since", "3d", "--events", "push"], gh=gh, now=NOW) == 0
    out = capsys.readouterr().out
    assert "**Nothing was analysed:** no artifact of these runs matches `junit-*`." in out
    assert "::warning::flake-report: no artifact of the 1 runs matches 'junit-*'" in out


def test_scan_pages_by_100_and_caps_runs_newest_first() -> None:
    many = [run_meta(i, S1, f"2026-12-20T{i // 60:02d}:{i % 60:02d}:00Z", "push") for i in range(250, 0, -1)]
    gh = FakeGh(runs={"push": many}, artifacts={}, zips={})
    out = fr.scan(
        gh, REPO, workflows=[], events=["push"], since=NOW, branch="main", glob="junit-*", max_runs=150, max_artifacts=10
    )
    assert [r.id for r in out.runs[:2]] == [250, 249] and len(out.runs) == 150
    assert sum("actions/runs?" in c for c in gh.calls) == 2  # pages of 100, stopped at the cap
    assert out.truncated == ["push: more than 150 runs in the window"]
    assert len(out.not_analysed) == 150  # every run's artifact listing failed, and each is reported


def test_scan_caps_artifacts_to_the_newest_runs() -> None:
    gh = FakeGh(
        runs={"push": [run_meta(2, S1, "2026-12-20T11:00:00Z", "push"), run_meta(1, S0, "2026-12-20T10:00:00Z", "push")]},
        artifacts={2: [art(21, "junit-a")], 1: [art(11, "junit-a")]},
        zips={21: zipped({"j.xml": xml("vitest.xml")})},
    )
    out = fr.scan(gh, REPO, workflows=[], events=["push"], since=NOW, branch="", glob="junit-*", max_runs=10, max_artifacts=1)
    assert (out.artifacts, out.not_analysed, {o.run.id for o in out.observations}) == (1, [], {2})
    assert out.truncated == ["2 artifacts matched; the 1 of the newest runs were read (max-artifacts)"]


def test_scan_a_failed_run_listing_stops_the_report() -> None:
    def broken(endpoint: str) -> bytes:
        raise fr.GhError("gh api repos/o/r/actions/runs exited 1: HTTP 502")

    with pytest.raises(CiwfError, match="cannot list the push runs of o/r"):
        fr.scan(broken, REPO, workflows=[], events=["push"], since=NOW, branch="", glob="*", max_runs=1, max_artifacts=1)


def test_unzip_xml_refuses_an_oversize_member(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr.testreport, "MAX_FILE_BYTES", 10)
    files, problems = fr.unzip_xml(zipped({"big.xml": b"<testsuites/>", "notes.txt": b"x"}))
    assert (files, problems) == ({}, [("big.xml", "over the size cap")])


# --- inputs --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"), [("7d", "2026-12-14T12:00"), ("36h", "2026-12-20T00:00"), ("2026-12-20", "2026-12-20T00:00")]
)
def test_parse_since(value: str, expected: str) -> None:
    assert fr.parse_since(value, NOW).strftime("%Y-%m-%dT%H:%M") == expected


@pytest.mark.parametrize("value", ["91d", "soon", "0h", "2027-01-01"])
def test_parse_since_refuses(value: str) -> None:
    with pytest.raises(CiwfError):
        fr.parse_since(value, NOW)


@pytest.mark.parametrize(
    "args",
    [
        ["--repo", "nope"],
        ["--repo", REPO, "--max-runs", "1001"],
        ["--repo", REPO, "--events", "Push!"],
        ["--repo", REPO, "--artifact-glob", " "],
    ],
)
def test_main_refuses_bad_inputs(args: list[str]) -> None:
    with pytest.raises(CiwfError):
        fr.main(args, gh=fixture_gh(), now=NOW)


def test_render_escapes_names_and_caps_rows() -> None:
    r = run(1, S1, "x")
    flaky = [obs(f"t|`{i}`", "pass", r, retried=True) for i in range(fr.LIST_CAP + 2)]
    scanned = fr.Scan([r], flaky, [], 1, [])
    text = fr.render(fr.build(scanned, fr.classify(flaky), repo=REPO, since=NOW, scope={}))
    assert "| flaky (pass and fail on one SHA, or passed on retry) | 52 |" in text
    assert "`t\\| 0 `" in text and "2 more in the JSON report." in text
