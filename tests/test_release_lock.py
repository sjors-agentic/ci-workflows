"""lint.yml's Cargo.lock check on a release PR: the Lint step's own env and ciwf.lint, run with cargo on a
synthetic workspace (docs/release-please.md#cargo-workspaces)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import gha, lint
from gha_expr import render

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lint.yml"
LINT_ENV = next(
    s for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"] if s.get("id") == "lint"
)["env"]
REPO = "owner/repo"
# A task that resolves the workspace without --locked, which rewrites a stale Cargo.lock.
UNLOCKING_TASK = ["cargo", "metadata", "--format-version", "1"]

pytestmark = pytest.mark.skipif(shutil.which("cargo") is None, reason="the check runs cargo")


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch) -> Path:
    """A root package with one member, both at 0.1.0, and their Cargo.lock."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    for crate, name, extra in (
        (tmp_path, "root", '[workspace]\nmembers = ["member"]\n'),
        (tmp_path / "member", "member", ""),
    ):
        (crate / "src").mkdir(parents=True)
        (crate / "src" / "lib.rs").write_text("", encoding="utf-8")
        (crate / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}', encoding="utf-8"
        )
    subprocess.run(["cargo", "generate-lockfile"], check=True, capture_output=True)
    return tmp_path


def bump_member(root: Path) -> str:
    """Bump the member's version and leave Cargo.lock behind; return the now stale lock."""
    manifest = root / "member" / "Cargo.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("0.1.0", "0.2.0"), encoding="utf-8")
    return (root / "Cargo.lock").read_text(encoding="utf-8")


def outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


def run_lint(
    root: Path,
    monkeypatch,
    *,
    enforce: bool = True,
    parts: str = '["lang"]',
    event: str = "pull_request",
    head_ref: str = "release-please--branches--main",
    head_repo: str = REPO,
    blocked: str = "",
) -> tuple[int, str, dict]:
    """lint.main() under the env the Lint step renders, with the repository's task as the one lint check.
    Cargo runs; `task lint` is UNLOCKING_TASK."""
    github = {
        "github.event_name": event,
        "github.repository": REPO,
        "inputs.root": ".",
        "inputs.task": "lint",
        "inputs.task-required": False,
        "inputs.enforce": enforce,
        "steps.langs.outputs.languages": '["rust"]',
        "steps.parts.outputs.parts": parts,
        "steps.guard.outputs.blocked": blocked,
    }
    if event == "pull_request":
        github |= {"github.head_ref": head_ref, "github.event.pull_request.head.repo.full_name": head_repo}
    for key, value in LINT_ENV.items():
        rendered = render(value, github)
        monkeypatch.setenv(key, str(rendered).lower() if isinstance(rendered, bool) else str(rendered or ""))
    out = root / "lint-outputs"
    out.unlink(missing_ok=True)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", os.devnull)
    monkeypatch.setattr(lint, "task_listed", lambda task, root, required=False: True)
    monkeypatch.setattr(lint.languages, "list_files", lambda root, excludes: ["Cargo.toml"])

    def run(cmd, cwd, **kw):
        return gha.run(UNLOCKING_TASK if cmd == ["task", "lint"] else cmd, cwd=cwd, **{"stdout": os.devnull, **kw})

    monkeypatch.setattr(lint, "run", run)
    monkeypatch.setattr("sys.argv", ["lint"])
    rc = lint.main()
    written = outputs(out)
    return rc, written["verdict"], json.loads(written["results"])


@pytest.mark.parametrize("enforce", [True, False])
def test_a_stale_lock_fails_the_verdict_and_the_job_only_with_enforce(workspace, monkeypatch, enforce):
    stale = bump_member(workspace)
    rc, verdict, results = run_lint(workspace, monkeypatch, enforce=enforce)
    assert (rc, verdict) == (int(enforce), "fail")
    assert results["cargo-lock"]["status"] == "fail"
    # The task ran after the check and rewrote the lock, so the check saw it as release-please left it.
    assert results["task lint"]["status"] == "pass"
    assert (workspace / "Cargo.lock").read_text(encoding="utf-8") != stale


@pytest.mark.parametrize("enforce", [True, False])
def test_with_a_v2_part_the_verdict_step_applies_enforce_to_a_stale_lock(workspace, monkeypatch, enforce):
    bump_member(workspace)
    parts = '["lang","spell"]'
    rc, verdict, results = run_lint(workspace, monkeypatch, enforce=enforce, parts=parts)
    assert (rc, verdict) == (0, "fail")
    out = workspace / "verdict-outputs"
    for key, value in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_LINT_VERDICT": verdict,
        "CIWF_LINT_RESULTS": json.dumps(results),
        "CIWF_CHECKS": json.dumps({"spell": {"status": "pass"}}),
        "CIWF_PARTS": parts,
        "CIWF_ENFORCE": str(enforce).lower(),
    }.items():
        monkeypatch.setenv(key, value)
    assert lint.final_verdict() == int(enforce)
    assert outputs(out)["verdict"] == "fail"


def test_a_current_lock_passes(workspace, monkeypatch):
    rc, verdict, results = run_lint(workspace, monkeypatch)
    assert (rc, verdict, results["cargo-lock"]["status"]) == (0, "pass", "pass")


@pytest.mark.parametrize(
    "run",
    [
        {"head_repo": "someone/fork"},
        {"head_ref": "fix/release-please--notes"},
        {"event": "merge_group"},
        {"event": "push"},
    ],
)
def test_only_a_release_pr_from_this_repository_is_checked(workspace, monkeypatch, run):
    bump_member(workspace)
    rc, verdict, results = run_lint(workspace, monkeypatch, **run)
    assert (rc, verdict, list(results)) == (0, "pass", ["task lint"])


def test_a_root_without_a_lock_is_not_checked(workspace, monkeypatch):
    (workspace / "Cargo.lock").unlink()
    rc, _, results = run_lint(workspace, monkeypatch)
    assert (rc, list(results)) == (0, ["task lint"])


def test_a_blocked_cargo_guard_runs_no_lock_check(workspace, monkeypatch):
    stale = bump_member(workspace)
    _, verdict, results = run_lint(workspace, monkeypatch, parts='["lang","spell"]', blocked="true")
    assert (verdict, list(results)) == ("error", ["cargo-target-dir"])
    assert (workspace / "Cargo.lock").read_text(encoding="utf-8") == stale
