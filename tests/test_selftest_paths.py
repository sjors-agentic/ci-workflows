"""The path filters on the block self-tests (docs/README.md#self-test-path-filters).

A pull request runs a block self-test only when a file that block uses changes, or a release PR
changes CHANGELOG.md. These tests rebuild each block's file set from its workflow and keep the
`paths` lists honest, so a new import or a new fixture cannot silently drop out of its filter.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import setup_ci
from ciwf.globs import glob_match

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
MODULES = REPO / "scripts" / "ciwf"

BLOCKS = ("blocks-e", "build", "contracts", "homebrew", "hygiene", "presets", "publish", "sign")
# What a release-please PR changes: it must start every block.
RELEASE_FILES = ("CHANGELOG.md", ".release-please-manifest.json")
# blocks-e has no nightly run: its assert job (scripts/selftest_blocks_e.py) knows the plan outputs
# of pull_request, merge_group and workflow_dispatch only, so a schedule would fail its gate.
NO_NIGHTLY = {"blocks-e"}
# What setup-ci reads at the repository root (scripts/ciwf/setup_ci.py): a block that runs it there starts
# on any of these, present or not.
SETUP_CI_ROOT = {
    "pyproject.toml",
    "uv.lock",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
    "mise.lock",
    *setup_ci.MISE_CONFIGS,
    *(lock for _, locks in setup_ci.JS_LOCKS for lock in locks),
}
# Inputs a repository may add later: the stale-pattern check allows them.
OPTIONAL_PATHS = SETUP_CI_ROOT | {".github/ci-lanes.yml", "contracts/breaking-allow.yml"}
SKIP_DIRS = {".git", ".venv", ".pytest_cache", "node_modules", "__pycache__", ".ruff_cache"}


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"))


def _on(name: str) -> dict:
    doc = _load(name)
    # PyYAML reads the bare key `on` as the boolean True.
    return doc["on"] if "on" in doc else doc[True]


def _paths(block: str) -> list[str]:
    return _on(f"self-test-{block}")["pull_request"]["paths"]


def _starts(block: str, changed: str) -> bool:
    return any(glob_match(pattern, changed) for pattern in _paths(block))


@functools.cache
def _repo_files() -> list[str]:
    files = []
    for root, dirs, names in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        files += [(Path(root) / n).relative_to(REPO).as_posix() for n in names]
    return sorted(files)


# --- the file set a block uses ---------------------------------------------------------------
# The walk reads what runs: `uses`, `run` and other values of a workflow (a YAML comment never
# reaches it), and the imports and string constants of a Python script (a docstring or comment
# never does). Paths built from parts, such as PRESETS / "schemas", are listed in the filters by
# hand and checked by test_changed_file_starts.

_USES = re.compile(r"^\./(?:\.ci-workflows/)?(\.github/workflows/[\w.-]+\.yml|actions/[\w-]+)$")
_RUN = re.compile(r"""(?:ciwf-run|CIWF_RUN)["}]?\s+([a-z_][a-z_0-9]*)""")
_PYMOD = re.compile(r"-m ciwf\.(\w+)|\bciwf/(\w+)\.py|\bciwf\.(\w+)")
_FILE = re.compile(r"(?<![\w.-])((?:fixtures|presets|scripts|hooks|tests)/[\w./-]*[\w/-])")
_SKIP_KEYS = {"description", "name"}


def _module(name: str) -> str | None:
    return f"scripts/ciwf/{name}.py" if (MODULES / f"{name}.py").is_file() else None


