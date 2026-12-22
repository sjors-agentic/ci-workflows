import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from ciwf import testreport
from ciwf.gha import CiwfError

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "test-report"
NEVER = re.compile(r"(?!)")
QUARANTINE = re.compile("quarantine", re.IGNORECASE)


def load(name: str) -> list[testreport.Test]:
    return testreport.merge(testreport.parse_junit((FIXTURES / name).read_bytes(), "leg"))


def ids(tests: list[testreport.Test], outcome: str) -> list[str]:
    return sorted(t.name for t in tests if t.outcome == outcome)


# --- one fixture per runner shape: (tests, failed, skipped, flaky) ---------------------------------


@pytest.mark.parametrize(
    ("fixture", "tests", "failed", "skipped", "flaky"),
    [
        ("nextest.xml", 5, ["tests::broken"], 1, ["tests::fetches"]),
        ("pytest.xml", 4, ["test_error_on_setup"], 1, ["test_flaky[1]"]),
        ("vitest.xml", 3, ["math > divides | by zero"], 0, []),
        ("gotestsum.xml", 4, ["TestStore/put"], 0, []),
        ("playwright.xml", 2, [], 0, ["login › signs in"]),
    ],
)
def test_runner_shapes(fixture, tests, failed, skipped, flaky):
    got = load(fixture)
    assert len(got) == tests
    assert ids(got, "fail") == failed
    assert sum(t.outcome == "skip" for t in got) == skipped
    assert sorted(t.name for t in got if t.flaky) == flaky


def test_a_failing_test_with_rerun_markers_is_retried_not_flaky():
    broken = next(t for t in load("nextest.xml") if t.name == "tests::broken")
    assert (broken.outcome, broken.retried, broken.flaky) == ("fail", True, False)


def test_the_time_of_a_failed_attempt_a_marker_records_counts_in_the_test():
    """Playwright with retries reports the passing attempt in the testcase and each failed one as <flakyFailure time>."""
    flaky = next(t for t in load("playwright.xml") if t.name == "login › signs in")
    assert flaky.flaky and flaky.cost == pytest.approx(1.9 + 2.1)
    report = testreport.build(load("playwright.xml"), None, NEVER, 10, 2)
    assert report["seconds"] == pytest.approx(1.9 + 2.1 + 2.1)
    assert report["slowest"][0] == {"id": "login.spec.ts::login › signs in", "seconds": pytest.approx(4.0)}


def test_a_retry_cost_shows_in_the_delta():
    current = load("playwright.xml")
    before = testreport.merge([testreport.Case("leg", "login.spec.ts", "login › signs in", 1.9)])
    baseline = [t for t in current if t.name == "login › signs out"] + before
    out = testreport.compare(current, baseline, warn_total_pct=10, warn_new_seconds=2)
    assert out["delta_pct"] == pytest.approx(2.1 / 4.0 * 100)


def test_a_skip_whose_reason_mentions_rerun_is_a_skip_and_a_real_retry_is_flaky():
    xml = b'<testsuite><testcase name="t"><skipped message="Network unavailable; rerun locally"/></testcase></testsuite>'
    (test,) = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert (test.outcome, test.flaky, test.retried) == ("skip", False, False)
    # pytest-rerunfailures 16.7: the failed attempt and the pass are two testcases
    xml = b'<testsuite><testcase name="t"><failure/></testcase><testcase name="t"/></testsuite>'
    (test,) = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert (test.outcome, test.flaky) == ("pass", True)


def test_a_googletest_case_that_did_not_run_is_a_skip_never_a_pass():
    xml = (
        b'<testsuites><testsuite name="S">'
        b'<testcase name="DISABLED_t" status="notrun" result="suppressed" classname="S"/>'
        b'<testcase name="ran" status="run" result="completed" classname="S"/>'
        b"</testsuite></testsuites>"
    )
    tests = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert {t.name: t.outcome for t in tests} == {"DISABLED_t": "skip", "ran": "pass"}


def test_a_last_attempt_that_failed_is_a_failure():
    xml = b'<testsuite><testcase name="t" time="1"/><testcase name="t" time="1"><failure/></testcase></testsuite>'
    (test,) = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert (test.outcome, test.flaky) == ("fail", False)


def test_a_failed_attempt_followed_by_a_skip_is_a_failure_not_a_flaky_pass():
    xml = b'<testsuite><testcase name="t"><failure/></testcase><testcase name="t"><skipped/></testcase></testsuite>'
    (test,) = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert (test.outcome, test.flaky) == ("fail", False)
    xml = b'<testsuite><testcase name="t"><failure/></testcase><testcase name="t"/></testsuite>'
    (test,) = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert (test.outcome, test.flaky) == ("pass", True)


def test_names_that_share_a_long_prefix_are_distinct_tests():
    prefix = "case[" + "x" * (testreport.MAX_NAME + 20)
    xml = (f'<testsuite><testcase name="{prefix}a]"><failure/></testcase><testcase name="{prefix}b]"/></testsuite>').encode()
    tests = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert sorted((t.name[-2:], t.outcome, t.flaky) for t in tests) == [("a]", "fail", False), ("b]", "pass", False)]


def test_the_same_name_in_two_artifacts_is_two_tests():
    a = testreport.parse_junit(b'<testsuite><testcase name="t"/></testsuite>', "linux")
    b = testreport.parse_junit(b'<testsuite><testcase name="t"><failure/></testcase></testsuite>', "macos")
    tests = testreport.merge(a + b)
    assert len(tests) == 2 and not any(t.flaky for t in tests)


