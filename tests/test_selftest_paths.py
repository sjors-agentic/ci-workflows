"""The path filters on the block self-tests (docs/README.md#self-test-path-filters).

A pull request runs a block self-test only when a file that block uses changes, or a release PR
changes CHANGELOG.md. These tests rebuild each block's file set from its workflow and keep the
`paths` lists honest, so a new import or a new fixture cannot silently drop out of its filter. The
required shards select their cases the same way, with a paths-filter filter per lane.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import setup_ci
from ciwf.globs import glob_match
from gha_expr import condition, render
from test_since import HEAD, OLD, Runs
from test_since import evaluate as evaluate_against
from test_since import run as nightly

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
MODULES = REPO / "scripts" / "ciwf"

BLOCKS = ("blocks-e", "build", "contracts", "homebrew", "hygiene", "presets", "publish", "sign")
# What a release-please PR changes: it must start every block.
RELEASE_FILES = ("CHANGELOG.md", ".release-please-manifest.json")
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
OPTIONAL_PATHS = SETUP_CI_ROOT | {".github/ci-lanes.yml", "contracts/breaking-allow.yml", "deny.toml", ".cargo/config.toml"}
SKIP_DIRS = {".git", ".venv", ".pytest_cache", "node_modules", "__pycache__", ".ruff_cache"}


@functools.cache
def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"))


def _on(name: str) -> dict:
    doc = _load(name)
    # PyYAML reads the bare key `on` as the boolean True.
    return doc["on"] if "on" in doc else doc[True]


def _paths(block: str) -> list[str]:
    return _on(f"self-test-{block}")["pull_request"]["paths"]


def _selects(patterns: list[str], changed: str) -> bool:
    """GitHub's path filter and paths-filter's `some-with-excludes`: a file is selected when a pattern matches it
    and no negated pattern (`!...`) does; an exclusion is final."""
    included = any(glob_match(p, changed) for p in patterns if not p.startswith("!"))
    return included and not any(glob_match(p[1:], changed) for p in patterns if p.startswith("!"))


def _positive(patterns: list[str]) -> list[str]:
    return [p.removeprefix("!") for p in patterns]


def _starts(block: str, changed: str) -> bool:
    return _selects(_paths(block), changed)


# A fail-safe filter starts on every path except a list of known non-inputs: `**` first, then `!` patterns. An
# unknown path must run blocks-e on the pull request, not only in its nightly run.
FAIL_SAFE_BLOCKS = {"blocks-e"}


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
# `filters` is the path filter under test, as `on` is: its patterns are not files the workflow runs.
_SKIP_KEYS = {"description", "name", "filters"}


def _module(name: str) -> str | None:
    return f"scripts/ciwf/{name}.py" if (MODULES / f"{name}.py").is_file() else None


def _tasks() -> set[str]:
    return set(yaml.safe_load((REPO / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"])


def _names_task(path: str) -> bool:
    text = (REPO / path).read_text(encoding="utf-8", errors="replace")
    return any(re.search(rf"(?<![\w-]){re.escape(r)}(?![\w-])", text) for r in _tasks() if "-" in r)


def _strings(node: object, key: str = "") -> list[tuple[str, str]]:
    """Every (key, string) of a parsed workflow, except descriptions, names and path filters."""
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


def _node_edges(node: object) -> set[str]:
    out: set[str] = set()
    for key, value in _strings(node):
        if key == "uses" and (m := _USES.match(value.split(" #")[0].strip())):
            out.add(m.group(1) if m.group(1).endswith(".yml") else m.group(1) + "/")
            continue
        if key == "run":
            value = re.sub(r"(?m)^\s*#.*$", "", value)
        _text_edges(value, out)
    return out


def _yaml_edges(path: str) -> set[str]:
    return _node_edges(yaml.safe_load((REPO / path).read_text(encoding="utf-8")))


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


def _walk(start: set[str]) -> frozenset[str]:
    """Every file reached from `start`: workflows and action files by their values, Python by its imports."""
    files = _repo_files()
    seen: set[str] = set()
    todo = sorted(start)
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


@functools.cache
def block_files(block: str) -> frozenset[str]:
    """Every workflow, action file, module, runner script, fixture and preset a block self-test reaches."""
    return _walk({f".github/workflows/self-test-{block}.yml"})


DEFAULT_PULL_REQUEST_TYPES = {"opened", "synchronize", "reopened"}


def _reports_on_every_pr(pr: dict | None) -> bool:
    """A `pull_request` trigger reports on every PR when it has no path or branch filter and its `types`
    list, if any, holds GitHub's three default activity types (extra types such as `ready_for_review`
    only add runs)."""
    if pr is None:
        return True
    if {"paths", "paths-ignore", "branches", "branches-ignore"} & set(pr):
        return False
    return "types" not in pr or DEFAULT_PULL_REQUEST_TYPES <= set(pr["types"])


@pytest.mark.parametrize(
    ("pr", "reports"),
    [
        (None, True),
        ({}, True),
        ({"types": ["opened", "synchronize", "reopened", "ready_for_review"]}, True),
        ({"types": ["opened"]}, False),
        ({"types": ["opened", "synchronize"]}, False),
        ({"paths": ["a/**"]}, False),
        ({"branches-ignore": ["x"]}, False),
    ],
)
def test_reports_on_every_pr_rule(pr: dict | None, reports: bool) -> None:
    assert _reports_on_every_pr(pr) is reports


# --- tests -----------------------------------------------------------------------------------


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_shape(block: str) -> None:
    on = _on(f"self-test-{block}")
    assert "paths" in on["pull_request"]
    assert "types" not in on["pull_request"], "the default activity types report on open, push and reopen"
    assert "paths-ignore" not in on["pull_request"]
    # No check requires a block self-test, so the merge queue does not run it; nightly and dispatch
    # run the full matrix.
    assert "merge_group" not in on
    assert "workflow_dispatch" in on
    assert len(on["schedule"]) == 1
    assert re.fullmatch(r"\d+ \d+ \* \* \*", on["schedule"][0]["cron"]), "the schedule is nightly"
    assert _starts(block, f".github/workflows/self-test-{block}.yml")
    for pattern in RELEASE_FILES:
        assert _starts(block, pattern), "a release PR must run the full matrix"


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_covers_everything_the_block_uses(block: str) -> None:
    missing = sorted(f for f in block_files(block) if not _starts(block, f))
    assert not missing, f"self-test-{block}.yml paths miss files the block uses: {missing}"


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_has_no_stale_pattern(block: str) -> None:
    files = _repo_files()
    stale = [p for p in _positive(_paths(block)) if p not in OPTIONAL_PATHS and not any(glob_match(p, f) for f in files)]
    assert not stale, f"patterns in self-test-{block}.yml match no file: {stale}"
    if block in FAIL_SAFE_BLOCKS:
        assert _paths(block)[0] == "**"
    else:
        assert "**" not in _paths(block)


def test_required_check_reports_on_every_pr() -> None:
    """`self-test` is the required, strict check: its workflow has no filter and the job always runs."""
    doc = _load("self-test")
    pr = _on("self-test")["pull_request"]
    assert _reports_on_every_pr(pr)
    job = doc["jobs"]["self-test"]
    assert job["if"] == "${{ always() }}"
    assert job.get("name", "self-test") == "self-test", "the required context is the job name"
    assert not [n for n in job["needs"] if n.startswith("self-test-")], "the gate must not wait on a filtered workflow"


def test_failing_legs_run_on_dispatch_only() -> None:
    """g-rust-fail and g-timeout fail on purpose, so they run on workflow_dispatch only: skipped on a PR,
    the merge queue and any schedule. A filter on the workflow does not change that."""
    jobs = _load("self-test-blocks-e")["jobs"]
    for job in ("g-rust-fail", "g-timeout"):
        assert jobs[job]["if"] == "${{ needs.changes.outputs.test == 'true' && github.event_name == 'workflow_dispatch' }}"
    for gate in ("gate-rust-fail", "gate-timeout"):
        assert gate in jobs


@pytest.mark.parametrize("block", ["blocks-e", "build"])
def test_setup_ci_users_list_the_root_inputs(block: str) -> None:
    """These blocks run setup-ci on the repository root, which reads uv.lock and a root mise config.
    (contracts calls setup-ci with `setup: none`, so a root lockfile does not reach it.)"""
    assert "actions/setup-ci/action.yml" in block_files(block)
    assert all(_starts(block, f) for f in SETUP_CI_ROOT)
    assert "uv.lock" not in _paths("contracts")


def test_the_walk_sees_runner_scripts_and_ignores_prose() -> None:
    # The runner is a `run` step: removing it from a filter must be caught.
    assert "scripts/selftest_build.py" in block_files("build")
    assert "scripts/selftest_plan.py" in block_files("blocks-e")
    assert "scripts/preset_selftest.py" in block_files("presets")
    # plan.py imports the contracts plan's matcher and diff; plan itself is not a contracts input.
    assert "scripts/ciwf/contracts_plan.py" in block_files("blocks-e")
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
        ("scripts/ciwf/contracts_plan.py", {"blocks-e", "contracts"}),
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


def test_carry_self_test_runs_on_a_body_edit_and_on_every_file_it_uses() -> None:
    """self-test-carry.yml is not a block: it needs `edited` in its types, has no schedule (a carry needs a PR
    event) and no required check. Its filter still lists the workflows it calls, every module ci-gate-carry.yml
    embeds, ci-gate's shared snippet and the release files."""
    import embed

    pr = _on("self-test-carry")["pull_request"]
    assert "edited" in pr["types"]
    used = [
        ".github/workflows/self-test-carry.yml",
        ".github/workflows/ci-gate-carry.yml",
        ".github/workflows/ci-gate.yml",
        "scripts/snippets/ci-gate.sh",
        *(f"scripts/ciwf/{m}.py" for m in embed.closure(["carry_forward", "pr_title", "release_pr"])),
        *RELEASE_FILES,
    ]
    assert [f for f in used if not _selects(pr["paths"], f)] == []
    assert [p for p in pr["paths"] if not any(glob_match(p, f) for f in _repo_files())] == []


