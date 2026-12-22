"""ciwf.flake_report (flake-report.yml): flaky tests from the JUnit artifacts of recent runs. Every gh call is a fake."""

from __future__ import annotations

import functools
import io
import json
import lzma
import urllib.parse
import warnings
import zipfile
import zlib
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
    """The fake gh answers at once: starting a thread pool would cost more than the test. The tests run
    in local mode, also on a runner, so they never write to its summary or outputs."""
    monkeypatch.setattr(fr, "WORKERS", 1)
    for name in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT"):
        monkeypatch.delenv(name, raising=False)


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
        ("t", "test_p[<function f at 0x7f3a2c1d0e50>]", "t::test_p[<function f at 0x?>]"),
        ("t", "test_p[0x100000]", "t::test_p[0x100000]"),  # a hex parameter is a value, not an address
        ("t", "test_p[0x200000]", "t::test_p[0x200000]"),
        ("t", "test_p[at 0x100000]", "t::test_p[at 0x100000]"),  # literal text, not an object representation
        ("t", "test_p[at 0x200000]", "t::test_p[at 0x200000]"),
        ("t", "test_m[<bound method A.m of <A object at 0x7f3a2c1d0e50>>]", "t::test_m[<bound method A.m of <A object at 0x?>>]"),
    ],
)
def test_test_id_strips_runner_variations(classname: str, name: str, expected: str) -> None:
    assert fr.test_id(classname, name) == expected


# --- observe ---------------------------------------------------------------------------------------


def test_observe_reads_retries_inside_one_file_as_one_retried_pass() -> None:
    r = run(1, S1, "2026-12-20T10:00:00Z")
    nextest, *_ = fr.observe(r, "junit-shard-1", {"junit.xml": xml("nextest-shard-1.xml")})
    pytest_obs, *_ = fr.observe(r, "junit-pytest", {"pytest-junit.xml": xml("pytest.xml")})
    by_id = {o.test: o for o in nextest + pytest_obs}
    assert by_id["demo::bin/demo::tests::fetches"].retried  # nextest flakyFailure
    assert (by_id["tests.test_api::test_retry[1]"].outcome, by_id["tests.test_api::test_retry[1]"].retried) == ("pass", True)
    assert not by_id["demo::bin/demo::tests::adds"].retried
    assert by_id["tests.test_api::test_later"].outcome == "skip"
    assert "tests.test_api::test_object[<Client object at 0x?>]" in by_id


def test_observe_lists_malformed_and_non_junit_files_and_keeps_the_rest() -> None:
    r = run(1, S1, "2026-12-20T10:00:00Z")
    files = {"a/vitest.xml": xml("vitest.xml"), "b/cut.xml": xml("malformed.xml"), "c/coverage.xml": b"<coverage/>"}
    found, skipped, unread = fr.observe(r, "junit-web", files)
    assert unread == []
    assert {o.test for o in found} == {"src/math.test.ts::math > adds", "src/math.test.ts::math > divides"}
    assert [(n.file, n.reason.split(" ")[0]) for n in skipped] == [("b/cut.xml", "not"), ("c/coverage.xml", "not")]
    assert "well-formed" in skipped[0].reason and "JUnit" in skipped[1].reason


def test_observe_an_artifact_without_xml_is_not_analysed() -> None:
    _, skipped, _ = fr.observe(run(1, S1, "t"), "junit-empty", {})
    assert [n.reason for n in skipped] == ["the artifact holds no .xml file"]


GOOGLETEST = (
    b'<testsuites><testsuite name="S"><testcase name="DISABLED_t" status="notrun" result="suppressed" classname="S"/>'
    b'<testcase name="ran" status="run" result="completed" classname="S"/></testsuite></testsuites>'
)