def test_a_parent_test_keeps_only_the_time_of_its_own_code():
    tests = load("gotestsum.xml")
    parent = next(t for t in tests if t.name == "TestStore")
    assert parent.cost == pytest.approx(0.1)
    assert sum(t.cost for t in tests) == pytest.approx(0.1 + 0.4 + 0.5 + 0.05)


def test_slashes_in_vitest_names_are_not_subtests():
    xml = (
        b'<testsuites><testsuite name="api.test.ts">'
        b'<testcase classname="api.test.ts" name="api &gt; GET /users" time="1.0"/>'
        b'<testcase classname="api.test.ts" name="api &gt; GET /users/me" time="2.0"/>'
        b"</testsuite></testsuites>"
    )
    tests = testreport.merge(testreport.parse_junit(xml, "leg"))
    assert [t.cost for t in tests] == [1.0, 2.0]
    assert sum(testreport.costs(tests).values()) == pytest.approx(3.0)


def test_go_subtests_are_subtracted_only_in_the_suite_that_has_go_version():
    xml = (
        b'<testsuites><testsuite name="pkg"><properties><property name="go.version" value="go1.26"/></properties>'
        b'<testcase classname="pkg" name="TestA" time="1.0"/><testcase classname="pkg" name="TestA/b" time="0.6"/></testsuite>'
        b'<testsuite name="web"><testcase classname="web" name="TestA" time="1.0"/>'
        b'<testcase classname="web" name="TestA/b" time="0.6"/></testsuite></testsuites>'
    )
    by_class = {(t.classname, t.name): t.cost for t in testreport.merge(testreport.parse_junit(xml, "leg"))}
    assert by_class[("pkg", "TestA")] == pytest.approx(0.4)
    assert by_class[("web", "TestA")] == pytest.approx(1.0)


# --- untrusted input --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml",
    [
        b'<!DOCTYPE t [<!ENTITY x "y">]><testsuite><testcase name="&x;"/></testsuite>',
        b'<!DOCTYPE testsuite SYSTEM "file:///etc/passwd"><testsuite/>',
        b"<testsuite><testcase name='a'>",
        b"not xml",
    ],
)
def test_parse_refuses_a_dtd_and_broken_xml(xml):
    with pytest.raises(testreport.ReportError):
        testreport.parse_junit(xml, "leg")


def test_parse_caps_the_nesting_and_the_case_count(monkeypatch):
    with pytest.raises(testreport.ReportError, match="nest"):
        testreport.parse_junit(b"<testsuite>" + b"<a>" * 100 + b"</a>" * 100 + b"</testsuite>", "leg")
    monkeypatch.setattr(testreport, "MAX_CASES", 2)
    with pytest.raises(testreport.ReportError, match="test cases"):
        testreport.parse_junit(b"<testsuite>" + b'<testcase name="t"/>' * 3 + b"</testsuite>", "leg")


def test_the_case_cap_counts_all_files(tmp_path, monkeypatch):
    monkeypatch.setattr(testreport, "MAX_CASES", 5)
    (tmp_path / "junit-x").mkdir()
    for name in ("a", "b", "c"):
        (tmp_path / "junit-x" / f"{name}.xml").write_bytes(
            b"<testsuite>" + f'<testcase name="{name}"/>'.encode() * 2 + b"</testsuite>"
        )
    loaded = testreport.load_dir(str(tmp_path))
    assert any("test cases" in e for e in loaded.errors)  # the third file passes the cap of 5
    assert sorted(t.name for t in loaded.tests) == ["a", "b"]


def test_load_dir_stops_collecting_at_the_first_excess_file(tmp_path, monkeypatch):
    (tmp_path / "junit-a").mkdir()
    for i in range(6):
        shutil.copy(FIXTURES / "vitest.xml", tmp_path / "junit-a" / f"f{i}.xml")
    monkeypatch.setattr(testreport, "MAX_FILES", 3)
    loaded = testreport.load_dir(str(tmp_path))
    assert loaded.files == 3 and any("more than 3 XML files" in e for e in loaded.errors)


def test_load_dir_skips_an_unreadable_file_and_reports_it(tmp_path, monkeypatch):
    (tmp_path / "junit-a").mkdir()
    shutil.copy(FIXTURES / "vitest.xml", tmp_path / "junit-a" / "v.xml")
    (tmp_path / "junit-a" / "bad.xml").write_bytes(b'<!DOCTYPE x [<!ENTITY y "z">]><x/>')
    (tmp_path / "junit-a" / "huge.xml").write_bytes(b"<x>" + b" " * 2000)
    monkeypatch.setattr(testreport, "MAX_FILE_BYTES", 1500)
    loaded = testreport.load_dir(str(tmp_path))
    assert len(loaded.errors) == 2
    assert any("bad.xml" in e for e in loaded.errors) and any("huge.xml" in e for e in loaded.errors)


def test_load_dir_names_the_source_after_the_artifact_directory(tmp_path):
    for leg in ("junit-a", "junit-b"):
        (tmp_path / leg).mkdir()
        shutil.copy(FIXTURES / "vitest.xml", tmp_path / leg / "junit.xml")
    loaded = testreport.load_dir(str(tmp_path))
    assert sorted({t.source for t in loaded.tests}) == ["junit-a", "junit-b"]
    assert len(loaded.tests) == 6 and loaded.files == 2 and not loaded.errors


def test_names_become_inert_code_spans():
    assert testreport.code("a`b|c\nd<script>") == "`a b\\|c d<script>`"
    assert len(testreport.code("x" * 1000)) == testreport.MAX_NAME + 2


# --- the comparison ---------------------------------------------------------------------------------