# --- the required shards: case selection and the gate (docs/README.md#self-test-selection) --------

SHARDS = {"self-test": "self-test", "lint": "self-test-lint", "supply": "self-test-supply", "cache": "self-test-cache"}
# Jobs that run on every event, without a lane: the repository's own lint job.
ALWAYS = {"self-test": {"lint"}}
ASSERT_SCRIPT = "scripts/selftest_assert.py"
# The assertion runners hold the expectations of every lane, so a lane's walk does not follow them.
RUNNERS = {ASSERT_SCRIPT, "scripts/selftest_blocks_e.py"}
_CASE_IF = re.compile(
    r"^\$\{\{ (?P<guard>!cancelled\(\) && )?needs\.changes\.outputs\.(?P<lane>[\w-]+) == 'true'"
    r"(?: && \(?(?P<events>github\.event_name == '\w+'(?: \|\| github\.event_name == '\w+')*)\)?)?"
    r"(?P<upstream> && !github\.event\.repository\.fork)? \}\}$"
)
_OUTPUT = "${{{{ steps.base.outputs.full == 'true' && 'true' || steps.filter.outputs.{lane} }}}}"
# The job that asks nightly-since, and the output the `macos` step gives: the hosted macOS jobs are selected by
# event, not by a path filter.
MACOS_SINCE = "macos-since"
_MACOS_OUTPUT = "${{ steps.macos.outputs.run }}"
BLOCKS_E_MACOS_LANE = "e2e-macos"


def _parse_if(cond: str) -> tuple[str, tuple[str, ...] | None, bool]:
    m = _CASE_IF.match(cond or "")
    assert m, f"not a lane condition: {cond!r}"
    events = tuple(re.findall(r"'(\w+)'", m["events"])) if m["events"] else None
    return m["lane"], events, bool(m["guard"])


def _jobs(gate: str) -> dict:
    return _load(gate)["jobs"]


def _upstream_only(gate: str) -> frozenset[str]:
    """Case jobs whose `if` skips them in a fork: they call a block that refuses forks."""
    matches = {n: _CASE_IF.match(_jobs(gate)[n].get("if", "")) for n in _cases(gate)}
    return frozenset(n for n, m in matches.items() if m and m["upstream"])


# blocks-e selects its cases the same way, but its cases keep their own conditions after the lane
# (always(), dispatch-only legs, a needed job's output), and scripts/selftest_blocks_e.py judges them.
SELECTING = [*SHARDS.values(), "self-test-blocks-e"]
_LANE_PREFIX = re.compile(r"^\$\{\{ needs\.changes\.outputs\.([\w-]+) == 'true'(?: && | \}\}$)")


