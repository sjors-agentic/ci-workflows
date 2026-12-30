"""static-checks.yml's Verdict step (scripts/snippets/static-checks-verdict.sh): any enabled part that did not
succeed fails the job, and a disabled part reads `off`, never pass."""

import json
import os
import re
import shutil
import subprocess
import sys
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


def _static_checks_step(name: str) -> str:
    doc = yaml.safe_load((REPO / ".github" / "workflows" / "static-checks.yml").read_text(encoding="utf-8"))
    return _step(doc, lambda d: d["jobs"]["static-checks"]["steps"], name)["run"]


def _scan_step() -> str:
    doc = yaml.safe_load((REPO / "actions" / "secrets-scan" / "action.yml").read_text(encoding="utf-8"))
    return _step(doc, lambda d: d["runs"]["steps"], "scan")["run"]


def _bin(tmp_path: Path) -> Path:
    """The fake gitleaks, and GNU realpath as `realpath` where the system one lacks --relative-to (macOS)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gitleaks").write_text(FAKE_GITLEAKS)
    (bin_dir / "gitleaks").chmod(0o755)
    gnu = shutil.which("grealpath")
    if gnu and not (bin_dir / "realpath").exists():
        (bin_dir / "realpath").symlink_to(gnu)
    return bin_dir


def _bash(script: str, cwd: Path, env: dict[str, str]) -> None:
    p = subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stdout + p.stderr


def _scan(
    ws: Path, tmp_path: Path, event: str, pr_head: str, pr_base: str, mq_base: str, *, cleanup: bool = True
) -> tuple[dict[str, str], dict[str, str]]:
    """One job's secrets part: the worktree step, the scan step, then (unless the job died) the cleanup step.
    RUNNER_TEMP and the workspace persist between calls, as on a persistent runner."""
    seen, out = tmp_path / "seen", tmp_path / "out"
    for f in (seen, out):
        f.unlink(missing_ok=True)
    temp = tmp_path / "runner-temp"
    temp.mkdir(exist_ok=True)
    base = {
        "PATH": f"{_bin(tmp_path)}:{os.environ['PATH']}",
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "RUNNER_TEMP": str(temp),
        "HOME": str(tmp_path),
    }
    _bash(_static_checks_step("secrets-scan / PR head worktree"), ws, {**base, "CIWF_PR_HEAD": pr_head})
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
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
    _bash(_scan_step(), (ws / outputs["path"]).resolve(), env)
    if cleanup and outputs.get("dir"):
        _bash(_static_checks_step("secrets-scan / remove the PR head worktree"), ws, {**base, "CIWF_DIR": outputs["dir"]})
    return dict(line.split(" ", 1) for line in seen.read_text().splitlines()), outputs


needs_tools = pytest.mark.skipif(
    shutil.which("git") is None or not (shutil.which("grealpath") or sys.platform.startswith("linux")),
    reason="needs git and GNU realpath",
)


@needs_tools
def test_a_pull_request_scans_the_pr_head_range_and_config(history, tmp_path):
    """secrets-scan.yml checks out the PR head; static-checks checks out the merge commit and scans a
    worktree of the head, so both read base..head and the head's .gitleaks.toml, not the merge's."""
    ws, c = history
    seen, outputs = _scan(ws, tmp_path, "pull_request", c["head"], c["main"], "")
    assert seen == {"range": f"{c['main']}..HEAD", "head": c["head"], "config": "base-config"}
    worktree = Path(outputs["dir"])
    assert worktree.parent == tmp_path / "runner-temp", "outside both checkouts"
    assert not worktree.exists(), "the cleanup step removed it"
    assert _git(ws / "caller", "worktree", "list").count("\n") == 0, "and its record"


@needs_tools
@pytest.mark.parametrize("cleanup", [True, False], ids=["cleaned-up", "job-killed-before-cleanup"])
def test_two_pull_request_scans_in_one_persistent_workspace(history, tmp_path, cleanup):
    """A persistent runner keeps the workspace and the temp directory: the next PR job must scan too,
    whether or not the first one reached its cleanup step."""
    ws, c = history
    first, a = _scan(ws, tmp_path, "pull_request", c["head"], c["main"], "", cleanup=cleanup)
    second, b = _scan(ws, tmp_path, "pull_request", c["head"], c["main"], "")
    assert first == second == {"range": f"{c['main']}..HEAD", "head": c["head"], "config": "base-config"}
    assert a["dir"] != b["dir"]
    assert not Path(b["dir"]).exists()


@needs_tools
def test_a_merge_group_scans_the_queue_head_range_and_config(history, tmp_path):
    """No PR head: the part scans the checkout itself, from the queue base to HEAD, as secrets-scan.yml does."""
    ws, c = history
    seen, outputs = _scan(ws, tmp_path, "merge_group", "", "", c["main"])
    assert seen == {"range": f"{c['main']}..HEAD", "head": c["merge"], "config": "main-config"}
    assert "dir" not in outputs


# --- which steps run: a setup failure stops every part, a scan failure stops none --------------------------

_CTX = re.compile(r"steps\.([a-z-]+)\.(outcome|outputs\.([a-z-]+))|inputs\.([a-z-]+)")


def _condition(expr: str | None, state: dict) -> bool:
    """Evaluate a step `if` the way the runner does, for the forms static-checks.yml uses. No `if` is
    success(); an unknown form raises, so the simulation never guesses."""
    body = (expr or "${{ success() }}").strip()
    assert body.startswith("${{") and body.endswith("}}"), body
    body = body[3:-2]

    def ctx(m: re.Match) -> str:
        if m.group(4):
            return repr(state["inputs"][m.group(4)])
        step = state["steps"].get(m.group(1), {"outcome": "skipped", "outputs": {}})
        return repr(step["outcome"] if m.group(2) == "outcome" else step["outputs"].get(m.group(3), ""))

    py = _CTX.sub(ctx, body).replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"!(?!=)", " not ", py)
    funcs = {
        "success": lambda: not state["failed"] and not state["cancelled"],
        "always": lambda: True,
        "cancelled": lambda: state["cancelled"],
        "failure": lambda: state["failed"],
    }
    # Only the job's own `if` text reaches eval, with no builtins.
    return bool(eval(py, {"__builtins__": {}}, funcs))


def _job(fail: set[str], stop: str | None = None, **inputs: bool | str) -> tuple[dict[str, str], int, str]:
    """Run static-checks.yml's step sequence: each step whose `if` holds succeeds unless named in `fail`
    (by id or name); the Verdict step runs the real verdict script on the parts' outcomes when its own `if`
    holds, and reads `skipped` (with no verdict, status -1) when it does not. `stop` names
    the step the job is stopped in, as its timeout would: that step ends `cancelled`, and every later
    step runs only if its `if` still holds (`always()`), as on the runner."""
    doc = yaml.safe_load((REPO / ".github" / "workflows" / "static-checks.yml").read_text(encoding="utf-8"))
    state = {
        "inputs": {"supply-chain": True, "security": True, "secrets-scan": True, "package-contents": "off", **inputs},
        "steps": {},
        "failed": False,
        "cancelled": False,
    }
    ran: dict[str, str] = {}
    verdict = (-1, "")
    for s in doc["jobs"]["static-checks"]["steps"]:
        key = s.get("id") or s.get("name")
        if s.get("name") == "Verdict":
            parts = [
                {"part": p, "enabled": state["inputs"][p], "outcome": state["steps"].get(p, {}).get("outcome", "skipped")}
                for p in PARTS
            ]
            parts.append(
                {
                    "part": "package-contents",
                    "enabled": state["inputs"]["package-contents"] != "off",
                    "outcome": state["steps"].get("package-contents", {}).get("outcome", "skipped"),
                }
            )
            env = {"PATH": os.environ["PATH"], "CIWF_PARTS": json.dumps(parts), "GITHUB_STEP_SUMMARY": os.devnull}
            if _condition(s.get("if"), state):
                proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
                verdict = (proc.returncode, proc.stdout)
                ran[key] = "success" if proc.returncode == 0 else "failure"
            else:
                ran[key] = "skipped"
            continue
        outcome = "skipped"
        if _condition(s.get("if"), state):
            outcome = "failure" if key in fail else "success"
            if key == stop:
                outcome = "cancelled"
                state["cancelled"] = True
            state["failed"] |= outcome == "failure"
        outputs = {"dir": "/tmp/wt"} if key == "secrets-head" and outcome == "success" else {}
        state["steps"][key] = {"outcome": outcome, "outputs": outputs}
        ran[key] = outcome
    rc, out = verdict
    return ran, rc, out


SETUP = ["exact-head", "Check out the caller", "cache-supply-chain", "cache-security", "helper"]


def test_a_clean_job_runs_every_part_and_passes():
    ran, rc, _ = _job(set())
    assert {p: ran[p] for p in PARTS} == dict.fromkeys(PARTS, "success")
    assert rc == 0


@pytest.mark.parametrize("step", SETUP)
def test_a_setup_failure_runs_no_part(step):
    """Up to and including the ci-workflows checkout, a failure means no trusted action is in place."""
    ran, rc, out = _job({step})
    assert {p: ran[p] for p in (*PARTS, "secrets-head")} == dict.fromkeys((*PARTS, "secrets-head"), "skipped")
    assert rc == 1 and "static-checks failed: supply-chain security secrets-scan" in out


@pytest.mark.parametrize("part", PARTS)
def test_a_scan_failure_still_runs_the_other_parts(part):
    ran, rc, out = _job({part})
    assert ran[part] == "failure"
    assert all(ran[p] == "success" for p in PARTS if p != part)
    assert rc == 1 and f"static-checks failed: {part}\n" in out


@pytest.mark.parametrize("stopped_in", ["supply-chain", "security"])
def test_a_job_stopped_in_an_earlier_part_has_already_scanned_for_secrets(stopped_in):
    """The parts share one job timeout. When supply-chain or security uses it up, the job is killed
    and no later `!cancelled()` step runs: the secrets history scan must already have a result, and
    the verdict must name only the parts that never finished."""
    ran, rc, out = _job(set(), stop=stopped_in)
    assert ran[stopped_in] == "cancelled"
    assert ran["secrets-scan"] == "success"
    cleanup = "secrets-scan / remove the PR head worktree"
    # `ran` keeps step order. A cleanup step below the stopped step would still read success here, because
    # the simulation runs its always() after the stop; on the runner a killed job never reaches it.
    finished_before_stop = list(ran)[: list(ran).index(stopped_in)]
    assert cleanup in finished_before_stop and ran[cleanup] == "success", "the worktree is gone before the stop"
    assert ran["Verdict"] != "skipped", "the Verdict step's own if holds, so it runs after the stop"
    unfinished = [p for p in PARTS if p != "secrets-scan" and ran[p] != "success"]
    assert rc == 1 and f"static-checks failed: {' '.join(unfinished)}\n" in out


def test_the_worktree_is_removed_after_a_failed_secrets_scan():
    ran, _, _ = _job({"secrets-scan"})
    assert ran["secrets-scan / remove the PR head worktree"] == "success"


def test_a_failed_worktree_skips_the_secrets_scan_and_fails_it():
    ran, rc, out = _job({"secrets-head"})
    assert ran["secrets-scan"] == "skipped"
    assert rc == 1 and "static-checks failed: secrets-scan" in out


def test_package_contents_off_runs_none_of_its_steps_and_reads_off():
    ran, rc, _ = _job(set())
    assert [ran[s] for s in ("package-contents-uv", "package-contents / Install uv", "package-contents")] == ["skipped"] * 3
    assert rc == 0


@pytest.mark.parametrize("mode", ["report", "block"])
def test_package_contents_runs_after_the_other_parts_and_its_failure_fails_the_job(mode):
    ran, rc, out = _job({"package-contents"}, **{"package-contents": mode})
    assert ran["package-contents"] == "failure"
    assert all(ran[p] == "success" for p in PARTS)
    assert list(ran).index("package-contents") > list(ran).index("security")
    assert rc == 1 and "static-checks failed: package-contents\n" in out


def test_a_setup_failure_skips_package_contents_too():
    ran, rc, out = _job({"helper"}, **{"package-contents": "block"})
    assert ran["package-contents"] == "skipped"
    assert rc == 1 and "static-checks failed: supply-chain security secrets-scan package-contents\n" in out


# --- which tree the checks read ---------------------------------------------------------------------------


def _action_step(action: str, name: str) -> dict:
    doc = yaml.safe_load((REPO / "actions" / action / "action.yml").read_text(encoding="utf-8"))
    return _step(doc, lambda d: d["runs"]["steps"], name)


def _caller_path(workflow: str, action: str) -> str:
    """The `path` the workflow passes to the action, which the action's steps use as working-directory."""
    doc = yaml.safe_load((REPO / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    (job,) = doc["jobs"].values()
    (call,) = [s for s in job["steps"] if s.get("uses", "").startswith(f"./.ci-workflows/actions/{action}")]
    return call["with"]["path"]


@pytest.fixture
def workspace(tmp_path):
    """caller/ holds a Python project; ci-workflows' checkout beside it holds a Cargo.lock, a package-lock,
    a Dockerfile, Terraform and a workflow, which no check of the caller may read."""
    ws = tmp_path / "ws"
    caller, helper = ws / "caller", ws / ".ci-workflows"
    for d in (caller, helper):
        d.mkdir(parents=True)
        _git(d, "init", "-q")
    (caller / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0"\n')
    (caller / "uv.lock").write_text("version = 1\n")
    _git(caller, "add", ".")
    for name, text in {
        "Cargo.toml": '[package]\nname = "x"\n',
        "Cargo.lock": "version = 3\n",
        "package-lock.json": "{}\n",
        "Dockerfile": "FROM scratch\n",
        "main.tf": "",
        ".github/workflows/ci.yml": "on: push\n",
    }.items():
        (helper / name).parent.mkdir(parents=True, exist_ok=True)
        (helper / name).write_text(text)
    _git(helper, "add", ".")
    return ws


def _run_step(step: dict, path: str, ws: Path, tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    cwd = ws / step["working-directory"].replace("${{ inputs.path }}", path)
    out = tmp_path / "out"
    out.unlink(missing_ok=True)
    base = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_ENV": str(tmp_path / "env"),
        "GITHUB_STEP_SUMMARY": os.devnull,
        "CIWF_SCRIPTS": str(REPO / "scripts"),
        "CIWF_PYTHON": sys.executable,
    }
    _bash(step["run"], cwd, {**base, **env})
    return dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)


@pytest.mark.parametrize("workflow", ["supply-chain.yml", "static-checks.yml"])
def test_the_supply_chain_plan_reads_only_the_caller_tree(workspace, tmp_path, workflow):
    path = _caller_path(workflow, "supply-chain")
    env = {"CIWF_EVENT": "schedule", "CIWF_LANGUAGES": "auto", "CIWF_MODE": "full", "CIWF_ROOT": ".", "CIWF_SARIF": "false"}
    _run_step(_action_step("supply-chain", "plan"), path, workspace, tmp_path, env)
    plan = json.loads((tmp_path / "ciwf-supply" / "plan.json").read_text())
    assert plan["languages"] == ["python"], plan["languages"]
    targets = [t for a in plan["auditors"].values() for t in a["targets"]]
    assert targets and not [t for t in targets if ".ci-workflows" in str(t) or ".." in str(t)]


@pytest.mark.parametrize("workflow", ["security.yml", "static-checks.yml"])
def test_the_security_checks_read_only_the_caller_tree(workspace, tmp_path, workflow):
    path = _caller_path(workflow, "security")
    env = {"CIWF_LANGUAGES": "auto", "CIWF_ROOT": ".", "CIWF_USED": "actions,docker,terraform,k8s"}
    out = _run_step(_action_step("security", "langs"), path, workspace, tmp_path, env)
    assert json.loads(out["languages"]) == [], "ci-workflows' workflow, Dockerfile and Terraform are not the caller's"