def test_no_baseline_means_no_delta():
    out = testreport.compare(load("vitest.xml"), None, 10, 2)
    assert (out["baseline"], out["delta_pct"], out["new_tests"], out["warnings"]) == (False, None, None, [])


def test_delta_new_tests_and_warnings():
    current = load("nextest.xml")
    baseline = [t for t in current if t.name not in ("tests::quarantine::slow_io", "tests::broken")]
    out = testreport.compare(current, baseline, warn_total_pct=10, warn_new_seconds=1)
    assert [n["id"] for n in out["new_tests"]] == [
        "demo::bin/demo::tests::quarantine::slow_io",
        "demo::bin/demo::tests::broken",
    ]
    assert out["delta_pct"] == pytest.approx((2.89 - 1.36) / 1.36 * 100)
    assert len(out["warnings"]) == 2  # total time and the 1.5 s new test


def test_an_unchanged_matrix_has_the_same_test_count_in_the_baseline_and_now():
    def matrix():
        return testreport.merge([testreport.Case(leg, "c", "t", 1.0) for leg in ("linux", "macos")])

    out = testreport.compare(matrix(), matrix(), 10, 2)
    assert out["baseline_tests"] == len(matrix()) == 2
    assert out["delta_pct"] == 0 and out["new_tests"] == []


def test_a_cheap_new_test_and_a_small_growth_do_not_warn():
    current = load("nextest.xml")
    baseline = [t for t in current if t.name != "tests::broken"]
    out = testreport.compare(current, baseline, warn_total_pct=10, warn_new_seconds=2)
    assert out["new_tests"][0]["seconds"] == pytest.approx(0.03)  # 0.02 s failed, 0.01 s rerun
    assert out["delta_pct"] < 10 and out["warnings"] == []


def test_build_lists_failed_flaky_quarantined_and_the_slowest():
    report = testreport.build(load("nextest.xml") + load("vitest.xml"), None, QUARANTINE, 10, 2)
    assert report["tests"] == 8 and report["skipped"] == 1
    assert report["failed"] == ["demo::bin/demo::tests::broken", "src/math.test.ts::math > divides | by zero"]
    assert report["flaky"] == ["demo::bin/demo::tests::fetches"]
    assert report["retried_failing"] == ["demo::bin/demo::tests::broken"]
    assert report["quarantined"] == ["demo::bin/demo::tests::quarantine::slow_io", "src/math.test.ts::math > @quarantine rounds"]
    assert report["slowest"][0] == {"id": "demo::bin/demo::tests::quarantine::slow_io", "seconds": 1.5}


def test_slowest_is_capped():
    cases = [testreport.Case("", "c", f"t{i}", float(i)) for i in range(40)]
    report = testreport.build(testreport.merge(cases), None, NEVER, 10, 2)
    assert len(report["slowest"]) == testreport.TOP_N and report["slowest"][0]["seconds"] == 39


# --- verdict and exit ------------------------------------------------------------------------------


def decide(seconds=60.0, tests=3, errors=(), budget=None, diff=None, fail_on="both", fail_under=80.0):
    report = {"seconds": seconds, "tests": tests}
    return testreport.decide(
        report=report,
        junit_errors=list(errors),
        budget_minutes=budget,
        diff=diff or {"mode": "off", "status": "off"},
        fail_on=fail_on,
        fail_under=fail_under,
    )


def measured(percent, mode="gate"):
    return {"mode": mode, "status": "measured", "percent": percent}


@pytest.mark.parametrize(
    ("kwargs", "verdict", "fails"),
    [
        ({}, "pass", False),
        ({"tests": 0}, "empty", False),
        ({"budget": 2, "seconds": 90}, "pass", False),
        ({"budget": 1, "seconds": 90}, "fail", True),
        ({"budget": 1, "seconds": 90, "fail_on": "coverage"}, "fail", False),
        ({"budget": 1, "seconds": 90, "fail_on": "never"}, "fail", False),
        ({"diff": measured(79.9)}, "fail", True),
        ({"diff": measured(80.0)}, "pass", False),
        ({"diff": measured(10, "report")}, "pass", False),
        ({"diff": measured(10), "fail_on": "budget"}, "fail", False),
        ({"diff": {"mode": "gate", "status": "measured", "percent": None}}, "pass", False),
        ({"errors": ["a.xml: not well-formed"]}, "error", False),
        ({"errors": ["a.xml: not well-formed"], "budget": 5}, "error", True),
        ({"diff": {"mode": "gate", "status": "no-coverage"}}, "error", True),
        ({"diff": {"mode": "report", "status": "no-coverage"}}, "pass", False),
        ({"diff": {"mode": "gate", "status": "error", "reason": "x"}, "fail_on": "never"}, "error", False),
        # an error blocks only its own gate
        ({"errors": ["a.xml: bad"], "budget": 5, "fail_on": "coverage"}, "error", False),
        ({"errors": ["a.xml: bad"], "diff": measured(95), "fail_on": "coverage"}, "error", False),
        ({"errors": ["a.xml: bad"], "diff": measured(95), "fail_on": "budget"}, "error", False),
        ({"diff": {**measured(95), "rejected": ["x.xml: bad"]}, "budget": 5, "fail_on": "budget"}, "error", False),
        ({"diff": {**measured(95), "rejected": ["x.xml: bad"]}, "fail_on": "coverage"}, "error", True),
        ({"diff": {**measured(95, "report"), "rejected": ["x.xml: bad"]}, "fail_on": "coverage"}, "error", False),
    ],
)
def test_verdict_and_exit(kwargs, verdict, fails):
    out = decide(**kwargs)
    assert (out["verdict"], out["fail"]) == (verdict, fails)