def _cases(gate: str) -> dict[str, tuple[str, tuple[str, ...] | None]]:
    """Case job -> (lane, the events its `if` limits it to)."""
    if gate == "self-test-blocks-e":
        out = {}
        for name, job in _jobs(gate).items():
            if name in ("changes", MACOS_SINCE, "macos-select", gate):
                continue
            if name == "e-desktop-macos":
                out[name] = (BLOCKS_E_MACOS_LANE, None)
                continue
            if job.get("uses", "").startswith("./.github/workflows/ci-gate.yml"):
                # ci-gate judges every job in its needs against its plan, so a ci-gate case cannot need
                # changes: it runs when gate-planner, a case of its lane, succeeded.
                assert "changes" not in job["needs"] and "gate-planner" in job["needs"], name
                assert job["if"].startswith("${{ needs.gate-planner.result == 'success' && "), name
                continue
            m = _LANE_PREFIX.match(job.get("if", ""))
            assert m, f"{gate} {name}: its if must start with its lane, not {job.get('if')!r}"
            out[name] = (m[1], None)
        for name, job in _jobs(gate).items():
            if job.get("uses", "").startswith("./.github/workflows/ci-gate.yml"):
                out[name] = out["gate-planner"]
        return out
    out = {}
    for name, job in _jobs(gate).items():
        if name in {"changes", gate} | ALWAYS.get(gate, set()):
            continue
        lane, events, guard = _parse_if(job.get("if", ""))
        assert not guard, f"{gate} {name}: a case job runs on its lane alone"
        out[name] = (lane, events)
    return out


def _filter_step(gate: str) -> dict:
    (step,) = [s for s in _jobs(gate)["changes"]["steps"] if s.get("id") == "filter"]
    return step


def _filters(gate: str) -> dict[str, list[str]]:
    def flat(v: list) -> list[str]:
        return [x for i in v for x in (flat(i) if isinstance(i, list) else [i])]

    return {k: flat(v) for k, v in yaml.safe_load(_filter_step(gate)["with"]["filters"]).items()}


def _gate_steps(gate: str) -> list[dict]:
    return _jobs(gate)[gate]["steps"]


def _verdict_env(gate: str) -> dict:
    (step,) = [s for s in _gate_steps(gate) if s.get("name") == "Verdict"]
    assert step["run"] == "python3 scripts/selftest_gate.py"
    assert step["if"] == "${{ always() }}"
    return step["env"]


def _lanes(gate: str) -> list[str]:
    return sorted({lane for lane, _ in _cases(gate).values()})


def _starts_lane(gate: str, lane: str, changed: str) -> bool:
    return _selects(_filters(gate)[lane], changed)


@functools.cache
def lane_files(gate: str, lane: str) -> frozenset[str]:
    """What a lane's cases reach, the shard's own workflow, and what its gate steps run. The gate's
    assertion runner is one file for every lane, so the walk does not follow it into other lanes' fixtures."""
    jobs = _jobs(gate)
    start: set[str] = set()
    for name, (case_lane, _) in _cases(gate).items():
        if case_lane == lane:
            start |= _node_edges(jobs[name])
    files = set(_walk(start)) | {f".github/workflows/{gate}.yml"}
    for step in _gate_steps(gate):
        cond = step.get("if", "")
        if "needs.changes.outputs." in cond and f"needs.changes.outputs.{lane} ==" not in cond:
            continue
        edges = _node_edges(step)
        files |= (edges & RUNNERS) | _walk(edges - RUNNERS)
    return frozenset(files)


def _filtered_lanes(gate: str) -> list[str]:
    """The lanes a path filter selects: all but the hosted macOS lane of blocks-e."""
    return [lane for lane in _lanes(gate) if (gate, lane) != ("self-test-blocks-e", BLOCKS_E_MACOS_LANE)]


SHARD_LANES = [(gate, lane) for gate in SELECTING for lane in _filtered_lanes(gate)]


@pytest.mark.parametrize("gate", SHARDS.values())
def test_shard_runs_on_every_event_and_has_a_gate(gate: str) -> None:
    """Each shard is a required check, so it has no path filter and reports on every pull request, in the
    merge queue, nightly and on dispatch; its gate job is named like the workflow."""
    on = _on(gate)
    pr = on["pull_request"]
    assert _reports_on_every_pr(pr)
    assert "merge_group" in on
    assert "workflow_dispatch" in on
    assert len(on["schedule"]) == 1
    assert re.fullmatch(r"\d+ \d+ \* \* \*", on["schedule"][0]["cron"]), "the full run is nightly"
    job = _jobs(gate)[gate]
    assert job["if"] == "${{ always() }}"
    assert job.get("name", gate) == gate, "the required context is the job name"


@pytest.mark.parametrize("gate", SHARDS.values())
def test_the_gate_needs_every_job_directly(gate: str) -> None:
    """The verdict judges each job's own result, so no job may reach the gate only through another."""
    jobs = _jobs(gate)
    assert sorted(jobs[gate]["needs"]) == sorted(set(jobs) - {gate})


@pytest.mark.parametrize("gate", SELECTING)
def test_every_case_needs_changes_and_names_a_filtered_lane(gate: str) -> None:
    jobs = _jobs(gate)
    filtered = _filtered_lanes(gate)
    for name, (lane, _) in _cases(gate).items():
        if lane not in filtered:
            continue
        needs = jobs[name]["needs"]
        if jobs[name].get("uses", "").startswith("./.github/workflows/ci-gate.yml"):
            continue
        assert "changes" in ([needs] if isinstance(needs, str) else needs), f"{name} reads needs.changes"
    assert sorted(_filters(gate)) == sorted([*filtered, "shared"])
    changes = jobs["changes"]
    assert "needs" not in changes and "if" not in changes
    assert changes["outputs"] == {lane: _OUTPUT.format(lane=lane) for lane in filtered}
    step = _filter_step(gate)
    assert step["with"]["token"] == "", "without a token paths-filter diffs with git and calls no API"
    assert step["if"] == "${{ steps.base.outputs.full != 'true' }}"


@pytest.mark.parametrize("gate", SHARDS.values())
def test_the_verdict_knows_every_case(gate: str) -> None:
    env = _verdict_env(gate)
    cases = _cases(gate)
    assert json.loads(env["LANE_OF"]) == {n: lane for n, (lane, _) in cases.items()}
    assert json.loads(env.get("ONLY_ON", "{}")) == {n: list(ev) for n, (_, ev) in cases.items() if ev}
    assert set(json.loads(env.get("UPSTREAM_ONLY", "[]"))) == _upstream_only(gate)
    assert _report_only(gate) == {n for n in cases if _jobs(gate)[n].get("runs-on") == "macos-latest"}
    assert ("FORK" in env) == bool(_upstream_only(gate))
    if "FORK" in env:
        assert env["FORK"] == "${{ github.event.repository.fork }}"
    assert env["LANES"] == "${{ toJSON(needs.changes.outputs) }}"
    assert env["NEEDS"] == "${{ toJSON(needs) }}"


