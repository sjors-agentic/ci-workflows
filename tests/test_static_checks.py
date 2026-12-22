"""static-checks.yml's Verdict step (scripts/snippets/static-checks-verdict.sh): any enabled part that did not
succeed fails the job, and a disabled part reads `off`, never pass."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "snippets" / "static-checks-verdict.sh"
PARTS = ("supply-chain", "security", "secrets-scan")


def run(tmp_path: Path, **outcomes: str) -> tuple[int, str, str]:
    """outcomes: part (underscored) -> step outcome, or `off` for a disabled part."""
    parts = []
    for part in PARTS:
        outcome = outcomes.get(part.replace("-", "_"), "success")
        enabled = outcome != "off"
        parts.append({"part": part, "enabled": enabled, "outcome": outcome if enabled else "", "verdict": "pass"})
    summary = tmp_path / "summary"
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "CIWF_PARTS": json.dumps(parts),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    p = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout, summary.read_text()


pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")


def test_every_part_passing_passes(tmp_path):
    rc, out, summary = run(tmp_path)
    assert rc == 0, out
    assert "| supply-chain | success | pass |" in summary


@pytest.mark.parametrize("part", ["supply_chain", "security", "secrets_scan"])
@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_one_part_that_did_not_succeed_fails_the_job(tmp_path, part, outcome):
    rc, out, summary = run(tmp_path, **{part: outcome})
    assert rc == 1
    assert f"static-checks failed: {part.replace('_', '-')}" in out
    assert f"| {part.replace('_', '-')} | {outcome} |" in summary


def test_a_disabled_part_reads_off_and_does_not_fail(tmp_path):
    rc, _, summary = run(tmp_path, secrets_scan="off")
    assert rc == 0
    assert "| secrets-scan | off |" in summary


def test_an_enabled_part_with_no_outcome_fails(tmp_path):
    """A part whose step never ran reports an empty outcome: fail closed."""
    rc, _, summary = run(tmp_path, security="")
    assert rc == 1
    assert "| security | skipped |" in summary


# --- the secrets part's range and config, against secrets-scan.yml's own checkout -----------------------

REPO = Path(__file__).resolve().parent.parent
FAKE_GITLEAKS = """#!/bin/sh
# Records what it scanned, then writes an empty SARIF report.
report=""
prev=""
for a in "$@"; do
  [ "$prev" = --report-path ] && report="$a"
  case "$a" in --log-opts=*) echo "range ${a#--log-opts=}" >> "$SEEN" ;; esac
  prev="$a"
