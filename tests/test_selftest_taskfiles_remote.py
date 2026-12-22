"""scripts/selftest_taskfiles_remote.sh on a commit that predates the remote self-test."""

import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "selftest_taskfiles_remote.sh"


def git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env).stdout.strip()


def test_a_head_without_the_self_test_script_is_skipped_with_a_notice_naming_why(tmp_path):
    # #206, #214 and #209 branched before the script existed. Their head has the Taskfiles but not the
    # script, so the base's remote check has nothing of the head's to run: it skips, loudly.
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "README").write_text("a head from before the remote self-test\n")
    git(repo, "add", "README")
    git(repo, "commit", "-q", "-m", "old head")
    old_head = git(repo, "rev-parse", "HEAD")
    shutil.copy(SCRIPT, repo / "scripts" / SCRIPT.name)
    done = subprocess.run(
        ["bash", str(repo / "scripts" / SCRIPT.name), old_head], capture_output=True, text=True, cwd=repo, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "::notice" in done.stdout and "scripts/selftest_taskfiles.sh" in done.stdout and old_head in done.stdout
    assert git(repo, "worktree", "list").count("\n") == 0  # no worktree is left behind
