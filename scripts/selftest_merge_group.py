"""Self-test of supply-chain's merge_group planning against real git history.

`python3 scripts/selftest_merge_group.py` builds a scratch repository from a fixture, adds a head
commit on top of a base commit, and runs the ciwf planner and verdict as supply-chain.yml does on a
merge_group event (CIWF_EVENT=merge_group, CIWF_MERGE_GROUP_BASE=<base>). Two cases:

- the head changes only README.md: the plan is a no-op and the verdict is `skipped`, exit 0;
- the head changes Cargo.lock: osv-scanner and cargo-deny run, the other auditors stay skipped.

embed.py --check keeps the embedded copies in the workflows identical to scripts/ciwf.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "fixtures" / "supply" / "rust" / "clean"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def outputs(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


def run_case(name: str, change: str) -> tuple[dict, dict, int]:
    work = Path(tempfile.mkdtemp(prefix=f"ciwf-mg-{name}-"))
    try:
        shutil.copytree(FIXTURE, work, dirs_exist_ok=True)
        git(work, "init", "-q", "-b", "main")
        git(work, "config", "user.email", "self-test@example.invalid")
        git(work, "config", "user.name", "self-test")
        (work / "README.md").write_text("fixture\n", encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-qm", "base")
        base = git(work, "rev-parse", "HEAD")
        with open(work / change, "a", encoding="utf-8") as f:
            f.write("\n")
        git(work, "commit", "-qam", "head")
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO / "scripts"),
            "CIWF_EVENT": "merge_group",
            "CIWF_MERGE_GROUP_BASE": base,
            "CIWF_REPO_PRIVATE": "false",
            "CIWF_OUT": str(work / ".ciwf-out"),
            "GITHUB_OUTPUT": str(work / ".plan-out"),
            "GITHUB_STEP_SUMMARY": str(work / ".summary"),
            "OSV_SCANNER_VERSION": "test",
            "CARGO_DENY_VERSION": "test",
            "ZIZMOR_VERSION": "test",
        }
        subprocess.run([sys.executable, "-m", "ciwf.supply_plan"], cwd=work, env=env, check=True)
        plan_out = outputs(work / ".plan-out")
        env["GITHUB_OUTPUT"] = str(work / ".verdict-out")
        rc = subprocess.run([sys.executable, "-m", "ciwf.supply_verdict"], cwd=work, env=env, check=False).returncode
        return plan_out, outputs(work / ".verdict-out"), rc
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    errors = []
    plan, verdict, rc = run_case("noop", "README.md")
    if not (verdict.get("verdict") == "skipped" and rc == 0 and verdict.get("mode") == "no-op"):
        errors.append(f"README-only merge group: verdict {verdict.get('verdict')!r} mode {verdict.get('mode')!r} rc {rc}")
    if any(plan.get(f"run-{a}") != "false" for a in ("osv-scanner", "cargo-deny", "zizmor")):
        errors.append(f"README-only merge group ran an auditor: {plan}")

    plan, verdict, _ = run_case("lockfile", "Cargo.lock")
    want = {"run-osv-scanner": "true", "run-cargo-deny": "true", "run-govulncheck": "false", "run-zizmor": "false"}
    got = {k: plan.get(k) for k in want}
    if got != want or verdict.get("mode") != "diff":
        errors.append(f"Cargo.lock merge group: plan {got} mode {verdict.get('mode')!r}, expected {want} and diff")
    results = json.loads(verdict.get("results") or "{}")
    print(json.dumps({k: (v["status"], v["reason"]) for k, v in results.items()}, indent=1))
    for e in errors:
        print(f"::error title=supply-merge-group::{e}")
    print("merge_group planning: ok" if not errors else "merge_group planning: FAIL")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
