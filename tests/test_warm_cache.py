"""ciwf.warm_cache (warm-cache.yml): the trust check and the marker key of a cache warm-up."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from ciwf import warm_cache

REPO = Path(__file__).resolve().parent.parent
BLOCK = REPO / ".github" / "workflows" / "warm-cache.yml"
DOC = REPO / "docs" / "warm-cache.md"

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
TRUSTED = {"CIWF_EVENT": "push", "CIWF_REF": "refs/heads/main", "CIWF_DEFAULT_BRANCH": "main", "CIWF_FORK": "false"}


def run(monkeypatch, capsys, tmp_path, **env) -> tuple[int, dict[str, str], str]:
    out = tmp_path / "github_output"
    out.unlink(missing_ok=True)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    for name, value in {**TRUSTED, "CIWF_BLOCK_SHA": "b" * 40, **env}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as exc:
        warm_cache.gha.run_main(warm_cache.main)
    values = dict(line.split("=", 1) for line in out.read_text().splitlines()) if out.exists() else {}
    return int(exc.value.code or 0), values, capsys.readouterr().out


@pytest.mark.parametrize(
    ("event", "ref", "fork", "why"),
    [
        ("push", "refs/heads/main", False, ""),
        ("schedule", "refs/heads/main", False, ""),
        ("push", "refs/heads/feature", False, "a push run on refs/heads/feature"),
        ("pull_request", "refs/pull/7/merge", False, "a pull_request run"),
        ("pull_request_target", "refs/heads/main", False, "a pull_request_target run"),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", False, "a merge_group run"),
        ("workflow_dispatch", "refs/heads/main", False, "a workflow_dispatch run"),
        ("push", "refs/heads/main", True, "a fork"),
    ],
)
def test_only_a_push_or_schedule_on_the_default_branch_of_the_repository_may_save(event, ref, fork, why):
    assert warm_cache.refusal(event=event, ref=ref, default_branch="main", fork=fork) == why


@pytest.mark.parametrize("mode", ["probe", "mark"])
def test_both_calls_fail_with_an_error_on_an_untrusted_event(monkeypatch, capsys, tmp_path, mode):
    code, values, out = run(monkeypatch, capsys, tmp_path, CIWF_MODE=mode, CIWF_EVENT="pull_request", CIWF_KEY="k")
    assert code == 1 and values == {}
    assert "::error::warm-cache saves only from a push or schedule on the default branch, never from a pull_request run" in out


def key(tracked: list[str], *, patterns=warm_cache.DEFAULT_PATTERNS, block="b" * 40, now=NOW) -> str:
    return warm_cache.marker_key(
        tracked=tracked,
        patterns=list(patterns),
        workflow=".github/workflows/warm.yml",
        block_sha=block,
        os_name="Linux",
        arch="X64",
        now=now,
    )


def test_the_key_follows_the_cache_inputs_and_nothing_else(git_repo):
    git_repo.write(".github/workflows/warm.yml", "on: push\n")
    git_repo.write("Cargo.toml", "[workspace]\n")
    git_repo.write("crates/a/Cargo.toml", "[package]\n")
    git_repo.write("crates/a/src/lib.rs", "pub fn a() {}\n")
    tracked = ["Cargo.toml", "crates/a/Cargo.toml", "crates/a/src/lib.rs"]
    first = key(tracked)
    assert first.startswith("ciwf-warm-v1-Linux-X64-2026w52-")
    git_repo.write("crates/a/src/lib.rs", "pub fn b() {}\n")
    assert key(tracked) == first, "a source change keeps the Rust cache keys, so it needs no warm-up"
    git_repo.write("crates/a/Cargo.toml", "[package]\nname = 'a'\n")
    assert key(tracked) != first, "a nested manifest is a cache input"


def test_the_block_commit_the_week_the_warm_workflow_and_hash_files_start_a_new_marker(git_repo):
    git_repo.write(".github/workflows/warm.yml", "on: push\n")
    git_repo.write("Cargo.lock", "# lock\n")
    git_repo.write(".config/nextest.toml", "[profile]\n")
    tracked = ["Cargo.lock", ".config/nextest.toml"]
    first = key(tracked)
    assert key(tracked, block="c" * 40) != first
    assert key(tracked, now=datetime(2026, 12, 29, tzinfo=UTC)) != first
    assert key(tracked, patterns=[*warm_cache.DEFAULT_PATTERNS, "nextest.toml"]) != first
    git_repo.write(".github/workflows/warm.yml", "on: [push]\n")
    assert key(tracked) != first


WORKFLOW_REF = {"CIWF_WORKFLOW_REF": "o/r/.github/workflows/warm.yml@refs/heads/main", "CIWF_REPOSITORY": "o/r"}


def test_the_probe_writes_a_key_for_the_tracked_files(monkeypatch, capsys, git_repo):
    git_repo.write("Cargo.lock", "# lock\n")
    git_repo.write(".github/workflows/warm.yml", "on: push\n")
    git_repo.git("add", "-A")
    env = {"CIWF_MODE": "probe", "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", **WORKFLOW_REF}
    code, values, _ = run(monkeypatch, capsys, git_repo.path, **env)
    assert code == 0 and values["key"].startswith("ciwf-warm-v1-Linux-X64-")


@pytest.mark.parametrize("config", ["mise/config.toml", ".config/mise/config.toml", ".config/mise.toml", "crates/a/mise.toml"])
def test_every_mise_config_that_setup_ci_reads_is_a_key_input(git_repo, config):
    """A Rust bump in any mise config setup-ci reads changes the test leg's toolchain, so it must warm again."""
    git_repo.write(".github/workflows/warm.yml", "on: push\n")
    git_repo.write(config, '[tools]\nrust = "1.100.0"\n')
    first = key([config])
    git_repo.write(config, '[tools]\nrust = "1.101.0"\n')
    assert key([config]) != first


