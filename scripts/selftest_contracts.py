"""Self-test cases for actions/contracts (self-test-contracts.yml, docs/contracts.md#self-test).

Each case is a directory fixtures/contracts/cases/<case>/ with:

    case.json   {"description", "inputs": {composite inputs}, "copy": {dest: repo path},
                 "setup": [shell commands run in the built repository], "plan-digest": "match",
                 "expect": {...}}
    base/       the tree of the base commit
    head/       the tree of the head commit (a full tree: a file missing here is deleted)

`build` turns a case into a two-commit git repository under $RUNNER_TEMP and returns `dir`,
`base-sha`, `head-sha` and `inputs` (case inputs, plus `plan-digest` computed by
ciwf.contracts_plan when the case asks for it). `check` compares the action's outputs with
`expect`:

    {"verdict": "pass|fail", "problems": [substrings], "kinds": {kind: {"status", "gates": {gate:
     status}, "rules": [rules that must fail], "allowed": [rules the allow-file must accept],
     "head_paths": [paths], "base_paths": [paths], "message": substring of some finding}}}

A job runs one group of cases (`GROUPS`): for each case `run_check` runs the step that
actions/contracts/action.yml runs, with the environment that step's `env` block builds from the case
inputs and the action's input defaults, then compares the outputs with `expect`. The composite itself
(its `with:` plumbing) is exercised by the workflow-* jobs, which call contracts.yml.

    python3 scripts/selftest_contracts.py build <case>
    python3 scripts/selftest_contracts.py run-group <group>
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CASES = REPO / "fixtures" / "contracts" / "cases"
ACTION = REPO / "actions" / "contracts" / "action.yml"
WORKFLOW = REPO / ".github" / "workflows" / "self-test-contracts.yml"
# A case belongs to the group of its name prefix; every other prefix (proto, plan, required,
# typespec) falls in "other". self-test-contracts.yml lists the same groups in its matrix.
GROUPS = ("cel", "jsonrpc", "jsonschema", "openapi", "other")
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


def all_cases() -> list[str]:
    return sorted(p.name for p in CASES.iterdir() if (p / "case.json").is_file())


def group_of(case: str) -> str:
    prefix = case.split("-", 1)[0]
    return prefix if prefix in GROUPS else "other"


def unlisted_cases() -> list[str]:
    """Cases whose group the workflow's job matrix does not list, so no job would run them."""
    import yaml

    listed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["cases"]["strategy"]["matrix"]["group"]
    return [c for c in all_cases() if group_of(c) not in listed]


def check_step() -> tuple[dict[str, str], dict[str, str], str]:
    """The composite's check step: its env block, the input defaults and the run script."""
    import yaml

    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    defaults = {name: str(spec.get("default", "")) for name, spec in action["inputs"].items()}
    step = next(s for s in action["runs"]["steps"] if s.get("id") == "run")
    return {k: str(v) for k, v in step["env"].items()}, defaults, step["run"]


def step_env(env: dict[str, str], defaults: dict[str, str], inputs: dict[str, str]) -> dict[str, str]:
    """Resolve the step's `${{ inputs.x }}` and `${{ github.action_path }}` the way the runner does. The
    queue-base step is skipped when a case gives a base-sha, so its output is empty then."""
    out = {}
    for key, value in env.items():
        if value == "${{ steps.queue-base.outputs.sha }}" and inputs.get("base-sha") not in (None, "", "auto"):
            out[key] = ""
            continue
        match = re.fullmatch(r"\$\{\{ (inputs\.([\w-]+)|github\.action_path) \}\}", value)
        if match is None:
            if "${{" in value:
                raise ValueError(f"{ACTION.name}: env {key} uses an expression this harness does not resolve: {value}")
            out[key] = value
        elif match.group(2) is None:
            out[key] = str(ACTION.parent)
        else:
            out[key] = inputs.get(match.group(2)) or defaults[match.group(2)]
    return out


def read_outputs(path: Path) -> dict[str, str]:
    """Parse a $GITHUB_OUTPUT file: `key=value` lines and `key<<DELIM` blocks. Like the Actions runner,
    reject a block without its closing delimiter and a non-empty line with no `=` or `<<`."""
    outputs: dict[str, str] = {}
    lines = path.read_text(encoding="utf-8").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if "<<" in line.split("=", 1)[0]:
            key, delim = line.split("<<", 1)
            block = []
            while i < len(lines) and lines[i] != delim:
                block.append(lines[i])
                i += 1
            if i >= len(lines):
                raise ValueError(f"output {key!r} is not closed by {delim!r}")
            i += 1
            outputs[key] = "\n".join(block)
        elif "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
        elif line:
            raise ValueError(f"malformed output line {line!r}")
    return outputs


def run_check(case: str) -> list[str]:
    """Build the case, run the action's check step on it, and return the assertion errors."""
    built = build(case)
    env, defaults, script = check_step()
    inputs = json.loads(built["inputs"])
    inputs["working-directory"] = built["dir"]
    inputs["enforce"] = "false"
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "output"
        output.touch()
        # Tools the check installs leave shims in mise's shims directory; a later case that finds a
        # shim with `command -v` would run it without a version set. A job that runs one case never
        # sees them, so drop the directory from PATH.
        path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if Path(p).parts[-2:] != ("mise", "shims"))
        proc_env = {
            **os.environ,
            "PATH": path,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_WORKSPACE": os.environ.get("GITHUB_WORKSPACE", str(REPO)),
            "RUNNER_TEMP": os.environ.get("RUNNER_TEMP", tmp),
            **step_env(env, defaults, inputs),
        }
        proc = subprocess.run(["bash", "-c", script], env=proc_env, check=False)
        if proc.returncode != 0:
            return [f"the check step exited {proc.returncode}"]
        outputs = read_outputs(output)
    return check(
        case,
        outputs.get("verdict", ""),
        json.loads(outputs.get("results") or "{}"),
        json.loads(outputs.get("problems") or "[]"),
    )


def run_group(group: str) -> int:
    if unlisted := unlisted_cases():
        print(f"::error::selftest_contracts: {WORKFLOW.name} matrix lists no group for: {', '.join(unlisted)}")
        return 1
    cases = [c for c in all_cases() if group_of(c) == group]
    if not cases:
        print(f"::error::selftest_contracts: no cases in group {group!r} (groups: {', '.join(GROUPS)})")
        return 1
    failed = []
    for case in cases:
        print(f"::group::contracts case {case}")
        try:
            errs = run_check(case)
        except Exception as exc:  # noqa: BLE001 - any error in one case, CiwfError included, fails only that case
            # A broken case (missing file, bad JSON, invalid lanes YAML, a failing setup command,
            # malformed outputs) fails only that case; the rest of the group still runs.
            errs = [f"{type(exc).__name__}: {exc}"]
        print("::endgroup::")
        for e in errs:
            print(f"::error::contracts case {case}: {e}")
        if errs:
            failed.append(case)
        else:
            print(f"contracts case {case}: {load(case).get('description', '')}: as expected")
    if failed:
        print(f"::error::contracts cases failed in group {group}: {', '.join(failed)}")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "build":
        out = build(argv[1])
        print("\n".join(f"{k}={v}" for k, v in out.items()))
        return 0
    if len(argv) == 2 and argv[0] == "run-group":
        return run_group(argv[1])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        # A broken case (missing file, bad JSON, a failing setup command) fails the self-test job.
        print(f"::error::selftest_contracts: {exc}")
        sys.exit(1)
