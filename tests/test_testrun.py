from pathlib import Path

import pytest
from ciwf import testrun
from ciwf.gha import CiwfError


def inp(**kw) -> testrun.Inputs:
    return testrun.Inputs(**{"runner": "nextest", **kw})


def test_bucket_is_stable_and_covers_every_item():
    items = [f"tests/test_{i}.py" for i in range(20)]
    shards = [testrun.shard_items(items, (k, 3), "files") for k in (1, 2, 3)]
    assert sorted(f for shard in shards for f in shard) == sorted(items)
    assert testrun.bucket("tests/test_alpha.py", 3) == 0


def test_empty_bucket_fails():
    with pytest.raises(CiwfError, match="shard 2/3 has no"):
        testrun.shard_items(["tests/test_alpha.py"], (2, 3), "pytest files")


@pytest.mark.parametrize("raw", ["0/2", "3/2", "2", "a/b", "1/0"])
def test_bad_shard(raw):
    with pytest.raises(CiwfError, match="shard must be k/n"):
        testrun.parse_shard(raw)


@pytest.mark.parametrize(
    ("features", "want"),
    [
        ("", []),
        ("all-features", ["--all-features"]),
        ("serde", ["--features", "serde"]),
        ("serde, std", ["--features", "serde,std"]),
    ],
)
def test_features(features, want):
    assert testrun.feature_args(features) == want


def test_bad_feature():
    with pytest.raises(CiwfError, match="not a feature name"):
        testrun.feature_args("serde;rm")


def test_nextest_command(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: str(tmp_path / "target/nextest/ci"))
    steps = testrun.plan_nextest(inp(shard=(2, 3), features="serde", doctests=True), str(tmp_path), str(tmp_path))
    argv = steps[0].argv
    assert argv[:6] == ["cargo", "nextest", "run", "--workspace", "--locked", "--profile"]
    assert ["--partition", "hash:2/3"] == argv[argv.index("--partition") : argv.index("--partition") + 2]
    assert "--no-tests=fail" in argv and ["--features", "serde"] == argv[argv.index("--features") : argv.index("--features") + 2]
    assert len(steps) == 1  # doctests run on shard 1 only
    first = testrun.plan_nextest(inp(doctests=True, args="-p a"), str(tmp_path), str(tmp_path))
    assert first[1].argv == ["cargo", "test", "-p", "a", "--doc", "--locked"]
    assert "--workspace" not in first[0].argv


def test_nextest_coverage_uses_llvm_cov(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "nextest_junit_dir", lambda cwd: "")
    argv = testrun.plan_nextest(inp(coverage="lcov"), str(tmp_path), str(tmp_path))[0].argv
    assert argv[:3] == ["cargo", "llvm-cov", "nextest"] and "--lcov" in argv


def test_pytest_hash_shard(tmp_path: Path):
    for name in ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf"):
        (tmp_path / "tests").mkdir(exist_ok=True)
        (tmp_path / "tests" / f"test_{name}.py").write_text("")
    steps = testrun.plan_pytest(inp(runner="pytest", shard=(2, 3)), str(tmp_path), str(tmp_path), has_split=False)
    assert steps[0].argv[-1] == "tests/test_bravo.py"
    split = testrun.plan_pytest(inp(runner="pytest", shard=(2, 3)), str(tmp_path), str(tmp_path), has_split=True)
    assert split[0].argv[-4:] == ["--splits", "3", "--group", "2"]


def test_go_without_cgo_reports_race_not_run(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(testrun, "go_patterns", lambda cwd: ["./..."])
    steps, notes = testrun.plan_go(inp(runner="go"), str(tmp_path), str(tmp_path), cgo=False)
    assert "-race" not in steps[0].argv and "race not run" in notes[0]
    steps, _ = testrun.plan_go(inp(runner="go"), str(tmp_path), str(tmp_path), cgo=True)
    assert steps[0].argv[-2:] == ["-race", "./..."]


def test_custom_substitutes_the_shard(tmp_path: Path):
    step = testrun.plan_custom(
        inp(runner="custom", command="task test -- {k} {n}", shard=(2, 5), junit_path="out.xml"), str(tmp_path)
    )[0]
    assert step.argv == ["bash", "-c", "task test -- 2 5"] and step.junit.endswith("out.xml")


def test_read_junit(tmp_path: Path):
    p = tmp_path / "j.xml"
    p.write_text(
        '<testsuites><testsuite name="s"><testcase classname="a" name="ok"/>'
        '<testcase classname="a" name="bad"><failure message="x"/></testcase>'
        '<testcase name="err"><error/></testcase><testcase name="skip"><skipped/></testcase></testsuite></testsuites>'
    )
    res = testrun.read_junit(str(p))
    assert (res.tests, res.failures, res.errors, res.skipped) == (4, 1, 1, 1)
    assert res.failed_names == ["a.bad", "err"]


def test_codecov_refuses_any_self_hosted_runner(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CIWF_RUNNER", "pytest")
    monkeypatch.setenv("CIWF_COVERAGE", "lcov")
    monkeypatch.setenv("CIWF_COVERAGE_UPLOAD", "codecov")
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CIWF_POOL_CACHE", str(tmp_path / "absent"))
    with pytest.raises(CiwfError, match="needs a hosted runner"):
        testrun.read_inputs()
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "github-hosted")
    assert testrun.read_inputs().coverage_upload == "codecov"


def test_codecov_refuses_the_pool(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CIWF_RUNNER", "pytest")
    monkeypatch.setenv("CIWF_COVERAGE", "lcov")
    monkeypatch.setenv("CIWF_COVERAGE_UPLOAD", "codecov")
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CIWF_POOL_CACHE", str(tmp_path))
    with pytest.raises(CiwfError, match="needs a hosted runner"):
        testrun.read_inputs()


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"CIWF_RUNNER": "custom"}, "custom needs a command"),
        ({"CIWF_RUNNER": "pytest", "CIWF_DOCTESTS": "true"}, "doctests is for runner nextest"),
        ({"CIWF_RUNNER": "go", "CIWF_FEATURES": "x"}, "features is for runner nextest"),
        ({"CIWF_RUNNER": "jest"}, "runner must be one of"),
    ],
)
def test_input_errors(monkeypatch, env, error):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match=error):
        testrun.read_inputs()