@pytest.mark.parametrize("gate", SHARDS.values())
def test_each_assertion_step_runs_with_its_cases(gate: str) -> None:
    """An assertion step runs exactly when its cases do, so it never asserts a skipped case."""
    from selftest_assert import EXPECT

    cases = _cases(gate)
    asserted = set()
    for step in _gate_steps(gate):
        m = re.fullmatch(r"python3 scripts/selftest_assert\.py ([\w-]+)", step.get("run", ""))
        if not m:
            continue
        lane, events, guard = _parse_if(step["if"])
        assert guard, "an assertion step runs after a failed one too"
        for job in EXPECT[m[1]]:
            assert cases[job] == (lane, events), f"{gate}: {m[1]} asserts {job} on {lane} {events}, it runs on {cases[job]}"
            asserted.add(job)
    # These cases assert in their own job: the setup-ci legs and the direct typecheck run. config-direct is
    # asserted with the config group.
    assert set(cases) - asserted <= {"setup-ci", "setup-ci-macos", "typecheck-direct"}, set(cases) - asserted


@pytest.mark.parametrize(("gate", "lane"), SHARD_LANES)
def test_lane_filter_covers_its_cases(gate: str, lane: str) -> None:
    missing = sorted(f for f in lane_files(gate, lane) if not _starts_lane(gate, lane, f))
    assert not missing, f"{gate}.yml filter {lane} misses files its cases use: {missing}"


@pytest.mark.parametrize("gate", SELECTING)
def test_lane_filters_have_no_stale_pattern(gate: str) -> None:
    files = _repo_files()
    for lane, patterns in _filters(gate).items():
        stale = [p for p in _positive(patterns) if p not in OPTIONAL_PATHS and not any(glob_match(p, f) for f in files)]
        assert not stale, f"{gate}.yml filter {lane} matches no file: {stale}"
        assert "**" not in patterns, f"{gate}.yml filter {lane} must list its files"


# Files a lane's cases read at run time, which the walk cannot see: a path built in code, a root file
# a tool falls back to, or the checkout's ignore rules.
_TOOL_PRESETS = (
    "presets/typos/typos.toml",
    "presets/lychee/lychee.toml",
    "presets/yamllint/yamllint.yml",
    "presets/schemas/catalog.json",
)
# Cargo merges a root .cargo/config.toml into every fixture under it, such as a shared target-dir.
_CARGO = ".cargo/config.toml"
RUNTIME_INPUTS = {
    # release-please.yml reads the repository's config by default.
    ("self-test", "smoke"): {"release-please-config.json"},
    # actionlint reads the repository's config for the security fixtures.
    ("self-test", "security"): {".github/actionlint.yaml"},
    # checks.py and validate_config.py build these preset paths; Biome reads .gitignore.
    ("self-test-lint", "lint"): {*_TOOL_PRESETS, ".gitignore", _CARGO},
    ("self-test-cache", "cache"): {".gitignore", "deny.toml", _CARGO},
    # setup-ci reads the workspace's mise config and mise.lock; typecheck-direct installs from the root.
    ("self-test-lint", "typecheck-direct"): {*SETUP_CI_ROOT, _CARGO},
    ("self-test-cache", "setup-ci"): {*setup_ci.MISE_CONFIGS, "mise.lock", _CARGO},
    # supply_run.py falls back to a root deny.toml for cargo-deny; zizmor reads the repository's config.
    ("self-test-supply", "supply"): {"deny.toml", _CARGO, ".github/zizmor.yml"},
}


@pytest.mark.parametrize(("gate", "lane"), sorted(RUNTIME_INPUTS))
def test_lane_filter_lists_its_runtime_inputs(gate: str, lane: str) -> None:
    missing = sorted(f for f in RUNTIME_INPUTS[gate, lane] if not _starts_lane(gate, lane, f))
    assert not missing, f"{gate}.yml filter {lane} misses files its cases read at run time: {missing}"


@pytest.mark.parametrize("gate", SELECTING)
def test_shared_inputs_select_every_lane(gate: str) -> None:
    runner = "scripts/selftest_blocks_e.py" if gate == "self-test-blocks-e" else "scripts/selftest_gate.py"
    for changed in (f".github/workflows/{gate}.yml", runner, *RELEASE_FILES):
        assert all(_starts_lane(gate, lane, changed) for lane in _filtered_lanes(gate)), changed


# The block self-tests with a hosted macOS job: a `macos` step selects the jobs by event, and no result of
# theirs fails the gate.
BLOCK_MACOS_JOBS = {
    "sign": ["minisign-macos", "macos", "macos-download"],
    "homebrew": ["tap-test"],
}
BLOCK_LINUX_JOB = {"sign": "policy", "homebrew": "render", "blocks-e": "e-service"}
MACOS_BLOCKS = [*BLOCK_MACOS_JOBS, "blocks-e"]
# The job with the `macos` step, and the output it gives.
MACOS_SELECTOR = {
    "sign": ("changes", "macos"),
    "homebrew": ("changes", "macos"),
    "blocks-e": ("macos-select", BLOCKS_E_MACOS_LANE),
}
RELEASE_HEAD = "release-please--branches--main--components--x"
BASE_REPO, FORK_REPO = "o/r", "fork/r"


def _macos_jobs(block: str) -> list[str]:
    return ["e-desktop-macos"] if block == "blocks-e" else BLOCK_MACOS_JOBS[block]


def evaluate_since(runs: list[dict], max_age_hours: float):
    """nightly-since's answer at HEAD, given the successful scheduled runs before it."""
    return evaluate_against(Runs(runs), max_age_hours=max_age_hours)


def _select_macos(
    block: str,
    tmp_path: Path,
    event: str,
    head_ref: str,
    changed: str,
    *,
    probe: str = "success",
    head_repo: str = BASE_REPO,
) -> str:
    """The `macos` step of a block: the lane value it writes."""
    selector, _ = MACOS_SELECTOR[block]
    (step,) = [s for s in _jobs(f"self-test-{block}")[selector]["steps"] if s.get("id") == "macos"]
    out = tmp_path / "selected"
    out.unlink(missing_ok=True)
    pull_request = event == "pull_request"
    ctx = {
        "github.event_name": event,
        "github.head_ref": head_ref,
        "github.event.pull_request.head.repo.full_name": head_repo if pull_request else None,
        "github.repository": BASE_REPO,
        f"needs.{MACOS_SINCE}.result": probe,
        f"needs.{MACOS_SINCE}.outputs.changed": changed,
    }
    env = {**os.environ, **{k: str(render(v, ctx) or "") for k, v in step["env"].items()}, "GITHUB_OUTPUT": str(out)}
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True)
    return out.read_text(encoding="utf-8").strip().removeprefix("run=")


