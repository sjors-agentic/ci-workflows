"""ciwf.warm_cache (warm-cache.yml): the trust check and the marker key of a cache warm-up."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from ciwf import warm_cache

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


def test_the_probe_writes_a_key_for_the_tracked_files(monkeypatch, capsys, git_repo):
    git_repo.write("Cargo.lock", "# lock\n")
    git_repo.git("add", "-A")
    code, values, _ = run(monkeypatch, capsys, git_repo.path, CIWF_MODE="probe", RUNNER_OS="Linux", RUNNER_ARCH="X64")
    assert code == 0 and values["key"].startswith("ciwf-warm-v1-Linux-X64-")


@pytest.mark.parametrize("env", [{"CIWF_BLOCK_SHA": ""}, {"GIT_DIR": "/nonexistent"}], ids=["no-block-sha", "no-git"])
def test_a_probe_that_cannot_compute_the_key_reports_no_key_so_the_legs_run(monkeypatch, capsys, git_repo, env):
    code, values, out = run(monkeypatch, capsys, git_repo.path, CIWF_MODE="probe", **env)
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