def _tasks() -> set[str]:
    return set(yaml.safe_load((REPO / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"])


def _names_task(path: str) -> bool:
    text = (REPO / path).read_text(encoding="utf-8", errors="replace")
    return any(re.search(rf"(?<![\w-]){re.escape(r)}(?![\w-])", text) for r in _tasks() if "-" in r)


def _strings(node: object, key: str = "") -> list[tuple[str, str]]:
    """Every (key, string) of a parsed workflow, except descriptions and names."""
    if isinstance(node, dict):
        # `on` holds the very path filters under test.
        return [s for k, v in node.items() if k not in _SKIP_KEYS and k not in ("on", True) for s in _strings(v, str(k))]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v, key)]
    return [(key, node)] if isinstance(node, str) else []


def _text_edges(text: str, out: set[str]) -> None:
    for m in _RUN.finditer(text):
        if mod := _module(m.group(1)):
            out.update({mod, "scripts/ciwf-run"})
    for m in _PYMOD.finditer(text):
        if mod := _module(next(g for g in m.groups() if g)):
            out.add(mod)
    for m in _FILE.finditer(text):
        ref = m.group(1).rstrip(".")
        if (REPO / ref).is_file():
            out.add(ref)
        elif (REPO / ref).is_dir():
            out.add(ref + "/")
    if re.search(r"(?:^|[;&|(]\s*|\n\s*)task\s+[a-z]", text):
        out.add("Taskfile.yml")


def _yaml_edges(path: str) -> set[str]:
    out: set[str] = set()
    for key, value in _strings(yaml.safe_load((REPO / path).read_text(encoding="utf-8"))):
        if key == "uses" and (m := _USES.match(value.split(" #")[0].strip())):
            out.add(m.group(1) if m.group(1).endswith(".yml") else m.group(1) + "/")
            continue
        if key == "run":
            value = re.sub(r"(?m)^\s*#.*$", "", value)
        _text_edges(value, out)
    return out


def _py_edges(path: str) -> set[str]:
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    docstrings = {
        id(n.body[0].value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and n.body
        and isinstance(n.body[0], ast.Expr)
        and isinstance(n.body[0].value, ast.Constant)
    }
    out: set[str] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[1] for a in node.names if a.name.startswith("ciwf.")]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module:
                names = [node.module.split(".")[0]]
            elif node.level == 1 or node.module == "ciwf":
                names = [a.name for a in node.names]
            elif node.module and node.module.startswith("ciwf."):
                names = [node.module.split(".")[1]]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            _text_edges(node.value, out)
        out.update(m for n in names if (m := _module(n)))
    return out


@functools.cache
def block_files(block: str) -> frozenset[str]:
    """Every workflow, action file, module, runner script, fixture and preset a block self-test reaches."""
    files = _repo_files()
    seen: set[str] = set()
    todo = [f".github/workflows/self-test-{block}.yml"]
    while todo:
        item = todo.pop()
        if item in seen:
            continue
        seen.add(item)
        if item.endswith("/"):
            todo += [f for f in files if f.startswith(item)]
        elif (REPO / item).is_file() and item.startswith((".github/workflows/", "actions/")) and item.endswith(".yml"):
            todo += sorted(_yaml_edges(item))
        elif (REPO / item).is_file() and item.endswith(".py"):
            todo += sorted(_py_edges(item))
    found = {f for f in seen if not f.endswith("/") and (REPO / f).is_file()}
    if any(f.startswith("scripts/ciwf/") for f in found):
        found.add("scripts/ciwf/__init__.py")
    if any(_names_task(f) for f in found if f.startswith("fixtures/") and f.endswith((".yml", ".yaml", ".json", ".toml"))):
        found.add("Taskfile.yml")  # a fixture names a Taskfile task (the CEL stand-ins)
    return frozenset(found)


# --- tests -----------------------------------------------------------------------------------


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_shape(block: str) -> None:
    on = _on(f"self-test-{block}")
    assert "paths" in on["pull_request"]
    assert "types" not in on["pull_request"], "the default activity types report on open, push and reopen"
    assert "paths-ignore" not in on["pull_request"]
    # merge_group cannot carry a path filter; the full matrix runs there, nightly and on dispatch.
    assert "merge_group" in on
    assert on["merge_group"] in (None, {})
    assert "workflow_dispatch" in on
    if block in NO_NIGHTLY:
        assert "schedule" not in on
    else:
        assert len(on["schedule"]) == 1
        assert re.fullmatch(r"\d+ \d+ \* \* \*", on["schedule"][0]["cron"]), "the schedule is nightly"
    assert f".github/workflows/self-test-{block}.yml" in _paths(block)
    for pattern in RELEASE_FILES:
        assert pattern in _paths(block), "a release PR must run the full matrix"


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_covers_everything_the_block_uses(block: str) -> None:
    missing = sorted(f for f in block_files(block) if not _starts(block, f))
    assert not missing, f"self-test-{block}.yml paths miss files the block uses: {missing}"


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_has_no_stale_pattern(block: str) -> None:
    files = _repo_files()
    stale = [p for p in _paths(block) if p not in OPTIONAL_PATHS and not any(glob_match(p, f) for f in files)]
    assert not stale, f"patterns in self-test-{block}.yml match no file: {stale}"
    assert "**" not in _paths(block)


def test_required_check_reports_on_every_pr() -> None:
    """`self-test` is the required, strict check: its workflow has no filter and the job always runs."""
    doc = _load("self-test")
    pr = _on("self-test")["pull_request"]
    assert pr is None or not ({"paths", "paths-ignore", "branches", "branches-ignore", "types"} & set(pr))
    job = doc["jobs"]["self-test"]
    assert job["if"] == "${{ always() }}"
    assert job.get("name", "self-test") == "self-test", "the required context is the job name"
    assert not [n for n in job["needs"] if n.startswith("self-test-")], "the gate must not wait on a filtered workflow"


def test_failing_legs_run_on_dispatch_only() -> None:
    """g-rust-fail and g-timeout fail on purpose, so they run on workflow_dispatch only: skipped on a PR,
    the merge queue and any schedule. A filter on the workflow does not change that."""
    jobs = _load("self-test-blocks-e")["jobs"]
    for job in ("g-rust-fail", "g-timeout"):
        assert jobs[job]["if"] == "${{ github.event_name == 'workflow_dispatch' }}"
    for gate in ("gate-rust-fail", "gate-timeout"):
        assert gate in jobs


@pytest.mark.parametrize("block", ["blocks-e", "build"])
def test_setup_ci_users_list_the_root_inputs(block: str) -> None:
    """These blocks run setup-ci on the repository root, which reads uv.lock and a root mise config.
    (contracts calls setup-ci with `setup: none`, so a root lockfile does not reach it.)"""
    assert "actions/setup-ci/action.yml" in block_files(block)
    assert SETUP_CI_ROOT <= set(_paths(block))
    assert "uv.lock" not in _paths("contracts")


def test_the_walk_sees_runner_scripts_and_ignores_prose() -> None:
    # The runner is a `run` step: removing it from a filter must be caught.
    assert "scripts/selftest_build.py" in block_files("build")
    assert "scripts/selftest_plan.py" in block_files("blocks-e")
    assert "scripts/preset_selftest.py" in block_files("presets")
    # contracts_plan.py is named only in a comment of plan.py and a docstring; no block reaches it through plan.
    assert "scripts/ciwf/contracts_plan.py" not in block_files("blocks-e")
    assert "scripts/ciwf/plan.py" not in block_files("contracts")
    assert "Taskfile.yml" in block_files("contracts")


def test_pr_touching_one_block_runs_that_block_only() -> None:
    """Each block's own files start that block; they start another block only through a shared file."""
    for block in BLOCKS:
        own = {
            f".github/workflows/self-test-{block}.yml",
            *(f for f in block_files(block) if f.startswith(("fixtures/", "scripts/selftest_", "scripts/preset_selftest"))),
        }
        assert own, block
        for changed in sorted(own):
            started = {b for b in BLOCKS if _starts(b, changed)}
            used_by = {b for b in BLOCKS if changed in block_files(b)}
            assert block in started, (block, changed)
            assert started == used_by, f"{changed} starts {sorted(started)} but only {sorted(used_by)} use it"
            assert started == {block}, f"{changed} is private to {block} but starts {sorted(started)}"


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("actions/sign-macos/action.yml", {"sign"}),
        ("scripts/ciwf/sign.py", {"sign"}),
        ("scripts/ciwf/build_matrix.py", {"build"}),
        ("fixtures/publish/assets.txt", {"publish"}),
        ("actions/publish-homebrew/action.yml", {"homebrew"}),
        ("fixtures/contracts/cases/x.yml", {"contracts"}),
        ("presets/ruff/ruff.toml", {"presets"}),
        ("fixtures/e2e/web/package.json", {"blocks-e"}),
        ("scripts/ciwf/plan.py", {"blocks-e"}),
        ("scripts/ciwf/contracts_plan.py", {"contracts"}),
        ("Taskfile.yml", {"contracts"}),
        ("presets/schemas/openrpc-meta-schema.json", {"contracts", "presets"}),
        ("presets/schemas/json-schema-tools-meta-schema.json", {"contracts", "presets"}),
        ("tests/test_hooks.py", {"presets"}),
        ("scripts/ciwf/hygiene.py", {"hygiene"}),
        ("fixtures/hygiene/bad/rust/Cargo.toml", {"hygiene"}),
        ("scripts/selftest_hygiene.py", {"hygiene"}),
        ("hooks/ciwf_hooks/cli.py", {"presets"}),
        ("uv.lock", {"blocks-e", "build", "presets"}),
        ("pyproject.toml", {"blocks-e", "build", "presets"}),
        ("mise.toml", {"blocks-e", "build"}),
        ("mise.lock", {"blocks-e", "build"}),
        ("Cargo.toml", {"blocks-e", "build"}),
        ("pnpm-lock.yaml", {"blocks-e", "build"}),
        ("contracts/breaking-allow.yml", {"contracts"}),
        (".gitignore", {"presets"}),
        (".github/ci-lanes.yml", {"contracts"}),
        ("fixtures/plan/ci-lanes.yml", {"blocks-e"}),
        (".pre-commit-hooks.yaml", {"presets"}),
        ("scripts/selftest_build.py", {"build"}),
        ("scripts/ciwf/gha.py", {"blocks-e", "build", "contracts", "homebrew", "hygiene", "publish", "sign"}),
        ("scripts/ciwf/families.py", {"homebrew", "publish", "sign"}),
        ("actions/setup-ci/action.yml", {"blocks-e", "build", "contracts"}),
        ("CHANGELOG.md", set(BLOCKS)),
        (".release-please-manifest.json", set(BLOCKS)),
        ("README.md", set()),
        ("docs/lint.md", set()),
        ("fixtures/lint/rust/clean/Cargo.toml", set()),
    ],
)
def test_changed_file_starts(changed: str, expected: set[str]) -> None:
    assert {b for b in BLOCKS if _starts(b, changed)} == expected