def _run_verdict(step: dict, needs: dict, ctx: dict[str, str], summary: str = os.devnull) -> subprocess.CompletedProcess[str]:
    """A gate's verdict step, its env rendered from `ctx` and NEEDS given as `needs`."""
    env = {k: str(render(v, ctx) or "") for k, v in step["env"].items() if k not in ("NEEDS", "LANES", "MACOS_LANES")}
    env["NEEDS"] = json.dumps(needs)
    if "LANES" in step["env"]:
        lanes = dict.fromkeys(_filtered_lanes("self-test-blocks-e"), "false")
        env["LANES"] = json.dumps(lanes)
        env["MACOS_LANES"] = json.dumps({BLOCKS_E_MACOS_LANE: ctx[f"needs.macos-select.outputs.{BLOCKS_E_MACOS_LANE}"]})
    env["GITHUB_STEP_SUMMARY"] = summary
    command = ["bash", "-c", step["run"]]
    return subprocess.run(command, cwd=REPO, env={**os.environ, **env}, capture_output=True, text=True, check=False)


def _block_gate_run(
    block: str, event: str, lane: str, macos: str, *, linux: str = "success", probe: str = "success", summary: str = os.devnull
) -> subprocess.CompletedProcess[str]:
    """The inline verdict of a sign or homebrew gate, with the macOS jobs ending `macos`."""
    gate = f"self-test-{block}"
    (step,) = [s for s in _gate_steps(gate) if s.get("name") == "Every selected job succeeded"]
    needs = {name: {"result": "success"} for name in _jobs(gate)[gate]["needs"]}
    needs |= {name: {"result": macos} for name in BLOCK_MACOS_JOBS[block]}
    needs[BLOCK_LINUX_JOB[block]] = {"result": linux}
    needs[MACOS_SINCE] = {"result": probe}
    return _run_verdict(step, needs, {"github.event_name": event, "needs.changes.outputs.macos": lane}, summary)


def _blocks_e_gate_run(
    event: str, lane: str, macos: str, *, linux: str = "skipped", probe: str = "success", summary: str = os.devnull
) -> subprocess.CompletedProcess[str]:
    """The blocks-e verdict script, with every case but the hosted macOS one in a lane that did not run."""
    gate = "self-test-blocks-e"
    (step,) = [s for s in _gate_steps(gate) if s.get("run") == "python3 scripts/selftest_blocks_e.py"]
    needs = {name: {"result": "skipped", "outputs": {}} for name in _jobs(gate)[gate]["needs"]}
    needs |= {name: {"result": "success"} for name in ("changes", "macos-select")}
    needs[MACOS_SINCE] = {"result": probe}
    needs["e-desktop-macos"] = {"result": macos, "outputs": {"failed": "true"}}
    needs[BLOCK_LINUX_JOB["blocks-e"]] = {"result": linux, "outputs": {}}
    ctx = {"github.event_name": event, f"needs.macos-select.outputs.{BLOCKS_E_MACOS_LANE}": lane}
    # The step's other expressions feed the lanes that did not run.
    ctx |= {"runner.temp": "/nonexistent"}
    step = {**step, "env": {k: v for k, v in step["env"].items() if k != "HEAVY_LABEL"}}
    return _run_verdict(step, needs, ctx, summary)


def _gate_run(block: str, event: str, lane: str, macos: str, **results: str) -> subprocess.CompletedProcess[str]:
    if block == "blocks-e":
        return _blocks_e_gate_run(event, lane, macos, **results)
    return _block_gate_run(block, event, lane, macos, **results)


def _gate_passes(block: str, event: str, lane: str, macos: str, **results: str) -> bool:
    return _gate_run(block, event, lane, macos, **results).returncode == 0


def _ancestors(jobs: dict, name: str) -> set[str]:
    needs = jobs[name].get("needs", [])
    direct = {needs} if isinstance(needs, str) else set(needs)
    return direct.union(*(_ancestors(jobs, n) for n in direct))


def _job_starts(jobs: dict, name: str, results: dict[str, str], ctx: dict[str, str]) -> bool:
    """Whether GitHub starts `name`. An `if` without a status function also needs every job up the needs chain
    to have succeeded."""
    cond = jobs[name].get("if")
    has_status = re.search(r"\b(always|cancelled|success|failure)\(\)", str(cond))
    if not has_status and any(results.get(a, "success") != "success" for a in _ancestors(jobs, name)):
        return False
    return condition(cond, ctx)


@pytest.mark.parametrize("block", MACOS_BLOCKS)
def test_the_macos_jobs_follow_the_selection(block: str) -> None:
    gate = f"self-test-{block}"
    jobs = _jobs(gate)
    since = jobs[MACOS_SINCE]
    assert since["uses"] == "./.github/workflows/nightly-since.yml" and "if" not in since
    assert since["with"] == {"max-age-hours": 0}, "an unchanged head never runs them again"
    selector, lane = MACOS_SELECTOR[block]
    assert jobs[selector]["needs"] == MACOS_SINCE
    assert jobs[selector]["outputs"][lane] == _MACOS_OUTPUT
    for name in _macos_jobs(block):
        for value in ("true", "false", ""):
            ctx = {f"needs.{selector}.outputs.{lane}": value, "needs.macos.result": "success"}
            assert condition(jobs[name]["if"], ctx) is (value == "true"), name
    assert sorted(jobs[gate]["needs"]) == sorted(set(jobs) - {gate}), "the gate judges every job directly"


@pytest.mark.parametrize("block", MACOS_BLOCKS)
def test_a_failed_nightly_since_check_still_runs_the_macos_jobs(block: str) -> None:
    gate = f"self-test-{block}"
    jobs = _jobs(gate)
    selector, lane = MACOS_SELECTOR[block]
    results = {MACOS_SINCE: "failure"}
    assert _job_starts(jobs, selector, results, {})
    ctx = {f"needs.{selector}.outputs.{lane}": "true", "needs.macos.result": "success"}
    for name in _macos_jobs(block):
        assert _job_starts(jobs, name, results, ctx), name
    if block == "sign":
        assert not _job_starts(jobs, "macos-download", results, ctx | {"needs.macos.result": "failure"})
    # No other case hangs on the check.
    others = set(jobs) - {gate, selector, MACOS_SINCE, *_macos_jobs(block)}
    assert not sorted(n for n in others if MACOS_SINCE in _ancestors(jobs, n))