def test_a_probe_without_the_workflow_path_has_no_key(monkeypatch, capsys, git_repo):
    """The warm workflow holds the legs' `with:`; a key without it could hit after the legs changed."""
    git_repo.write("Cargo.lock", "# lock\n")
    git_repo.git("add", "-A")
    code, values, out = run(monkeypatch, capsys, git_repo.path, CIWF_MODE="probe", CIWF_WORKFLOW_REF="", CIWF_REPOSITORY="o/r")
    assert code == 0 and values == {"key": ""}
    assert "::warning::warm-cache: no marker key (the caller's workflow path is not in github.workflow_ref)" in out


@pytest.mark.parametrize("env", [{"CIWF_BLOCK_SHA": ""}, {"GIT_DIR": "/nonexistent"}], ids=["no-block-sha", "no-git"])
def test_a_probe_that_cannot_compute_the_key_reports_no_key_so_the_legs_run(monkeypatch, capsys, git_repo, env):
    code, values, out = run(monkeypatch, capsys, git_repo.path, CIWF_MODE="probe", **WORKFLOW_REF, **env)
    assert code == 0 and values == {"key": ""}
    assert "::warning::warm-cache: no marker key" in out


def test_mark_saves_the_marker_under_the_key(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    code, values, _ = run(monkeypatch, capsys, tmp_path, CIWF_MODE="mark", CIWF_KEY="ciwf-warm-v1-k")
    assert code == 0 and values == {"save": "true"}
    assert (tmp_path / ".ciwf-warm-marker" / "warmed").read_text().startswith("ciwf-warm-v1-k\n")


def test_mark_without_a_key_saves_nothing(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    code, values, _ = run(monkeypatch, capsys, tmp_path, CIWF_MODE="mark", CIWF_KEY="")
    assert code == 0 and values == {"save": "false"}
    assert not (tmp_path / ".ciwf-warm-marker").exists()


def test_workflow_path_strips_the_repository_and_the_ref():
    assert warm_cache.workflow_path("o/r/.github/workflows/warm.yml@refs/heads/main", "o/r") == ".github/workflows/warm.yml"
    assert warm_cache.workflow_path("", "o/r") == ""


def evaluate(expression: str, values: dict[str, str]) -> bool:
    """A GitHub expression of `name == 'literal'` or `name != 'literal'` terms, joined by || (outer)
    and && (inner), over string values."""

    def term(text: str) -> bool:
        m = re.fullmatch(r"\s*([\w.-]+) (==|!=) '([^']*)'\s*", text)
        assert m, f"not a comparison: {text!r}"
        return (values[m[1]] == m[3]) is (m[2] == "==")

    body = expression.removeprefix("${{").removesuffix("}}")
    return any(all(term(t) for t in alt.split("&&")) for alt in body.split("||"))


@pytest.mark.parametrize(
    ("outcome", "hit", "cold"),
    [
        ("success", "true", False),
        ("success", "false", True),
        ("success", "", True),
        ("failure", "", True),
        ("failure", "true", True),
        ("skipped", "", True),
    ],
)
def test_only_a_successful_exact_lookup_is_warm(outcome, hit, cold):
    """A failed lookup is cold and leaves the probe job green, so the caller's legs still run."""
    probe = yaml.safe_load(BLOCK.read_text(encoding="utf-8"))["jobs"]["probe"]
    steps = {s.get("id", s.get("name")): s for s in probe["steps"]}
    assert steps["lookup"]["continue-on-error"] is True
    assert [n for n, s in steps.items() if s.get("continue-on-error")] == ["lookup"], "the trust check stays fatal"
    values = {"steps.lookup.outcome": outcome, "steps.lookup.outputs.cache-hit": hit}
    assert evaluate(probe["outputs"]["cold"], values) is cold


def doc_example() -> dict:
    (block,) = re.findall(
        r"```yaml\n(# \.github/workflows/warm-cache\.yml in the caller\n.*?)```", DOC.read_text(encoding="utf-8"), re.DOTALL
    )
    return yaml.safe_load(block)


def test_the_documented_push_filter_admits_every_probe_input():
    paths = doc_example()[True]["push"]["paths"]
    assert ".github/workflows/warm-cache.yml" in paths
    assert sorted(p for p in paths if p.startswith("**/")) == sorted(f"**/{p}" for p in warm_cache.DEFAULT_PATTERNS)


def test_the_documented_mark_needs_every_leg_to_pass():
    """With enforce: false, a lint job succeeds on a failing verdict; a test leg reports `failed`."""
    jobs = doc_example()["jobs"]
    mark = jobs["mark"]
    legs = [n for n in jobs if n not in ("probe", "mark")]
    assert sorted(mark["needs"]) == sorted(["probe", *legs])
    cond = mark["if"]
    assert cond.startswith("${{ success() && ")
    for leg in legs:
        uses = jobs[leg]["uses"]
        if "/lint.yml@" in uses:
            assert f"needs.{leg}.outputs.verdict == 'pass'" in cond, leg
        if "/test.yml@" in uses:
            assert f"needs.{leg}.outputs.failed == 'false'" in cond, leg
    values = {"needs.lint.outputs.verdict": "fail", "needs.rust.outputs.failed": "false"}
    assert evaluate(cond.replace("success() && ", ""), values) is False