# --- diff coverage ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind"),
    [("lcov.info", "lcov"), ("a.LCOV", "lcov"), ("cobertura-coverage.xml", "xml"), ("cover.out", "go"), ("notes.txt", None)],
)
def test_classify_coverage(name, kind):
    assert testreport.classify_coverage(name) == kind


def coverage_tree(tmp_path: Path) -> Path:
    for leg, name, body in [
        ("coverage-py", "lcov.info", "SF:a.py\nend_of_record\n"),
        ("coverage-rs", "cobertura-coverage.xml", "<coverage/>"),
        ("coverage-go", "cover.out", "mode: set\n"),
        ("coverage-evil", "cobertura.xml", '<!DOCTYPE c [<!ENTITY x "y">]><coverage/>'),
    ]:
        (tmp_path / leg).mkdir()
        (tmp_path / leg / name).write_text(body)
    return tmp_path


def test_plan_reads_lcov_and_cobertura_apart_and_skips_go_and_a_dtd(tmp_path):
    plan = testreport.plan_coverage(mode="report", root=str(coverage_tree(tmp_path)), base="abc")
    assert plan["status"] == "incomplete"
    assert [Path(p).name for p in plan["lcov"]] == ["lcov.info"]
    assert [Path(p).name for p in plan["xml"]] == ["cobertura-coverage.xml"]
    assert plan["ignored"] == ["coverage-go/cover.out"]
    assert len(plan["rejected"]) == 1 and "cobertura.xml" in plan["rejected"][0]


def test_a_merge_group_reports_and_never_gates(tmp_path):
    tree = coverage_tree(tmp_path)
    plan = testreport.plan_coverage(mode="gate", root=str(tree), base="abc", event="merge_group")
    assert (plan["status"], plan["mode"]) == ("incomplete", "report") and plan["note"]
    assert testreport.plan_coverage(mode="gate", root=str(tree), base="abc", event="pull_request")["mode"] == "gate"
    out = decide(diff={"mode": plan["mode"], "status": "measured", "percent": 10.0})
    assert (out["verdict"], out["fail"]) == ("pass", False)


def test_a_rejected_coverage_file_leaves_the_diff_coverage_unmeasured(tmp_path):
    tree = coverage_tree(tmp_path)
    plan = testreport.plan_coverage(mode="gate", root=str(tree), base="abc", event="pull_request")
    assert plan["status"] == "incomplete" and plan["lcov"] and plan["rejected"]
    out = decide(diff=plan, fail_on="coverage")
    assert (out["verdict"], out["fail"], out["coverage_low"]) == ("error", True, False)
    (tmp_path / "coverage-evil" / "cobertura.xml").unlink()
    assert testreport.plan_coverage(mode="gate", root=str(tree), base="abc")["status"] == "ready"


def test_a_failed_coverage_download_is_an_error_for_the_coverage_gate_only(tmp_path):
    plan = testreport.plan_coverage(mode="gate", root=str(tmp_path), base="abc", event="pull_request", download_failed=True)
    assert plan["status"] == "error"
    assert decide(diff=plan, fail_on="coverage")["fail"] is True
    assert decide(diff=plan, fail_on="budget")["fail"] is False
    skipped = testreport.plan_coverage(mode="gate", root=str(tmp_path), base="", event="push", download_failed=True)
    assert skipped["status"] == "skipped"


@pytest.mark.parametrize(
    ("mode", "env", "needed"),
    [
        ("report", {}, "false"),
        ("report", {"CIWF_PR_BASE": "abc"}, "true"),
        ("gate", {"CIWF_MQ_BASE": "abc"}, "true"),
        ("gate", {"CIWF_COMPARE_BRANCH": "main"}, "true"),
        ("off", {"CIWF_PR_BASE": "abc"}, "false"),
    ],
)
def test_coverage_is_downloaded_only_when_the_event_has_a_base(tmp_path, monkeypatch, mode, env, needed):
    for name in ("CIWF_COMPARE_BRANCH", "CIWF_PR_BASE", "CIWF_MQ_BASE"):
        monkeypatch.delenv(name, raising=False)
    for key, value in {"CIWF_DIFF_COVERAGE": mode, "GITHUB_OUTPUT": str(tmp_path / "out"), **env}.items():
        monkeypatch.setenv(key, value)
    assert testreport.cmd_need_coverage() == 0
    assert (tmp_path / "out").read_text().strip() == f"needed={needed}"


def test_an_event_with_no_base_skips_before_the_artifacts_are_read(tmp_path):
    for mode in ("report", "gate"):
        plan = testreport.plan_coverage(mode=mode, root=str(tmp_path / "none"), base="", event="push")
        assert plan["status"] == "skipped"
        assert decide(diff=plan)["verdict"] == "pass"


def test_plan_statuses(tmp_path):
    assert testreport.plan_coverage(mode="off", root=str(tmp_path), base="abc")["status"] == "off"
    assert testreport.plan_coverage(mode="report", root=str(tmp_path / "none"), base="abc")["status"] == "no-coverage"
    tree = coverage_tree(tmp_path)
    assert testreport.plan_coverage(mode="gate", root=str(tree), base="")["status"] == "skipped"


def test_real_istanbul_cobertura_is_accepted_and_loses_its_doctype(tmp_path):
    (tmp_path / "coverage-js").mkdir()
    shutil.copy(FIXTURES / "istanbul-cobertura.xml", tmp_path / "coverage-js" / "cobertura-coverage.xml")
    found = testreport.coverage_files(str(tmp_path))
    assert not found["rejected"]
    (path,) = found["xml"]
    assert b"DOCTYPE" not in Path(path).read_bytes() and b"<coverage" in Path(path).read_bytes()