def test_self_test_edit_starts_only_its_block() -> None:
    for block in BLOCKS:
        assert {b for b in BLOCKS if _starts(b, f".github/workflows/self-test-{block}.yml")} == {block}


def test_release_self_test_runs_on_a_release_pr() -> None:
    paths = _on("self-test-release")["pull_request"]["paths"]
    assert all(any(glob_match(p, f) for p in paths) for f in RELEASE_FILES)


# --- the area shards of self-test.yml ----------------------------------------------------------

SHARDS = {"self-test": "self-test", "lint": "self-test-lint", "supply": "self-test-supply", "cache": "self-test-cache"}


@pytest.mark.parametrize("gate", SHARDS.values())
def test_shard_runs_on_every_event_and_has_a_gate(gate: str) -> None:
    """Each area shard is a required-check candidate, so it has no path filter and reports on every pull
    request, in the merge queue, weekly and on dispatch; its gate job is named like the workflow."""
    on = _on(gate)
    pr = on["pull_request"]
    assert pr is None or not ({"paths", "paths-ignore", "branches", "branches-ignore", "types"} & set(pr))
    assert "merge_group" in on
    assert "workflow_dispatch" in on
    assert len(on["schedule"]) == 1
    job = _load(gate)["jobs"][gate]
    assert job["if"] == "${{ always() }}"
    assert job.get("name", gate) == gate, "the required context is the job name"