@pytest.mark.parametrize("block", MACOS_BLOCKS)
@pytest.mark.parametrize(
    ("event", "head_ref", "head_repo", "probe", "changed", "selected"),
    [
        ("pull_request", "feat/x", BASE_REPO, "success", "true", "false"),
        ("pull_request", RELEASE_HEAD, BASE_REPO, "success", "true", "true"),
        ("pull_request", RELEASE_HEAD, FORK_REPO, "success", "true", "false"),
        ("schedule", "", "", "success", "true", "true"),
        ("schedule", "", "", "success", "false", "false"),
        ("schedule", "", "", "success", "", "true"),  # a successful check with no answer
        ("schedule", "", "", "failure", "", "true"),  # a failed check
        ("schedule", "", "", "failure", "false", "true"),  # a check that failed after it answered
        ("workflow_dispatch", "", "", "success", "true", "true"),
    ],
)
def test_the_macos_selection_and_its_verdict(
    tmp_path: Path, block: str, event: str, head_ref: str, head_repo: str, probe: str, changed: str, selected: str
) -> None:
    """The macOS jobs' results never gate, selected or not. A failed check fails the gate whatever they did."""
    lane = _select_macos(block, tmp_path, event, head_ref, changed, probe=probe, head_repo=head_repo)
    assert lane == selected
    for macos in ("success", "failure", "cancelled", "skipped"):
        assert _gate_passes(block, event, lane, macos, probe=probe) is (probe == "success"), macos


@pytest.mark.parametrize("block", BLOCK_MACOS_JOBS)
def test_a_pull_request_with_a_failed_linux_job_fails_the_gate(tmp_path: Path, block: str) -> None:
    lane = _select_macos(block, tmp_path, "pull_request", "feat/x", "true")
    assert _gate_passes(block, "pull_request", lane, "skipped")
    assert not _gate_passes(block, "pull_request", lane, "skipped", linux="failure")


# The order of 2026-12-31: hosted macOS legs only warn (docs/README.md#self-test-path-filters).
RED_MACOS_RUNS = [("pull_request", RELEASE_HEAD, "cancelled"), ("workflow_dispatch", "", "failure")]


def _assert_warns(done: subprocess.CompletedProcess[str], summary: Path, jobs: list[str], result: str) -> None:
    warnings = [line for line in done.stdout.splitlines() if line.startswith("::warning::")]
    written = summary.read_text(encoding="utf-8").splitlines()
    assert len(warnings) == len(written) == len(jobs), (done.stdout, written)
    for job in jobs:
        for lines in (warnings, written):
            assert any(f" {job}: {result} " in line for line in lines), (job, lines)


@pytest.mark.parametrize("block", MACOS_BLOCKS)
@pytest.mark.parametrize(("event", "head_ref", "macos"), RED_MACOS_RUNS)
def test_a_red_macos_job_only_warns(tmp_path: Path, block: str, event: str, head_ref: str, macos: str) -> None:
    lane = _select_macos(block, tmp_path, event, head_ref, "true")
    assert lane == "true"
    summary = tmp_path / "summary.md"
    done = _gate_run(block, event, lane, macos, summary=str(summary))
    assert done.returncode == 0, done.stdout
    _assert_warns(done, summary, _macos_jobs(block), macos)


@pytest.mark.parametrize("block", MACOS_BLOCKS)
@pytest.mark.parametrize("red", [{"probe": "failure"}, {"linux": "failure"}])
def test_a_red_macos_job_hides_no_other_failure(tmp_path: Path, block: str, red: dict[str, str]) -> None:
    lane = _select_macos(block, tmp_path, "pull_request", RELEASE_HEAD, "true")
    summary = tmp_path / "summary.md"
    done = _gate_run(block, "pull_request", lane, "cancelled", summary=str(summary), **red)
    assert done.returncode == 1, done.stdout
    _assert_warns(done, summary, _macos_jobs(block), "cancelled")


@pytest.mark.parametrize("block", MACOS_BLOCKS)
def test_a_skipped_macos_job_warns_nothing(tmp_path: Path, block: str) -> None:
    summary = tmp_path / "summary.md"
    done = _gate_run(block, "workflow_dispatch", "true", "skipped", summary=str(summary))
    assert done.returncode == 0, done.stdout
    assert "::warning::" not in done.stdout and not summary.exists()