@pytest.mark.parametrize(
    "doctype",
    [
        b'<!DOCTYPE coverage [<!ENTITY x "y">]>',
        b'<!DOCTYPE coverage SYSTEM "file:///secret.dtd">',
        b'<!DOCTYPE coverage SYSTEM "http://cobertura.sourceforge.net/xml/coverage-04.dtd" [<!ENTITY x "y">]>',
        b'<!DOCTYPE other SYSTEM "http://cobertura.sourceforge.net/xml/coverage-04.dtd">',
    ],
)
def test_any_other_coverage_doctype_is_refused(doctype):
    with pytest.raises(testreport.ReportError):
        testreport.sanitize_coverage_xml(doctype + b"<coverage/>")


def test_too_many_or_too_big_coverage_is_reported_not_dropped(tmp_path, monkeypatch):
    (tmp_path / "coverage-a").mkdir()
    for i in range(4):
        (tmp_path / "coverage-a" / f"f{i}.info").write_text("SF:a.py\nend_of_record\n")
    monkeypatch.setattr(testreport, "MAX_FILES", 3)
    found = testreport.coverage_files(str(tmp_path))
    assert len(found["lcov"]) == 3 and any("more than 3" in r for r in found["rejected"])
    monkeypatch.setattr(testreport, "MAX_FILES", 500)
    monkeypatch.setattr(testreport, "MAX_TOTAL_BYTES", 50)
    found = testreport.coverage_files(str(tmp_path))
    assert len(found["lcov"]) == 2 and len(found["rejected"]) == 2  # 22 bytes each


def test_diff_cover_is_pinned_and_diffs_against_the_base():
    cmd = testreport.diff_cover_command("12.0.0", ["a.info"], "deadbeef", "/t/out.json")
    assert cmd[:2] == ["uvx", "diff-cover==12.0.0"]
    assert cmd[cmd.index("--compare-branch") + 1] == "deadbeef"
    assert cmd[cmd.index("--format") + 1] == "json:/t/out.json"


def fake_diff_cover(results: dict[str, dict], rc: int = 0):
    def run(cmd: list[str]) -> int:
        kind = "lcov" if cmd[2].endswith(".info") else "xml"
        out = cmd[cmd.index("--format") + 1].removeprefix("json:")
        Path(out).write_text(json.dumps(results[kind]))
        return rc

    return run


def stats(files: dict[str, tuple[list[int], list[int]]]):
    """diff-cover's JSON for {file: (covered lines, missing lines)}."""
    return {"src_stats": {f: {"covered_lines": c, "violation_lines": m} for f, (c, m) in files.items()}}


