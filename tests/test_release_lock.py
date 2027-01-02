"""lint.yml's Cargo.lock check on a release PR: the workflow's steps with their own `if`, env and ciwf.lint
command, in workflow order, run with cargo on a synthetic workspace (docs/release-please.md#cargo-workspaces)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import gha, lint
from gha_expr import condition, render

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lint.yml"
# The steps that check the lock or load a Taskfile, in the order the workflow runs them.
STEPS = [
    s
    for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"]
    if s.get("id") in ("cargo-lock", "clippy", "lint")
]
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
    group: str = "all",
    listing_unlocks: bool = False,
) -> tuple[int, str, dict]:
    """One matrix leg's STEPS, with the repository's task as the one lint check. Cargo runs; `task lint` is
    UNLOCKING_TASK, and with listing_unlocks so is loading the Taskfile. Every step before Lint must exit 0.
    -> the Lint step's result."""
    github = {
        "github.event_name": event,
        "github.repository": REPO,
        "inputs.root": ".",
        "inputs.task": "lint",
        "inputs.task-required": False,
        "inputs.enforce": enforce,
        "steps.langs.outputs.languages": '["rust"]',
        "steps.langs.outputs.rust": "true",
        "steps.parts.outputs.parts": parts,
        "steps.parts.outputs.v2": str(group != "all").lower(),
        "steps.guard.outputs.blocked": blocked,
        "inputs.parts": '["lang","typecheck"]' if group != "all" else parts,
        "matrix.group": group,
    }
    if event == "pull_request":
        github |= {"github.head_ref": head_ref, "github.event.pull_request.head.repo.full_name": head_repo}
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", os.devnull)
    monkeypatch.setattr(lint.languages, "list_files", lambda root, excludes: ["Cargo.toml"])

    def task_listed(task, root, required=False):
        if listing_unlocks:
            subprocess.run(UNLOCKING_TASK, cwd=root, check=True, capture_output=True)
        return True

    def run(cmd, cwd, **kw):
        return gha.run(UNLOCKING_TASK if cmd == ["task", "lint"] else cmd, cwd=cwd, **{"stdout": os.devnull, **kw})

    monkeypatch.setattr(lint, "task_listed", task_listed)
    monkeypatch.setattr(lint, "run", run)
    rc, written = 0, {}
    for step in STEPS:
        step_id = step["id"]
        out = root / f"{step_id}-outputs"
        out.unlink(missing_ok=True)
        if "if" in step and not condition(step["if"], github):
            continue
        with monkeypatch.context() as step_env:
            for key, value in step["env"].items():
                rendered = render(value, github)
                step_env.setenv(key, str(rendered).lower() if isinstance(rendered, bool) else str(rendered or ""))
            step_env.setenv("GITHUB_OUTPUT", str(out))
            # The words after `-m ciwf.lint` are the step's argv.
            step_env.setattr("sys.argv", ["lint", *step["run"].split("-m ciwf.lint")[1].split()])
            rc = lint.main()
        # Only the Lint step reports a failed check in its exit code; an earlier failure would skip it.
        assert step_id == "lint" or rc == 0, f"step {step_id} exited {rc}"
        written = outputs(out) if out.exists() else {}
        github |= {f"steps.{step_id}.outputs.{key}": value for key, value in written.items()}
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


@pytest.mark.parametrize(("group", "parts"), [("all", '["lang"]'), ("typecheck", '["typecheck"]')])
def test_a_task_listing_that_refreshes_the_lock_does_not_hide_that_it_was_stale(workspace, monkeypatch, group, parts):
    stale = bump_member(workspace)
    _, verdict, results = run_lint(workspace, monkeypatch, group=group, parts=parts, listing_unlocks=True)
    assert (verdict, results["cargo-lock"]["status"]) == ("fail", "fail")
    assert (workspace / "Cargo.lock").read_text(encoding="utf-8") != stale


def test_a_current_lock_passes(workspace, monkeypatch):
    rc, verdict, results = run_lint(workspace, monkeypatch)
    assert (rc, verdict, results["cargo-lock"]["status"]) == (0, "pass", "pass")


def test_a_current_lock_is_a_pass_when_every_selected_part_is_not_run(workspace, monkeypatch):
    parts = '["patterns"]'
    _, verdict, results = run_lint(workspace, monkeypatch, parts=parts)
    assert list(results) == ["cargo-lock"]
    out = workspace / "verdict-outputs"
    for key, value in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_LINT_VERDICT": verdict,
        "CIWF_LINT_RESULTS": json.dumps(results),
        "CIWF_CHECKS": json.dumps({"patterns": {"status": "not-run"}}),
        "CIWF_PARTS": parts,
        "CIWF_ENFORCE": "true",
    }.items():
        monkeypatch.setenv(key, value)
    assert lint.final_verdict() == 0
    assert outputs(out)["verdict"] == "pass"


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