def _reached(jobs: dict, start: str) -> set[str]:
    seen: set[str] = set()
    todo = [start]
    while todo:
        needs = jobs[todo.pop()].get("needs", [])
        for n in [needs] if isinstance(needs, str) else needs:
            if n not in seen:
                seen.add(n)
                todo.append(n)
    return seen


@pytest.mark.parametrize("gate", SHARDS.values())
def test_every_case_job_feeds_its_shards_gate(gate: str) -> None:
    """No case may run ungated: each job of a shard is the gate or reachable from it through `needs`."""
    jobs = _load(gate)["jobs"]
    assert set(jobs) - {gate} <= _reached(jobs, gate), sorted(set(jobs) - {gate} - _reached(jobs, gate))


def test_case_job_names_are_unique_across_shards() -> None:
    """Two shards with one job name would give a required check two meanings."""
    # assert-pr-caches is the one shared job: no check requires it, each shard's gate waits for its own.
    names = [n for gate in SHARDS.values() for n in _load(gate)["jobs"] if n != "assert-pr-caches"]
    assert len(names) == len(set(names)), sorted({n for n in names if names.count(n) > 1})


# --- the gate predicate ------------------------------------------------------------------------
# A gate is only as good as its jq filter: these run each shard's real `run` script on a synthetic
# `needs` object, so a gate that stops failing on a bad result fails here.