def test_the_two_formats_combine_into_one_percentage(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    plan = {"base": "b", "lcov": ["a.info"], "xml": ["b.xml"]}
    run = fake_diff_cover({"lcov": stats({"a.py": ([4], [5, 6])}), "xml": stats({"b.py": ([3], [4])})})
    out = testreport.run_diff_cover(plan, str(tmp_path), run)
    assert out["status"] == "measured" and out["lines"] == 5 and out["missing"] == 3
    assert out["percent"] == pytest.approx(40.0)
    assert out["files"] == {"a.py": [5, 6], "b.py": [4]}


def test_a_line_that_both_formats_measure_counts_once_and_a_hit_from_either_covers_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    plan = {"base": "b", "lcov": ["a.info"], "xml": ["b.xml"]}
    run = fake_diff_cover({"lcov": stats({"a.py": ([4], [5])}), "xml": stats({"a.py": ([5], [4])})})
    out = testreport.run_diff_cover(plan, str(tmp_path), run)
    assert (out["lines"], out["missing"], out["files"]) == (2, 0, {})
    assert out["percent"] == pytest.approx(100.0)


def test_no_measured_lines_is_no_percentage(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    out = testreport.run_diff_cover(
        {"base": "b", "lcov": ["a.info"], "xml": []}, str(tmp_path), fake_diff_cover({"lcov": stats({})})
    )
    assert out["status"] == "measured" and out["percent"] is None


@pytest.mark.parametrize("rc", [1, 2])
def test_a_diff_cover_failure_is_an_error(tmp_path, monkeypatch, rc):
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    out = testreport.run_diff_cover(
        {"base": "b", "lcov": ["a.info"], "xml": []}, str(tmp_path), fake_diff_cover({"lcov": stats({"a.py": ([1], [])})}, rc)
    )
    assert out["status"] == "error" and str(rc) in out["reason"]


def test_unreadable_diff_cover_output_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    out = testreport.run_diff_cover(
        {"base": "b", "lcov": ["a.info"], "xml": []}, str(tmp_path), fake_diff_cover({"lcov": {"x": 1}})
    )
    assert out["status"] == "error"


HOSTILE = "::error::modern-command ##[add-mask]legacy-command ##[error]legacy-error"


def assert_no_runner_command(text: str) -> None:
    assert "##[" not in text
    own = ("::group::", "::endgroup::", "::warning::", "::notice::")
    assert not [line for line in text.splitlines() if line.lstrip().startswith("::") and not line.startswith(own)]
    assert "modern-command" not in text and "legacy-" not in text and "from-a-path" not in text


def test_diff_cover_output_and_artifact_paths_stay_out_of_the_log(tmp_path, monkeypatch, capfd):
    hostile = tmp_path / "x.info\n::error::from-a-path ##[error]from-a-path\x1b"
    script = "import sys, json; print(sys.argv[2]); print(sys.argv[3]); sys.stderr.write(sys.argv[3] + '\\n'); sys.exit(3)"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("CIWF_DIFF_COVER_VERSION", "12.0.0")
    monkeypatch.setattr(
        testreport,
        "diff_cover_command",
        lambda _v, files, _b, out: [sys.executable, "-c", script, out, HOSTILE, *files],
    )
    result = testreport.run_diff_cover({"base": "b", "lcov": [str(hostile)], "xml": []}, str(tmp_path))
    assert result["status"] == "error"
    captured = capfd.readouterr()
    assert_no_runner_command(captured.out + captured.err)
    assert "exit 3" in captured.out
    text = summary.read_text()
    assert "legacy-command" in text  # the Markdown summary keeps the diagnostic
    assert "\x1b" not in text and "\r" not in text


def test_gh_stderr_stays_out_of_the_log(monkeypatch, capfd):
    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=HOSTILE + "\n")

    monkeypatch.setattr(testreport.subprocess, "run", fake_run)
    assert testreport.gh_cli(["run", "list", "--branch", HOSTILE]) == (1, "")
    captured = capfd.readouterr()
    assert_no_runner_command(captured.out + captured.err)
    assert "exit 1" in captured.out


def test_the_report_summary_goes_to_the_step_summary_not_the_log(tmp_path, monkeypatch, capfd):
    xml = (FIXTURES / "vitest.xml").read_text().replace("divides | by zero", HOSTILE)
    run_report(tmp_path, monkeypatch, baseline=False, junit_xml=xml)
    captured = capfd.readouterr()
    assert_no_runner_command(captured.out + captured.err)
    assert "legacy-command" in (tmp_path / "summary.md").read_text()


# --- the baseline ----------------------------------------------------------------------------------


def test_workflow_file_comes_from_the_workflow_ref():
    assert testreport.workflow_file("o/r/.github/workflows/ci.yml@refs/pull/3/merge") == "ci.yml"


def test_the_baseline_run_is_the_newest_default_branch_push_or_schedule_not_this_run():
    runs = [
        {"databaseId": 6, "event": "push", "createdAt": "2026-01-01T10:00:00Z"},
        {"databaseId": 8, "event": "workflow_dispatch", "createdAt": "2026-01-03T10:00:00Z"},
        {"databaseId": 7, "event": "schedule", "createdAt": "2026-01-02T10:00:00Z"},
        {"databaseId": 9, "event": "push", "createdAt": "2026-01-04T10:00:00Z"},
        {"databaseId": 5, "event": "push", "createdAt": "2025-12-31T10:00:00Z"},
    ]
    newest = testreport.newest_baseline_run(runs, 9)
    assert newest is not None and newest["databaseId"] == 7
    assert testreport.newest_baseline_run([], 9) is None


def fake_gh(runs_by_event: dict[str, list[dict]], artifacts: dict[int, bool], calls: list):
    def gh(args: list[str]) -> tuple[int, str]:
        calls.append(args)
        if args[:2] == ["run", "list"]:
            return 0, json.dumps(runs_by_event.get(args[args.index("--event") + 1], []))
        run = int(args[2])
        if not artifacts.get(run):
            return 1, ""
        dest = Path(args[args.index("--dir") + 1]) / "junit-a"
        dest.mkdir(parents=True)
        shutil.copy(FIXTURES / "vitest.xml", dest / "junit.xml")
        return 0, ""

    return gh


def fetch(tmp_path, runs_by_event, artifacts):
    calls: list = []
    got = testreport.fetch_baseline(
        fake_gh(runs_by_event, artifacts, calls),
        workflow="ci.yml",
        branch="main",
        current_run_id=1,
        pattern="junit-*",
        dest=str(tmp_path / "base"),
    )
    return got, calls


def run(number, event, created):
    return {"databaseId": number, "event": event, "headSha": f"sha{number}", "createdAt": created}


def test_the_baseline_is_the_newest_push_or_schedule_run_with_artifacts(tmp_path):
    runs = {
        "push": [run(5, "push", "2026-01-02T00:00:00Z")],
        "schedule": [run(4, "schedule", "2026-01-03T00:00:00Z")],
    }
    got, calls = fetch(tmp_path, runs, {4: True, 5: True})
    assert got == {"run": 4, "sha": "sha4", "event": "schedule"}
    assert [c[:2] for c in calls] == [["run", "list"], ["run", "list"], ["run", "download"]]
    for c in calls[:2]:
        assert c[c.index("--status") + 1] == "success" and c[c.index("--branch") + 1] == "main"
    assert sorted(c[c.index("--event") + 1] for c in calls[:2]) == ["push", "schedule"]


def test_a_newest_run_without_artifacts_is_no_baseline_and_an_older_run_is_not_used(tmp_path):
    runs = {"push": [run(n, "push", f"2026-01-0{n}T00:00:00Z") for n in (5, 4, 3)]}
    got, calls = fetch(tmp_path, runs, {3: True, 4: True})
    assert got is None
    assert [c[:3] for c in calls if c[:2] == ["run", "download"]] == [["run", "download", "5"]]


def test_a_failing_run_list_is_no_baseline(tmp_path):
    got = testreport.fetch_baseline(
        lambda _args: (1, ""), workflow="ci.yml", branch="main", current_run_id=1, pattern="junit-*", dest=str(tmp_path)
    )
    assert got is None


def test_a_failed_lookup_means_no_baseline_even_when_the_other_lookup_has_runs(tmp_path):
    calls: list = []

    def gh(args: list[str]) -> tuple[int, str]:
        calls.append(args)
        if args[args.index("--event") + 1] == "push":
            return 1, ""
        return 0, json.dumps([run(4, "schedule", "2026-01-03T00:00:00Z")])

    got = testreport.fetch_baseline(
        gh, workflow="ci.yml", branch="main", current_run_id=1, pattern="junit-*", dest=str(tmp_path / "base")
    )
    assert got is None
    assert all(c[:2] == ["run", "list"] for c in calls)


# --- the report step end to end ---------------------------------------------------------------------


def run_report(
    tmp_path, monkeypatch, *, baseline=False, baseline_xml=None, junit_xml=None, only_junit_xml=False, **env
) -> dict[str, str]:
    junit = tmp_path / "junit"
    for leg, fixture in [("junit-rust", "nextest.xml"), ("junit-js", "vitest.xml")]:
        (junit / leg).mkdir(parents=True)
        if not only_junit_xml:
            shutil.copy(FIXTURES / fixture, junit / leg / "junit.xml")
    if junit_xml is not None:
        (junit / "junit-js" / "junit.xml").write_text(junit_xml)
    base_dir = tmp_path / "base"
    meta = tmp_path / "meta.json"
    if baseline:
        (base_dir / "junit-rust").mkdir(parents=True)
        slim = (FIXTURES / "nextest.xml").read_text().replace("tests::quarantine::slow_io", "tests::quarantine::gone")
        (base_dir / "junit-rust" / "junit.xml").write_text(baseline_xml if baseline_xml is not None else slim)
        meta.write_text(json.dumps({"run": 7, "sha": "abc", "event": "push"}))
    out = tmp_path / "out"
    values = {
        "CIWF_JUNIT_DIR": str(junit),
        "CIWF_BASELINE_DIR": str(base_dir),
        "CIWF_BASELINE_META": str(meta),
        "CIWF_DIFF_FILE": str(tmp_path / "diff.json"),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        **env,
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    rc = testreport.cmd_report()
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return {**outputs, "rc": str(rc)}


def test_report_without_a_baseline(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch)
    assert (out["tests"], out["flaky"], out["quarantined"], out["verdict"], out["rc"]) == ("8", "1", "2", "pass", "0")
    assert out["delta-pct"] == "" and out["new-tests"] == "" and out["diff-coverage"] == ""
    results = json.loads(out["results"])
    assert results["failed"] == ["demo::bin/demo::tests::broken", "src/math.test.ts::math > divides | by zero"]
    summary = (tmp_path / "summary.md").read_text()
    assert "needs a bead" in summary and "No baseline" in summary


def test_report_with_a_baseline_and_a_budget_gate(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch, baseline=True, CIWF_BUDGET_MINUTES="0.01", CIWF_FAIL_ON="budget")
    assert out["new-tests"] == "4" and out["delta-pct"] != ""
    assert (out["verdict"], out["rc"]) == ("fail", "1")


def test_report_omits_the_comparison_for_an_unreadable_baseline(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch, baseline=True, baseline_xml="<testsuites><oops>")
    assert out["new-tests"] == "" and out["delta-pct"] == ""
    assert (out["verdict"], out["rc"]) == ("pass", "0")
    assert "could not be read" in (tmp_path / "summary.md").read_text()


def test_a_failed_junit_download_is_an_error_that_blocks_only_the_budget_gate(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch, CIWF_JUNIT_DOWNLOAD="failure", CIWF_BUDGET_MINUTES="60", CIWF_FAIL_ON="budget")
    assert (out["verdict"], out["rc"]) == ("error", "1")
    (tmp_path / "again").mkdir()
    out = run_report(tmp_path / "again", monkeypatch, CIWF_JUNIT_DOWNLOAD="failure", CIWF_FAIL_ON="coverage")
    assert (out["verdict"], out["rc"]) == ("error", "0")


def test_a_failed_junit_download_is_not_compared_with_the_baseline(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch, baseline=True, CIWF_JUNIT_DOWNLOAD="failure")
    assert out["verdict"] == "error"
    assert out["delta-pct"] == "" and out["new-tests"] == ""
    results = json.loads(out["results"])
    assert results["delta_pct"] is None and results["new_tests"] is None
    assert "not compared with the baseline" in (tmp_path / "summary.md").read_text()


def test_no_matching_junit_artifacts_are_not_compared_with_the_baseline(tmp_path, monkeypatch):
    base = tmp_path / "base" / "junit-rust"
    base.mkdir(parents=True)
    shutil.copy(FIXTURES / "nextest.xml", base / "junit.xml")
    (tmp_path / "meta.json").write_text(json.dumps({"run": 7, "sha": "abc", "event": "push"}))
    (tmp_path / "junit").mkdir()
    for key, value in {
        "CIWF_JUNIT_DIR": str(tmp_path / "junit"),
        "CIWF_BASELINE_DIR": str(tmp_path / "base"),
        "CIWF_BASELINE_META": str(tmp_path / "meta.json"),
        "CIWF_DIFF_FILE": str(tmp_path / "none.json"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }.items():
        monkeypatch.setenv(key, value)
    assert testreport.cmd_report() == 0
    out = dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines() if "=" in line)
    assert out["verdict"] == "empty" and out["delta-pct"] == "" and out["new-tests"] == ""
    assert json.loads(out["results"])["delta_pct"] is None
    assert "not compared with the baseline" in (tmp_path / "summary.md").read_text()


def test_a_real_junit_file_with_no_tests_is_still_compared_with_the_baseline(tmp_path, monkeypatch):
    out = run_report(tmp_path, monkeypatch, baseline=True, junit_xml="<testsuites></testsuites>", only_junit_xml=True)
    assert (out["tests"], out["delta-pct"], out["new-tests"]) == ("0", "-100.0", "0")
    assert out["verdict"] == "empty"


def test_a_coverage_file_in_the_junit_download_is_not_a_run_of_zero_tests(tmp_path, monkeypatch):
    cobertura = '<coverage line-rate="1"><packages/></coverage>'
    out = run_report(tmp_path, monkeypatch, baseline=True, junit_xml=cobertura, only_junit_xml=True)
    assert (out["tests"], out["delta-pct"], out["new-tests"], out["verdict"]) == ("0", "", "", "empty")
    assert "not compared with the baseline" in (tmp_path / "summary.md").read_text()
    (tmp_path / "gate").mkdir()
    out = run_report(tmp_path / "gate", monkeypatch, junit_xml=cobertura, only_junit_xml=True, CIWF_BUDGET_MINUTES="1")
    assert (out["verdict"], out["rc"]) == ("error", "1")
    # beside real JUnit files it is left out, not an error, also with the Cobertura DTD Istanbul declares
    istanbul = (FIXTURES / "istanbul-cobertura.xml").read_text(encoding="utf-8")
    assert "<!DOCTYPE coverage" in istanbul
    for case, xml in (("mixed", cobertura), ("mixed-dtd", istanbul)):
        (tmp_path / case).mkdir()
        out = run_report(tmp_path / case, monkeypatch, junit_xml=xml, CIWF_BUDGET_MINUTES="60")
        assert (out["tests"], out["verdict"]) == ("5", "pass")  # the nextest fixture only


def test_a_junit_file_with_a_dtd_is_still_refused():
    with pytest.raises(testreport.ReportError, match="DTD") as exc:
        testreport.parse_junit(b'<!DOCTYPE testsuite SYSTEM "x.dtd"><testsuite/>', "leg")
    assert not isinstance(exc.value, testreport.NotJunitError)


def test_ignored_xml_still_counts_against_the_read_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(testreport, "MAX_TOTAL_BYTES", 150)
    (tmp_path / "junit-x").mkdir()
    (tmp_path / "junit-x" / "a-coverage.xml").write_text("<coverage>" + " " * 100 + "</coverage>")
    (tmp_path / "junit-x" / "b-junit.xml").write_text('<testsuite><testcase name="t"/></testsuite>' + " " * 60)
    loaded = testreport.load_dir(str(tmp_path))
    assert loaded.not_junit == ["junit-x/a-coverage.xml"]
    assert any("size cap" in e for e in loaded.errors)


def test_a_budget_gate_with_no_junit_files_is_an_error_that_fails(tmp_path, monkeypatch):
    (tmp_path / "junit").mkdir()
    for key, value in {
        "CIWF_JUNIT_DIR": str(tmp_path / "junit"),
        "CIWF_DIFF_FILE": str(tmp_path / "none.json"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "CIWF_BUDGET_MINUTES": "1",
        "CIWF_FAIL_ON": "budget",
    }.items():
        monkeypatch.setenv(key, value)
    assert testreport.cmd_report() == 1
    assert "verdict=error" in (tmp_path / "out").read_text()
    monkeypatch.setenv("CIWF_FAIL_ON", "coverage")
    assert testreport.cmd_report() == 0


def test_the_outputs_cut_long_names_but_the_failure_is_kept(tmp_path, monkeypatch):
    name = "case[" + "x" * (testreport.MAX_NAME + 50)
    xml = f'<testsuites><testsuite><testcase name="{name}a"><failure/></testcase><testcase name="{name}b"/></testsuite></testsuites>'
    out = run_report(tmp_path, monkeypatch, junit_xml=xml)
    results = json.loads(out["results"])
    assert out["flaky"] == "1"  # only the nextest fixture's flaky test
    assert any(n.startswith("case[") and len(n) == testreport.MAX_NAME for n in results["failed"])


def test_report_publishes_no_percentage_for_an_incomplete_measurement(tmp_path, monkeypatch):
    (tmp_path / "diff.json").write_text(
        json.dumps({"mode": "gate", "status": "incomplete", "rejected": ["x.xml: bad"], "reason": "a coverage file was rejected"})
    )
    out = run_report(tmp_path, monkeypatch, CIWF_FAIL_ON="never")
    assert out["diff-coverage"] == "" and out["verdict"] == "error"
    assert json.loads(out["results"])["diff_coverage"]["percent"] is None


def test_report_reads_the_diff_coverage_result(tmp_path, monkeypatch):
    (tmp_path / "diff.json").write_text(
        json.dumps({"mode": "gate", "status": "measured", "percent": 50.0, "lines": 4, "missing": 2, "files": {"a.py": [3, 4]}})
    )
    out = run_report(tmp_path, monkeypatch)
    assert (out["diff-coverage"], out["verdict"], out["rc"]) == ("50.0", "fail", "1")


def test_report_with_no_junit_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_JUNIT_DIR", str(tmp_path / "nothing"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("CIWF_DIFF_FILE", str(tmp_path / "none.json"))
    assert testreport.cmd_report() == 0
    assert "verdict=empty" in (tmp_path / "out").read_text()


@pytest.mark.parametrize(
    "env",
    [
        {"CIWF_FAIL_ON": "sometimes"},
        {"CIWF_BUDGET_MINUTES": "soon"},
        {"CIWF_WARN_TOTAL_PCT": "-1"},
        {"CIWF_QUARANTINE_PATTERN": "("},
    ],
)
def test_bad_inputs_are_refused(tmp_path, monkeypatch, env):
    with pytest.raises(CiwfError):
        run_report(tmp_path, monkeypatch, **env)
