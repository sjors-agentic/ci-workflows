"""Self-test cases for actions/contracts (self-test-contracts.yml, docs/contracts.md#self-test).

Each case is a directory fixtures/contracts/cases/<case>/ with:

    case.json   {"description", "inputs": {composite inputs}, "copy": {dest: repo path},
                 "setup": [shell commands run in the built repository], "plan-digest": "match",
                 "expect": {...}}
    base/       the tree of the base commit
    head/       the tree of the head commit (a full tree: a file missing here is deleted)

`build` turns a case into a two-commit git repository under $RUNNER_TEMP and writes the step
outputs `dir`, `base-sha`, `head-sha` and `inputs` (case inputs, plus `plan-digest` computed by
ciwf.contracts_plan when the case asks for it). `assert` checks the composite's outputs against
`expect`:

    {"verdict": "pass|fail", "problems": [substrings], "kinds": {kind: {"status", "gates": {gate:
     status}, "rules": [rules that must fail], "allowed": [rules the allow-file must accept],
     "head_paths": [paths], "base_paths": [paths], "message": substring of some finding}}}

    python3 scripts/selftest_contracts.py list
    python3 scripts/selftest_contracts.py build <case>
    VERDICT=.. RESULTS=.. PROBLEMS=.. python3 scripts/selftest_contracts.py assert <case>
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
CASES = REPO / "fixtures" / "contracts" / "cases"
sys.path.insert(0, str(REPO / "scripts"))


def load(case: str) -> dict:
    return json.loads((CASES / case / "case.json").read_text(encoding="utf-8"))


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def place(tree: Path, dest: Path, copies: dict[str, str]) -> None:
    if tree.is_dir():
        shutil.copytree(tree, dest, dirs_exist_ok=True)
    for to, src in copies.items():
        source = REPO / src
        ignore = shutil.ignore_patterns("node_modules")
        if source.is_dir():
            shutil.copytree(source, dest / to, dirs_exist_ok=True, ignore=ignore)
        else:
            (dest / to).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest / to)


def clear(dest: Path) -> None:
    for p in dest.iterdir():
        if p.name == ".git":
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()


def build(case: str) -> dict[str, str]:
    spec = load(case)
    root = Path(os.environ.get("RUNNER_TEMP") or tempfile.mkdtemp()) / "contracts-cases" / case
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=root)
    for key, value in (("user.email", "selftest@example.invalid"), ("user.name", "selftest"), ("commit.gpgsign", "false")):
        git("config", key, value, cwd=root)
    copies = spec.get("copy", {})
    place(CASES / case / "base", root, copies)
    git("add", "-A", cwd=root)
    git("commit", "-q", "--no-verify", "-m", "base", cwd=root)
    base = git("rev-parse", "HEAD", cwd=root)
    clear(root)
    place(CASES / case / "head", root, {**copies, **spec.get("head-copy", {})})
    git("add", "-A", cwd=root)
    git("commit", "-q", "--no-verify", "--allow-empty", "-m", "head", cwd=root)
    head = git("rev-parse", "HEAD", cwd=root)
    for cmd in spec.get("setup", []):
        # stdout goes to stderr: build prints its outputs on stdout.
        subprocess.run(["bash", "-euo", "pipefail", "-c", cmd], cwd=root, check=True, stdout=sys.stderr)
    inputs = dict(spec.get("inputs", {}))
    if spec.get("plan-digest") == "match":
        from ciwf import contracts_plan

        inputs["plan-digest"] = contracts_plan.compute(base, head, str(root)).digest
    inputs = {k: v if isinstance(v, str) else json.dumps(v) for k, v in inputs.items()}
    inputs.setdefault("base-sha", base)
    if inputs["base-sha"] == "head":
        inputs["base-sha"] = head
    return {"dir": str(root), "base-sha": base, "head-sha": head, "inputs": json.dumps(inputs)}


def check(case: str, verdict: str, results: dict, problems: list[str]) -> list[str]:
    want = load(case)["expect"]
    errs = []
    if want.get("verdict") and verdict != want["verdict"]:
        errs.append(f"verdict {verdict}, expected {want['verdict']}")
    for sub in want.get("problems", []):
        if not any(sub in p for p in problems):
            errs.append(f"no problem containing {sub!r} in {problems}")
    if "problems" in want and not want["problems"] and problems:
        errs.append(f"unexpected problems {problems}")
    for kind, w in want.get("kinds", {}).items():
        got = results.get(kind)
        if got is None:
            errs.append(f"{kind}: no result (kinds that ran: {sorted(results)})")
            continue
        if w.get("status") and got["status"] != w["status"]:
            errs.append(f"{kind}: status {got['status']}, expected {w['status']}")
        for gate, status in w.get("gates", {}).items():
            if got["gates"].get(gate) != status:
                errs.append(f"{kind}: gate {gate} {got['gates'].get(gate)}, expected {status}")
        rules = {f["rule"] for f in got["findings"]}
        for rule in w.get("rules", []):
            if rule not in rules:
                errs.append(f"{kind}: no {rule} finding (found {sorted(rules)})")
        allowed = {a["rule"] for a in got["allowed"]}
        for rule in w.get("allowed", []):
            if rule not in allowed:
                errs.append(f"{kind}: {rule} not allowed (allowed {sorted(allowed)})")
        for key in ("head_paths", "base_paths"):
            for path in w.get(key, []):
                if path not in got[key]:
                    errs.append(f"{kind}: {path} not in {key} {got[key]}")
        if w.get("message") and not any(w["message"] in f["message"] or w["message"] in f["path"] for f in got["findings"]):
            errs.append(f"{kind}: no finding mentions {w['message']!r}")
    return errs


def main(argv: list[str]) -> int:
    if argv == ["list"]:
        print(json.dumps(sorted(p.name for p in CASES.iterdir() if (p / "case.json").is_file())))
        return 0
    if len(argv) != 2 or argv[0] not in ("build", "assert"):
        print(__doc__, file=sys.stderr)
        return 2
    case = argv[1]
    if argv[0] == "build":
        out = build(case)
        lines = "\n".join(f"{k}={v}" for k, v in out.items())
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write(lines + "\n")
        print(lines)
        return 0
    verdict = os.environ.get("VERDICT", "")
    results = json.loads(os.environ.get("RESULTS") or "{}")
    problems = json.loads(os.environ.get("PROBLEMS") or "[]")
    errs = check(case, verdict, results, problems)
    for e in errs:
        print(f"::error::contracts case {case}: {e}")
    if not errs:
        print(f"contracts case {case}: {load(case).get('description', '')}: as expected ({verdict})")
    return 1 if errs else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        # A broken case (missing file, bad JSON, a failing setup command) fails the self-test job.
        print(f"::error::selftest_contracts: {exc}")
        sys.exit(1)