EVENTS = ("pull_request", "merge_group", "schedule", "workflow_dispatch")
# job -> the events on which it is skipped by design (its `if` is false), per shard gate.
SKIPPED_BY_DESIGN = {
    "assert-scorecard": {"pull_request", "merge_group"},
    "assert-dep-review": {"merge_group", "schedule", "workflow_dispatch"},
    "assert-merge-group": {"pull_request", "schedule", "workflow_dispatch"},
}


def _gate_run(gate: str, needs: dict[str, str], event: str) -> int:
    job = _load(gate)["jobs"][gate]
    (step,) = job["steps"]
    payload = json.dumps({name: {"result": result, "outputs": {}} for name, result in needs.items()})
    env = {**os.environ, "NEEDS": payload, "EVENT": event}
    return subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False).returncode


@pytest.mark.skipif(shutil.which("jq") is None, reason="the gates run jq")
@pytest.mark.parametrize("gate", SHARDS.values())
@pytest.mark.parametrize("event", EVENTS)
def test_gate_passes_and_fails_on_job_results(gate: str, event: str) -> None:
    names = _load(gate)["jobs"][gate]["needs"]
    design = {n: SKIPPED_BY_DESIGN[n] for n in names if n in SKIPPED_BY_DESIGN}
    ok = {n: "skipped" if event in design.get(n, ()) else "success" for n in names}
    assert _gate_run(gate, ok, event) == 0, "every job passed or was skipped by design"
    for name in names:
        for result in ("failure", "cancelled"):
            assert _gate_run(gate, {**ok, name: result}, event) != 0, f"{gate} {event}: {name} {result} must fail"
        if event not in design.get(name, ()):
            assert _gate_run(gate, {**ok, name: "skipped"}, event) != 0, f"{gate} {event}: {name} skipped must fail"
        else:
            assert _gate_run(gate, {**ok, name: "success"}, event) == 0


@pytest.mark.parametrize("gate", SHARDS.values())
def test_the_pr_cache_audit_runs_after_every_other_job_of_its_shard(gate: str) -> None:
    """The audit lists the caches written during the run, so it must wait for every job that could write one."""
    jobs = _load(gate)["jobs"]
    audit = "assert-cache" if gate == "self-test-cache" else "assert-pr-caches"
    assert audit in jobs
    assert "scripts/selftest_pr_caches.sh" in json.dumps(jobs[audit]["steps"])
    assert set(jobs) - {gate, audit} <= _reached(jobs, audit), sorted(set(jobs) - {gate, audit} - _reached(jobs, audit))
    assert audit in _reached(jobs, gate)
