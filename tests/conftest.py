"""Shared pytest fixtures; `scripts/` is on the path through pyproject's pytest and pyright config."""

import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch):
    """A throwaway git repository; `write(path, text)` adds files, `commit()` commits them."""
    monkeypatch.chdir(tmp_path)

    def run(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    run("init", "-q", "-b", "main")
    run("config", "user.email", "test@example.invalid")
    run("config", "user.name", "test")
    run("config", "commit.gpgsign", "false")

    class Repo:
        path = tmp_path
        git = staticmethod(run)

        @staticmethod
        def write(rel: str, text: str = "") -> None:
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")

        @staticmethod
        def commit(msg: str = "c") -> None:
            run("add", "-A")
            run("commit", "-q", "--no-verify", "-m", msg)

    return Repo
