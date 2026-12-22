"""homebrew-tap-test.yml: which tap files are checked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from ciwf import homebrew_tap
from ciwf.gha import CiwfError


def git(cwd: Path, *args: str) -> str:
    env = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *env, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose tap sits in tap/: two formulae and a cask, then one change."""
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    for rel in ("tap/Formula/a.rb", "tap/Formula/b.rb", "tap/Formula/sub/c.rb", "tap/Casks/k.rb", "tap/README.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_every_formula_by_default(repo):
    assert homebrew_tap.select("formula", "tap", "", False, "") == ["a", "b", "c"]


def test_every_cask_by_default(repo):
    assert homebrew_tap.select("cask", "tap", "", False, "") == ["k"]


def test_paths_narrow_the_files(repo):
    tap = "tap"
    assert homebrew_tap.select("formula", tap, "Formula/a.rb Formula/sub/*", False, "") == ["a", "c"]
    assert homebrew_tap.select("formula", tap, "Formula/*", False, "") == ["a", "b"]
    assert homebrew_tap.select("formula", tap, "Formula/**/c.rb", False, "") == ["c"]
    assert homebrew_tap.select("formula", tap, "Nothing/**", False, "") == []


def test_changed_only_picks_what_the_change_touched(repo):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "tap/Formula/b.rb").write_text("y\n")
    (repo / "tap/Formula/new.rb").write_text("n\n")
    (repo / "tap/Casks/k.rb").unlink()
    (repo / "tap/README.md").write_text("doc\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    tap = "tap"
    assert homebrew_tap.select("formula", tap, "", True, base) == ["b", "new"]
    assert homebrew_tap.select("cask", tap, "", True, base) == []  # deleted: nothing to audit


def test_an_exact_head_lists_only_the_pr_changes_when_the_base_moved_on(repo):
    git(repo, "checkout", "-q", "-b", "pr")
    (repo / "tap/Formula/b.rb").write_text("y\n")
    git(repo, "commit", "-qam", "pr change")
    git(repo, "checkout", "-q", "main")
    (repo / "tap/Formula/a.rb").write_text("moved\n")
    git(repo, "commit", "-qam", "base moved")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "pr")  # the PR head, not the merge commit
    assert homebrew_tap.select("formula", "tap", "", True, base) == ["b"]


def test_changed_only_without_a_base_checks_everything(repo):
    assert homebrew_tap.select("formula", "tap", "", True, "") == ["a", "b", "c"]


def test_a_bad_base_names_the_fix(repo):
    with pytest.raises(CiwfError, match="fetch-depth: 0"):
        homebrew_tap.select("formula", "tap", "", True, "0" * 40)


def test_duplicate_names_are_refused(repo):
    (repo / "tap/Formula/sub/a.rb").write_text("x\n")
    with pytest.raises(CiwfError, match="unique names"):
        homebrew_tap.select("formula", "tap", "", False, "")


def test_tap_dir_stays_inside_the_repository(repo):
    for bad in ("..", "../x", str(repo)):
        with pytest.raises(CiwfError, match="inside the repository"):
            homebrew_tap.select("formula", bad, "", False, "")


def test_bad_inputs(repo):
    with pytest.raises(CiwfError, match="kind must be"):
        homebrew_tap.select("tool", ".", "", False, "")
    with pytest.raises(CiwfError, match="not a directory"):
        homebrew_tap.select("formula", "nope", "", False, "")


def test_the_command_writes_names_and_count(repo, monkeypatch, tmp_path):
    out = tmp_path / "out"
    for k, v in {
        "CIWF_KIND": "formula",
        "CIWF_TAP_DIR": "tap",
        "CIWF_CHANGED_ONLY": "false",
        "GITHUB_OUTPUT": str(out),
    }.items():
        monkeypatch.setenv(k, v)
    assert homebrew_tap.cmd_select() == 0
    lines = out.read_text().splitlines()
    assert f"names={json.dumps(['a', 'b', 'c'])}" in lines and "count=3" in lines and "tap-dir=tap" in lines