done
echo "head $(git rev-parse HEAD)" >> "$SEEN"
echo "config $(cat .gitleaks.toml)" >> "$SEEN"
printf '{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"gitleaks"}},"results":[]}]}' > "$report"
"""


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "HOME": str(cwd),
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    """base -> main (changes .gitleaks.toml) and base -> head (the PR); HEAD is the test merge commit."""
    ws = tmp_path / "ws"
    repo = ws / "caller"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, ".gitleaks.toml", "base-config", "base")
    _git(repo, "checkout", "-qb", "pr")
    head = _commit(repo, "app.txt", "change", "pr head")
    _git(repo, "checkout", "-q", "main")
    main = _commit(repo, ".gitleaks.toml", "main-config", "main moves on")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    merge = _git(repo, "rev-parse", "HEAD")
    return ws, {"head": head, "main": main, "merge": merge}


def _step(doc: dict, steps_key, name: str) -> dict:
    return next(s for s in steps_key(doc) if s.get("name") == name or s.get("id") == name)


def _worktree_step() -> str:
    doc = yaml.safe_load((REPO / ".github" / "workflows" / "static-checks.yml").read_text(encoding="utf-8"))
    return _step(doc, lambda d: d["jobs"]["static-checks"]["steps"], "secrets-scan / PR head worktree")["run"]


def _scan_step() -> str:
    doc = yaml.safe_load((REPO / "actions" / "secrets-scan" / "action.yml").read_text(encoding="utf-8"))
    return _step(doc, lambda d: d["runs"]["steps"], "scan")["run"]


def _scan(ws: Path, tmp_path: Path, event: str, pr_head: str, pr_base: str, mq_base: str) -> dict[str, str]:
    bin_dir, seen, out = tmp_path / "bin", tmp_path / "seen", tmp_path / "out"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gitleaks").write_text(FAKE_GITLEAKS)
    (bin_dir / "gitleaks").chmod(0o755)
    base = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "RUNNER_TEMP": str(tmp_path),
        "HOME": str(tmp_path),
    }
    subprocess.run(
        ["bash", "-c", _worktree_step()], cwd=ws, env={**base, "CIWF_PR_HEAD": pr_head}, check=True, capture_output=True
    )
    path = dict(line.split("=", 1) for line in out.read_text().splitlines())["path"]
    env = {
        **base,
        "SEEN": str(seen),
        "MODE": "auto",
        "EVENT": event,
        "PR_BASE": pr_base,
        "MQ_BASE": mq_base,
        "CONFIG": "",
        "BASELINE": "",
        "ENFORCE": "true",
        "SAVE_SARIF": "false",
    }
    subprocess.run(["bash", "-c", _scan_step()], cwd=ws / path, env=env, check=True, capture_output=True)
    return dict(line.split(" ", 1) for line in seen.read_text().splitlines())


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_pull_request_scans_the_pr_head_range_and_config(history, tmp_path):
    """secrets-scan.yml checks out the PR head; static-checks checks out the merge commit and scans a
    worktree of the head, so both read base..head and the head's .gitleaks.toml, not the merge's."""
    ws, c = history
    seen = _scan(ws, tmp_path, "pull_request", c["head"], c["main"], "")
    assert seen == {"range": f"{c['main']}..HEAD", "head": c["head"], "config": "base-config"}


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_merge_group_scans_the_queue_head_range_and_config(history, tmp_path):
    """No PR head: the part scans the checkout itself, merge_group.base_sha..HEAD, as secrets-scan.yml does."""
    ws, c = history
    seen = _scan(ws, tmp_path, "merge_group", "", "", c["main"])
    assert seen == {"range": f"{c['main']}..HEAD", "head": c["merge"], "config": "main-config"}


# --- trusted setup and the sibling layout, in the four workflows that run these actions -----------------

CALLERS = ("supply-chain.yml", "security.yml", "secrets-scan.yml", "static-checks.yml")


def _job_steps(name: str) -> list[dict]:
    doc = yaml.safe_load((REPO / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    (job,) = doc["jobs"].values()
    return job["steps"]


@pytest.mark.parametrize("name", CALLERS)
def test_the_caller_and_ci_workflows_are_siblings(name):
    """The checks run in caller/; this repository sits beside it, so neither tree can overlay the other."""
    steps = _job_steps(name)
    checkouts = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    caller, helper = checkouts
    assert caller["with"]["path"] == "caller"
    assert helper["id"] == "helper" and helper["with"]["path"] == ".ci-workflows"
    assert helper["with"]["ref"] == "${{ job.workflow_sha }}"
    assert not any("info/exclude" in str(s.get("run", "")) for s in steps)
    for s in steps:
        if s.get("uses", "").startswith("./.ci-workflows/actions/"):
            assert s["with"]["path"] in ("caller", "${{ steps.secrets-head.outputs.path }}"), s["name"]


@pytest.mark.parametrize("name", CALLERS)
def test_no_part_runs_without_the_trusted_checkout(name):
    """A step that loads a local action, or prepares one, needs the ci-workflows checkout to have succeeded:
    a scan failure lets later parts run, a setup failure does not."""
    steps = _job_steps(name)
    after = steps[next(i for i, s in enumerate(steps) if s.get("id") == "helper") + 1 :]
    for s in after:
        if s.get("name") == "Verdict":
            continue
        cond = s.get("if", "")
        # No `if` is success(): the step runs only when every step before it, the checkout included, did.
        assert not cond or "steps.helper.outcome == 'success'" in cond, f"{name}: {s.get('name')} runs on {cond!r}"