def _cache_gate_run(tmp_path: Path, **results: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    """self-test-cache's Verdict step on a dispatch with every lane on; `results` override jobs (`_` for `-`)."""
    gate = "self-test-cache"
    (step,) = [s for s in _gate_steps(gate) if s.get("name") == "Verdict"]
    lanes = dict.fromkeys(_lanes(gate), "true")
    outcomes = _selected(gate, lanes, "workflow_dispatch") | {name.replace("_", "-"): r for name, r in results.items()}
    env = {k: str(v) for k, v in step["env"].items() if "${{" not in str(v)}
    env |= {"NEEDS": json.dumps({n: {"result": r} for n, r in outcomes.items()}), "LANES": json.dumps(lanes)}
    summary = tmp_path / "summary.md"
    env |= {"EVENT": "workflow_dispatch", "FORK": "false", "GITHUB_STEP_SUMMARY": str(summary)}
    command = ["bash", "-c", step["run"]]
    done = subprocess.run(command, cwd=REPO, env={**os.environ, **env}, capture_output=True, text=True, check=False)
    return done, summary


def test_the_blocks_e_verdict_step_runs_after_a_failed_step() -> None:
    """A failed artifact download must not skip the verdict, and with it the macOS warning."""
    (step,) = [s for s in _gate_steps("self-test-blocks-e") if s.get("run") == "python3 scripts/selftest_blocks_e.py"]
    assert step.get("if") == "${{ always() }}"


@pytest.mark.parametrize("macos", ["failure", "cancelled"])
def test_a_red_setup_ci_macos_leg_only_warns(tmp_path: Path, macos: str) -> None:
    done, summary = _cache_gate_run(tmp_path, setup_ci_macos=macos)
    assert done.returncode == 0, done.stdout
    _assert_warns(done, summary, ["setup-ci-macos"], macos)


@pytest.mark.parametrize("red", [{"changes": "failure"}, {"setup_ci": "failure"}])
def test_a_red_setup_ci_macos_leg_hides_no_other_failure(tmp_path: Path, red: dict[str, str]) -> None:
    done, summary = _cache_gate_run(tmp_path, setup_ci_macos="cancelled", **red)
    assert done.returncode == 1, done.stdout
    _assert_warns(done, summary, ["setup-ci-macos"], "cancelled")


@pytest.mark.parametrize("block", MACOS_BLOCKS)
def test_a_second_schedule_at_the_same_head_skips_the_macos_jobs(tmp_path: Path, block: str) -> None:
    """Two nightlies at one SHA: the first runs the macOS jobs, the second skips them and still passes."""
    max_age = _jobs(f"self-test-{block}")[MACOS_SINCE]["with"]["max-age-hours"]
    first = evaluate_since([nightly(1, OLD, hours_ago=200)], max_age)
    lane = _select_macos(block, tmp_path, "schedule", "", str(first.changed).lower())
    assert lane == "true" and _gate_passes(block, "schedule", lane, "success")
    # The first nightly passed, so it is the last successful one, more than a week before the second.
    second = evaluate_since([nightly(2, HEAD, hours_ago=200), nightly(1, OLD, hours_ago=400)], max_age)
    lane = _select_macos(block, tmp_path, "schedule", "", str(second.changed).lower())
    assert lane == "false" and _gate_passes(block, "schedule", lane, "skipped")


# blocks-e fails safe: a file nothing lists starts the workflow.
@pytest.mark.parametrize("changed", ["scripts/ciwf/new_module.py", "actions/new-block/action.yml", "brand-new-root-file.toml"])
def test_an_unlisted_path_starts_blocks_e(changed: str) -> None:
    assert not (REPO / changed).exists()
    assert _starts("blocks-e", changed)


@pytest.mark.parametrize(
    ("changed", "lane"),
    [("actions/e2e-cli/action.yml", "e2e"), ("actions/e2e-web/action.yml", "e2e"), ("actions/e2e-cli/README.md", "e2e")],
)
def test_a_cli_or_web_change_starts_the_e2e_lane(changed: str, lane: str) -> None:
    assert _starts("blocks-e", changed)
    assert _starts_lane("self-test-blocks-e", lane, changed)


@pytest.fixture(scope="module")
def merge_commit_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One repository with a merge-like HEAD (two commits), shared by every `changes` base-step run."""
    repo = tmp_path_factory.mktemp("merge")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for msg in ("base", "merge"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", msg], check=True)
    return repo


@pytest.mark.parametrize(
    ("head_ref", "full"),
    [("release-please--branches--main", True), ("release-please--branches--main--components--x", True), ("feat/x", False)],
)
@pytest.mark.parametrize("gate", ["self-test-blocks-e"])
def test_a_release_please_branch_runs_every_lane(
    merge_commit_repo: Path, tmp_path: Path, gate: str, head_ref: str, full: bool
) -> None:
    """A release PR checks its exact head, so its `changes` job reports every path-filtered lane true."""
    (step,) = [s for s in _jobs(gate)["changes"]["steps"] if s.get("id") == "base"]
    out = tmp_path / "out"
    env = {**os.environ, "EVENT": "pull_request", "HEAD_REF": head_ref, "GITHUB_OUTPUT": str(out)}
    subprocess.run(["bash", "-c", step["run"]], cwd=merge_commit_repo, env=env, check=True)
    assert ("full=true" in out.read_text(encoding="utf-8").splitlines()) is full


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("scripts/ciwf/pr_title.py", {"self-test": {"pr-title"}}),
        ("fixtures/secrets/gitleaks.toml", {"self-test": {"secrets", "static-checks"}}),
        ("actions/secrets-scan/action.yml", {"self-test": {"secrets", "static-checks"}}),
        (".github/workflows/security.yml", {"self-test": {"security"}}),
        ("fixtures/lint/rust/clean/Cargo.toml", {"self-test-lint": {"lint"}}),
        (".github/workflows/lint.yml", {"self-test-lint": {"lint"}, "self-test-cache": {"cache"}}),
        ("actions/setup-ci/action.yml", {"self-test-lint": {"typecheck-direct"}, "self-test-cache": {"setup-ci"}}),
        (
            "scripts/ciwf/supply_plan.py",
            {"self-test": {"static-checks"}, "self-test-supply": {"supply"}, "self-test-cache": {"cache"}},
        ),
        ("fixtures/cache/uv.lock", {"self-test-cache": {"cache"}}),
        ("scripts/ciwf/testreport.py", {}),
        ("scripts/ciwf/plan.py", {}),
        ("docs/lint.md", {}),
        ("README.md", {}),
    ],
)
def test_changed_file_selects_lanes(changed: str, expected: dict[str, set[str]]) -> None:
    got = {g: {lane for lane in _lanes(g) if _starts_lane(g, lane, changed)} for g in SHARDS.values()}
    assert {g: lanes for g, lanes in got.items() if lanes} == expected


@pytest.mark.parametrize(("gate", "lane"), [(g, lane) for g, lane in SHARD_LANES if g == "self-test-blocks-e"])
def test_blocks_e_lanes_that_run_setup_ci_list_the_root_inputs(gate: str, lane: str) -> None:
    """blocks-e runs setup-ci on the repository root, which reads its manifests and lockfiles."""
    if "actions/setup-ci/action.yml" in lane_files(gate, lane):
        assert all(_starts_lane(gate, lane, f) for f in SETUP_CI_ROOT)


def test_blocks_e_lists_every_case_for_its_checks() -> None:
    (step,) = [s for s in _gate_steps("self-test-blocks-e") if s.get("run") == "python3 scripts/selftest_blocks_e.py"]
    assert json.loads(step["env"]["LANE_OF"]) == {n: lane for n, (lane, _) in _cases("self-test-blocks-e").items()}
    assert step["env"]["LANES"] == "${{ toJSON(needs.changes.outputs) }}"
    jobs = _jobs("self-test-blocks-e")
    assert sorted(jobs["self-test-blocks-e"]["needs"]) == sorted(set(jobs) - {"self-test-blocks-e"})


def test_case_job_names_are_unique_across_shards() -> None:
    """Two shards with one job name would give a required check two meanings."""
    names = [n for gate in SHARDS.values() for n in _jobs(gate) if n != "changes"]
    assert len(names) == len(set(names)), sorted({n for n in names if names.count(n) > 1})


@pytest.mark.parametrize("gate", SHARDS.values())
def test_the_pr_cache_audit_runs_in_the_gate(gate: str) -> None:
    """The audit lists the caches written during the run; the gate waits for every job that could write one.
    self-test-cache also audits a merge group, which restores only on hosted runners (docs/caching.md)."""
    job = _jobs(gate)[gate]
    (step,) = [s for s in job["steps"] if s.get("run") == "bash scripts/selftest_pr_caches.sh"]
    events = "(github.event_name == 'pull_request' || github.event_name == 'merge_group')"
    want = events if gate == "self-test-cache" else "github.event_name == 'pull_request'"
    assert step["if"] == f"${{{{ !cancelled() && {want} }}}}"
    assert job["permissions"] == {"contents": "read", "actions": "read"}


@pytest.mark.parametrize(
    ("event", "answer", "want"),
    [
        ("pull_request", None, "base="),
        ("merge_group", "a" * 40, "base=" + "a" * 40),
        ("merge_group", "", "full=true"),
        ("merge_group", "b" * 40, "full=true"),  # the group's own head
        ("merge_group", None, "full=true"),  # the lookup fails
        ("schedule", None, "full=true"),
        ("workflow_dispatch", None, "full=true"),
    ],
)
def test_changes_diffs_pull_requests_and_merge_groups_only(tmp_path: Path, event: str, answer: str | None, want: str) -> None:
    """A pull request diffs its merge commit against the first parent; a merge group diffs from its merge base
    with the base branch, never merge_group.base_sha (the entry ahead); every other event runs every lane."""
    (step,) = [s for s in _jobs("self-test")["changes"]["steps"] if s.get("id") == "base"]
    for gate in SHARDS.values():
        assert [s for s in _jobs(gate)["changes"]["steps"] if s.get("id") == "base"] == [step]
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(tmp_path)]
    subprocess.run([*git[:-2], "init", "-q", str(tmp_path)], check=True)
    for msg in ("base", "merge"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", msg], check=True)
    parent = subprocess.run([*git, "rev-parse", "HEAD^1"], check=True, capture_output=True, text=True).stdout.strip()
    out = tmp_path / "out"
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    script = "exit 1" if answer is None else f"echo '{answer}'"
    gh.write_text(f"#!/usr/bin/env bash\n{script}\n", encoding="utf-8")
    gh.chmod(0o755)
    env = {**os.environ, "EVENT": event, "GITHUB_OUTPUT": str(out), "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}"}
    env |= {"GITHUB_REPOSITORY": "o/r", "BASE_REF": "refs/heads/main", "HEAD_SHA": "b" * 40}
    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=env, check=True)
    got = out.read_text(encoding="utf-8").strip() if out.exists() else ""
    assert got == (f"base={parent}" if want == "base=" else want)


# --- the gate verdict on synthetic results ---------------------------------------------------------

EVENTS = ("pull_request", "merge_group", "schedule", "workflow_dispatch")


def _verdict(gate: str, needs: dict[str, str], lanes: dict[str, str], event: str, *, fork: bool = False) -> list[str]:
    from selftest_gate import verdict

    env = _verdict_env(gate)
    payload = {name: {"result": result, "outputs": {}} for name, result in needs.items()}
    upstream = frozenset(json.loads(env.get("UPSTREAM_ONLY", "[]")))
    lane_of, only_on = json.loads(env["LANE_OF"]), json.loads(env.get("ONLY_ON", "{}"))
    return verdict(payload, lanes, lane_of, only_on, event, upstream, fork, _expect_fail(gate), _report_only(gate))


def _expect_fail(gate: str) -> frozenset[str]:
    return frozenset(json.loads(_verdict_env(gate).get("EXPECT_FAIL", "[]")))


def _report_only(gate: str) -> frozenset[str]:
    return frozenset(json.loads(_verdict_env(gate).get("REPORT_ONLY", "[]")))


def _selected(gate: str, lanes: dict[str, str], event: str, *, fork: bool = False) -> dict[str, str]:
    """The results of a correct run: a selected job passed, any other was skipped."""
    out = {"changes": "success", **dict.fromkeys(ALWAYS.get(gate, ()), "success")}
    upstream = _upstream_only(gate)
    for name, (lane, events) in _cases(gate).items():
        on = lanes[lane] == "true" and (events is None or event in events) and not (fork and name in upstream)
        out[name] = ("failure" if name in _expect_fail(gate) else "success") if on else "skipped"
    return out


def test_a_fork_schedule_skips_the_upstream_only_warm_cases() -> None:
    """warm-cache.yml refuses forks, so a fork's nightly skips the warm cases and the gate passes."""
    gate = "self-test-cache"
    assert _upstream_only(gate) == {"warm-probe", "warm-mark", "warm-probe-again"}
    lanes = dict.fromkeys(_lanes(gate), "true")
    fork_run = _selected(gate, lanes, "schedule", fork=True)
    assert fork_run["warm-probe"] == "skipped"
    assert _verdict(gate, fork_run, lanes, "schedule", fork=True) == []
    assert _verdict(gate, fork_run, lanes, "schedule"), "upstream, a skipped warm case fails the gate"
    assert _verdict(gate, _selected(gate, lanes, "schedule"), lanes, "schedule", fork=True), "a fork must not run them"


@pytest.mark.parametrize("gate", SHARDS.values())
@pytest.mark.parametrize("event", EVENTS)
def test_gate_passes_a_correct_selection_and_fails_any_other(gate: str, event: str) -> None:
    for chosen in _lanes(gate):
        lanes = {lane: str(lane == chosen).lower() for lane in _lanes(gate)}
        ok = _selected(gate, lanes, event)
        assert _verdict(gate, ok, lanes, event) == []
        for name, result in ok.items():
            wrong = {
                "success": ["failure", "cancelled", "skipped"],
                "failure": ["success", "cancelled", "skipped"],
                "skipped": ["success", "failure"],
            }[result]
            for bad in wrong:
                failed = bool(_verdict(gate, {**ok, name: bad}, lanes, event))
                assert failed is (name not in _report_only(gate)), f"{gate} {event} {chosen}: {name} {bad}"


@pytest.mark.parametrize("gate", SHARDS.values())
def test_gate_fails_a_broken_selection(gate: str) -> None:
    lanes = dict.fromkeys(_lanes(gate), "true")
    ok = _selected(gate, lanes, "pull_request")
    assert _verdict(gate, ok, lanes, "pull_request") == []
    for lane in _lanes(gate):
        for value in ("", "maybe"):
            assert _verdict(gate, ok, {**lanes, lane: value}, "pull_request"), f"lane {lane} {value!r} must fail"
    assert _verdict(gate, {**ok, "changes": "failure"}, lanes, "pull_request")
    assert _verdict(gate, {k: v for k, v in ok.items() if k != "changes"}, lanes, "pull_request")
    first = next(iter(_cases(gate)))
    assert _verdict(gate, {k: v for k, v in ok.items() if k != first}, lanes, "pull_request"), "a listed case left needs"
