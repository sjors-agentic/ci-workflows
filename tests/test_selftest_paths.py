"""The path filters on the block self-tests (docs/README.md#self-test-path-filters).

A pull request runs a block self-test only when a file that block uses changes, or a release PR
changes CHANGELOG.md. These tests rebuild each block's file set from its workflow and keep the
`paths` lists honest, so a new import or a new fixture cannot silently drop out of its filter.
"""

from __future__ import annotations

import ast
import functools
import os
import re
from pathlib import Path

import pytest
import yaml
from ciwf.globs import glob_match

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
MODULES = REPO / "scripts" / "ciwf"

BLOCKS = ("blocks-e", "build", "contracts", "homebrew", "presets", "publish", "sign")
# What a release-please PR changes: it must start every block.
RELEASE_FILES = ("CHANGELOG.md", ".release-please-manifest.json")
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

_USES = re.compile(r"uses:\s*\./(?:\.ci-workflows/)?(\.github/workflows/[\w.-]+\.yml|actions/[\w-]+)")
_RUN = re.compile(r"""(?:ciwf-run|CIWF_RUN)["}]?\s+([a-z_][a-z_0-9]*)""")
_PYMOD = re.compile(r"-m ciwf\.(\w+)|\bciwf/(\w+)\.py|\bciwf\.(\w+)")
_DATA = re.compile(r"(?<![\w.-])((?:fixtures|presets)/[\w-]+(?:/[\w.-]+)*)")


def _module(name: str) -> str | None:
    return f"scripts/ciwf/{name}.py" if (MODULES / f"{name}.py").is_file() else None


def _py_imports(text: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[1] for a in node.names if a.name.startswith("ciwf.")]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module:
                names = [node.module.split(".")[0]]
            elif node.level == 1 or node.module == "ciwf":
                names = [a.name for a in node.names]
            elif node.module and node.module.startswith("ciwf."):
                names = [node.module.split(".")[1]]
            else:
                names = []
        else:
            continue
        found.update(m for n in names if (m := _module(n)))
    return found


def _edges(path: str) -> set[str]:
    text = (REPO / path).read_text(encoding="utf-8", errors="replace")
    out: set[str] = set()
    for m in _USES.finditer(text):
        target = m.group(1)
        out.add(target if target.endswith(".yml") else target + "/")
    for m in _RUN.finditer(text):
        if mod := _module(m.group(1)):
            out.add(mod)
            out.add("scripts/ciwf-run")
    for m in _PYMOD.finditer(text):
        if mod := _module(next(g for g in m.groups() if g)):
            out.add(mod)
    if path.endswith(".py"):
        out |= _py_imports(text)
    for m in _DATA.finditer(text):
        ref = m.group(1)
        if (REPO / ref).exists():
            out.add(ref if (REPO / ref).is_file() else ref + "/")
    return out


@functools.cache
def block_files(block: str) -> set[str]:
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
        elif item.endswith((".yml", ".yaml", ".py")) and (REPO / item).is_file():
            todo += sorted(_edges(item))
    return {f for f in seen if not f.endswith("/") and (REPO / f).is_file()}


# --- tests -----------------------------------------------------------------------------------


@pytest.mark.parametrize("block", BLOCKS)
def test_filter_shape(block: str) -> None:
    on = _on(f"self-test-{block}")
    assert "paths" in on["pull_request"]
    assert "paths-ignore" not in on["pull_request"]
    # merge_group cannot carry a path filter; the full matrix runs there, nightly and on dispatch.
    assert "merge_group" in on
    assert on["merge_group"] in (None, {})
    assert "workflow_dispatch" in on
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
    stale = [p for p in _paths(block) if not any(glob_match(p, f) for f in files)]
    assert not stale, f"patterns in self-test-{block}.yml match no file: {stale}"
    assert "**" not in _paths(block)


def test_required_check_reports_on_every_pr() -> None:
    """`self-test` is the required, strict check: its workflow has no filter and the job always runs."""
    doc = _load("self-test")
    pr = _on("self-test")["pull_request"]
    assert pr is None or not ({"paths", "paths-ignore", "branches", "branches-ignore"} & set(pr))
    job = doc["jobs"]["self-test"]
    assert job["if"] == "${{ always() }}"
    assert not [n for n in job["needs"] if n.startswith("self-test-")], "the gate must not wait on a filtered workflow"


def test_failing_legs_stay_in_blocks_e() -> None:
    """The deliberate failing legs run whenever their block runs; a filter must not hide them."""
    text = (WORKFLOWS / "self-test-blocks-e.yml").read_text(encoding="utf-8")
    assert "g-rust-fail" in text and "g-timeout" in text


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
        ("scripts/ciwf/gha.py", {"blocks-e", "build", "contracts", "homebrew", "publish", "sign"}),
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