def test_observe_a_googletest_notrun_case_is_a_skip_and_never_makes_a_false_flake() -> None:
    a, b = run(1, S1, "2026-12-20T10:00:00Z"), run(2, S1, "2026-12-20T11:00:00Z")
    found, _, _ = fr.observe(a, "junit-gtest", {"gtest.xml": GOOGLETEST})
    assert {o.test: o.outcome for o in found} == {"S::DISABLED_t": "skip", "S::ran": "pass"}
    failed = b'<testsuite><testcase name="DISABLED_t" classname="S"><failure/></testcase></testsuite>'
    again, _, _ = fr.observe(b, "junit-gtest", {"gtest.xml": failed})
    out = fr.classify(found + again)
    assert out.flaky == []
    assert [e["test"] for e in out.failing] == ["S::DISABLED_t"]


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
            page, size = int(q["page"]), int(q["per_page"])
            listed = self.artifacts[int(parts[5])]
            return json.dumps({"total_count": len(listed), "artifacts": listed[(page - 1) * size : page * size]}).encode()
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


HOSTILE = "::error::modern-command ##[add-mask]legacy-command ::add-mask::secret-value"


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_on_actions_the_log_has_counts_only_and_the_details_go_to_the_summary_and_json(
    extra: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    summary, outputs, out = tmp_path / "summary.md", tmp_path / "output", tmp_path / "report.json"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    failing = f'<testsuite><testcase classname="c" name="{HOSTILE}"><failure/></testcase></testsuite>'.encode()
    gh = FakeGh(
        runs={"push": [run_meta(1, S1, "2026-12-20T10:00:00Z", "push")]},
        artifacts={1: [art(11, "junit-a"), art(12, "junit-##[error]legacy-artifact", expired=True)]},
        zips={11: zipped({"a.xml": failing, "::error::from-a-file.xml": b"<cut"})},
    )
    rc = fr.main(["--repo", REPO, "--since", "3d", "--events", "push", "--out", str(out), *extra], gh=gh, now=NOW)
    captured = capfd.readouterr()
    log = captured.out + captured.err
    assert rc == 0
    assert "flake-report: 0 flaky, 1 failing, 0 new failures, 0 recovered, 2 not analysed, 0 unread;" in log
    for hostile in ("##[", "modern-command", "legacy-", "from-a-file", "secret-value"):
        assert hostile not in log
    assert "modern-command" in summary.read_text() and "legacy-artifact" in summary.read_text()
    assert "from-a-file" in out.read_text()
    assert "flaky=0" in outputs.read_text()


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
    assert "::warning::flake-report: no artifact of the 1 runs matches the artifact glob" in out


def one_artifact_gh(archive: bytes, extra_artifacts: list[dict[str, Any]] | None = None) -> FakeGh:
    """One push run whose artifact `junit-a` (id 11) is `archive`, after `extra_artifacts` in the listing."""
    return FakeGh(
        runs={"push": [run_meta(1, S1, "2026-12-20T10:00:00Z", "push")]},
        artifacts={1: [*(extra_artifacts or []), art(11, "junit-a")]},
        zips={11: archive},
    )


def archive_with_a_damaged_member(kind: str) -> bytes:
    """A zip whose `bad.xml` fails on read, next to a healthy `good.xml`. `kind`: a CRC mismatch (stored), invalid
    deflate data, invalid LZMA properties, or a local header that claims UTF-8 with a name that is not."""
    method = {"crc": zipfile.ZIP_STORED, "zlib": zipfile.ZIP_DEFLATED, "lzma": zipfile.ZIP_LZMA, "name": zipfile.ZIP_STORED}[kind]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bad.xml", b"<testsuites/>" * 40, compress_type=method)
        zf.writestr("good.xml", xml("vitest.xml"), compress_type=zipfile.ZIP_DEFLATED)
    raw = bytearray(buf.getvalue())
    name_len, extra_len = int.from_bytes(raw[26:28], "little"), int.from_bytes(raw[28:30], "little")
    start = 30 + name_len + extra_len  # "bad.xml" is the first member
    if kind == "crc":
        raw[start] ^= 0xFF
    elif kind == "zlib":
        raw[start] = 0xFF  # 0xFF opens a deflate block of the reserved type
    elif kind == "lzma":
        raw[start + 4] = 0xFF  # the LZMA properties byte, after the 4-byte zip header
    else:
        raw[7] |= 0x08  # the local header (not the central directory) sets the UTF-8 name flag
        raw[30] = 0xFF  # and its name starts with a byte that is not UTF-8
    return bytes(raw)


@pytest.mark.parametrize("kind", ["crc", "zlib", "lzma", "name"])
def test_a_damaged_zip_member_is_listed_and_its_healthy_sibling_still_counts(
    kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises((zipfile.BadZipFile, zlib.error, lzma.LZMAError, UnicodeDecodeError)):  # damaged as intended
        zipfile.ZipFile(io.BytesIO(archive_with_a_damaged_member(kind))).read("bad.xml")
    rc, report = main_json(one_artifact_gh(archive_with_a_damaged_member(kind)), capsys=capsys)
    assert rc == 0
    assert report["scanned"]["results"] == 2  # good.xml: vitest.xml's two tests
    assert [(n["run"], n["artifact"], n["file"]) for n in report["not_analysed"]] == [(1, "junit-a", "bad.xml")]
    assert "cannot be read from the zip" in report["not_analysed"][0]["reason"]


def test_an_incomplete_scan_does_not_publish_zero_for_every_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    outputs = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(fr.testreport, "MAX_FILE_BYTES", 10)
    _, report = main_json(one_artifact_gh(zipped({"big.xml": b"<testsuites><testsuite/></testsuites>"})), capsys=capsys)
    assert (report["counts"]["not_analysed"], report["counts"]["unread"]) == (0, 1)
    assert outputs.read_text().splitlines() == ["flaky=0", "not-analysed=0", "unread=1"]


def test_an_artifact_list_past_the_page_cap_is_read_as_far_as_it_goes_and_the_rest_is_unread(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(fr, "MAX_ARTIFACT_PAGES", 2)
    others = [art(1000 + i, f"coverage-{i:03d}") for i in range(249)]  # 249 and junit-a: 250 artifacts, 3 pages of 100
    _, report = main_json(one_artifact_gh(zipped({"j.xml": xml("vitest.xml")}), others), capsys=capsys)
    assert report["counts"]["unread"] == 1
    (entry,) = report["unread"]
    assert (entry["run"], entry["artifact"], entry["file"]) == (1, "", "")
    assert "only 200 of its 250 artifacts were listed" in entry["reason"]
    text = fr.render(report)
    assert "| unread (left out by a cap) | 1 |" in text and "### Unread (left out by a cap) (1)" in text
    assert "only 200 of its 250 artifacts" in text


def test_an_artifact_on_page_11_of_a_run_is_found(capsys: pytest.CaptureFixture[str]) -> None:
    others = [art(1000 + i, f"coverage-{i:04d}") for i in range(1050)]  # junit-a sorts after them, on page 11
    _, report = main_json(one_artifact_gh(zipped({"j.xml": xml("vitest.xml")}), others), capsys=capsys)
    assert (report["scanned"]["artifacts"], report["scanned"]["results"]) == (1, 2)
    assert report["unread"] == [] and report["not_analysed"] == []


def test_the_case_budget_is_shared_by_the_files_of_an_artifact(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(fr.testreport, "MAX_CASES", 3)
    two = b'<testsuite><testcase name="x1"/><testcase name="x2"/></testsuite>'
    archive = zipped({"a.xml": two.replace(b"x", b"a"), "b.xml": two.replace(b"x", b"b"), "c.xml": b"<testsuite/>"})
    _, report = main_json(one_artifact_gh(archive), capsys=capsys)
    assert report["scanned"]["results"] == 2  # a.xml; b.xml would take the artifact past 3 cases
    assert [(n["file"], n["reason"].startswith("not read")) for n in report["unread"]] == [("b.xml", False), ("c.xml", True)]
    assert "budget of 3 test cases" in report["unread"][0]["reason"]


def zipped_with_duplicates(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about a duplicate name
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def test_a_duplicate_zip_member_name_is_unread_and_never_overwrites_the_first(capsys: pytest.CaptureFixture[str]) -> None:
    archive = zipped_with_duplicates([("a.xml", xml("vitest.xml")), ("a.xml", xml("pytest.xml"))])
    _, report = main_json(one_artifact_gh(archive), capsys=capsys)
    assert report["scanned"]["results"] == 2  # vitest.xml, the first
    assert [(n["file"], "duplicate" in n["reason"]) for n in report["unread"]] == [("a.xml", True)]


def test_the_member_cap_counts_every_xml_member_seen_duplicates_included(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(fr.testreport, "MAX_FILES", 2)
    archive = zipped_with_duplicates([("a.xml", xml("vitest.xml")), ("a.xml", b"<testsuite/>"), ("b.xml", xml("pytest.xml"))])
    _, report = main_json(one_artifact_gh(archive), capsys=capsys)
    assert report["scanned"]["results"] == 2  # a.xml only: the duplicate took the second place
    assert [n["file"] for n in report["unread"]] == ["a.xml", "b.xml"]
    assert "over the cap of 2 XML members; this one and 0 more" in report["unread"][1]["reason"]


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


@pytest.mark.parametrize(
    "listing",
    [
        {"workflow_runs": {"1": {"id": 1, "head_sha": S1, "created_at": "2026-12-20T10:00:00Z"}}},
        {"workflow_runs": [{"id": "1", "head_sha": S1, "created_at": "2026-12-20T10:00:00Z"}]},
        {"workflow_runs": [{"id": 1, "created_at": "2026-12-20T10:00:00Z"}]},
        {"workflow_runs": ["run"]},
        {"total_count": 0},
    ],
)
def test_scan_refuses_a_malformed_run_listing_instead_of_reading_it_as_empty(listing: dict[str, Any]) -> None:
    with pytest.raises(CiwfError, match="cannot list the push runs of o/r"):
        fr.scan(
            lambda _endpoint: json.dumps(listing).encode(),
            REPO,
            workflows=[],
            events=["push"],
            since=NOW,
            branch="",
            glob="*",
            max_runs=5,
            max_artifacts=1,
        )


def test_scan_a_failed_run_listing_stops_the_report() -> None:
    def broken(endpoint: str) -> bytes:
        raise fr.GhError("gh api repos/o/r/actions/runs exited 1: HTTP 502")

    with pytest.raises(CiwfError, match="cannot list the push runs of o/r"):
        fr.scan(broken, REPO, workflows=[], events=["push"], since=NOW, branch="", glob="*", max_runs=1, max_artifacts=1)


def test_unzip_xml_refuses_an_oversize_member(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr.testreport, "MAX_FILE_BYTES", 10)
    members = fr.unzip_xml(zipped({"big.xml": b"<testsuites/>", "notes.txt": b"x"}))
    assert (members.files, members.unreadable, members.unread) == ({}, [], [("big.xml", "over the size cap")])


# --- inputs --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("7d", "2026-12-14T12:00"),
        ("36h", "2026-12-20T00:00"),
        ("2026-12-20", "2026-12-20T00:00"),
        ("2026-12-20T10:00:00+04:00", "2026-12-20T06:00"),  # converted to UTC
    ],
)
def test_parse_since(value: str, expected: str) -> None:
    assert fr.parse_since(value, NOW).strftime("%Y-%m-%dT%H:%M") == expected


def test_an_offset_lookback_queries_and_reports_the_utc_window(capsys: pytest.CaptureFixture[str]) -> None:
    gh = fixture_gh()
    _, report = main_json(gh, "--since", "2026-12-20T10:00:00+04:00", capsys=capsys)
    assert report["since"] == "2026-12-20T06:00:00Z"
    push = next(c for c in gh.calls if "event=push" in c)
    assert "created=%3E%3D2026-12-20T06%3A00%3A00Z" in push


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
