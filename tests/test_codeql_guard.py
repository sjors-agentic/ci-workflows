"""Run codeql.yml's guard steps as shell, for each event the guard sees."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "codeql.yml"
STEPS = {s["id"]: s["run"] for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["guard"]["steps"] if "id" in s}


def run_check(tmp_path, **env):
    out = tmp_path / "out"
    out.write_text("")
    base = {"EVENT": "schedule", "BUILD_MODE": "{}", "ACTION": "", "PRERELEASE": "", "PRIVATE": "false"}
    proc = subprocess.run(
        ["bash", "-c", STEPS["check"]],
        env={**os.environ, **base, **env, "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, dict(line.split("=", 1) for line in out.read_text().splitlines())


def run_langs(tmp_path, languages, files=()):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for name in files:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    out = tmp_path / "out2"
    out.write_text("")
    proc = subprocess.run(
        ["bash", "-c", STEPS["langs"]],
        cwd=repo,
        env={**os.environ, "LANGUAGES": languages, "GITHUB_OUTPUT": str(out)},
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, dict(line.split("=", 1) for line in out.read_text().splitlines())


@pytest.mark.parametrize(
    ("env", "ok", "skip"),
    [
        ({"EVENT": "schedule"}, True, "false"),
        ({"EVENT": "workflow_dispatch"}, True, "false"),
        ({"EVENT": "release", "ACTION": "published", "PRERELEASE": "false"}, True, "false"),
        ({"EVENT": "release", "ACTION": "published", "PRERELEASE": "true"}, True, "true"),
        ({"EVENT": "release", "ACTION": "edited", "PRERELEASE": "false"}, False, None),
        ({"EVENT": "pull_request"}, False, None),
        ({"EVENT": "merge_group"}, False, None),
        ({"EVENT": "push"}, False, None),
        ({"EVENT": "schedule", "PRIVATE": "true"}, True, "true"),
        ({"EVENT": "schedule", "PRIVATE": "true", "BUILD_MODE": '{"go":"manual"}'}, True, "true"),
        ({"EVENT": "schedule", "BUILD_MODE": '{"go":"manual"}'}, False, None),
    ],
)
def test_guard_events(tmp_path, env, ok, skip):
    proc, out = run_check(tmp_path, **env)
    assert (proc.returncode == 0) is ok, proc.stderr + proc.stdout
    if ok:
        assert out["skip"] == skip


def test_detects_languages_with_quoted_and_ts_variants(tmp_path):
    proc, out = run_langs(tmp_path, "", ["café.py", "src/a.mts", ".github/workflows/ci.yml", "main.rs"])
    assert proc.returncode == 0, proc.stderr
    assert json.loads(out["languages"]) == ["actions", "javascript-typescript", "python", "rust"]


def test_no_language_skips(tmp_path):
    proc, out = run_langs(tmp_path, "", ["README.md"])
    assert proc.returncode == 0, proc.stderr
    assert out["skip"] == "true"


def test_explicit_list_is_kept(tmp_path):
    proc, out = run_langs(tmp_path, '["rust",\n "go"]', ["README.md"])
    assert proc.returncode == 0, proc.stderr
    assert json.loads(out["languages"]) == ["rust", "go"]


def test_newline_in_a_file_name_is_no_match(tmp_path):
    proc, out = run_langs(tmp_path, "", ["notes.py\nREADME.md"])
    assert proc.returncode == 0, proc.stderr
    assert out["skip"] == "true"


def test_trailing_newline_in_a_file_name_is_no_match(tmp_path):
    proc, out = run_langs(tmp_path, "", ["notes.py\n"])
    assert proc.returncode == 0, proc.stderr
    assert out["skip"] == "true"


@pytest.mark.parametrize("bad", ["{}", "null", '"rust"', "[1]", '["go"] ["rust"]'])
def test_bad_languages_fail(tmp_path, bad):
    proc, _ = run_langs(tmp_path, bad, ["a.py"])
    assert proc.returncode != 0
