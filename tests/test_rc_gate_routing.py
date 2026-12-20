"""rc-gate.yml's job routing (docs/rc-gate.md#jobs): each event starts the pr job, the reconcile job,
or neither. The jobs' `if:` expressions are evaluated here with a small subset of GitHub's expression
language: string literals, context paths, ==, !=, !, &&, || and startsWith."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "rc-gate.yml"
BOT = "release-bot[bot]"
REPO = "o/r"
PREFIX = "release-please--"
TOKEN = re.compile(r"\s*(?:('[^']*')|(&&|\|\||==|!=|!|\(|\)|,)|([A-Za-z_][\w.-]*))")


def _get(ctx: dict[str, Any], path: str) -> Any:
    node: Any = ctx
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


def _starts_with(s: Any, prefix: Any) -> bool:
    return isinstance(s, str) and isinstance(prefix, str) and s.lower().startswith(prefix.lower())


def _eq(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def evaluate(expr: str, ctx: dict[str, Any]) -> bool:
    out: list[str] = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        m = TOKEN.match(expr, pos)
        assert m and m.end() > pos, f"unsupported expression at {expr[pos:]!r}"
        pos = m.end()
        literal, op, name = m.groups()
        if literal is not None:
            out.append(repr(literal[1:-1]))
        elif op is not None:
            out.append({"&&": " and ", "||": " or ", "!": " not "}.get(op, op))
        elif name == "startsWith":
            out.append("_sw")
        elif name in ("true", "false"):
            out.append(name.capitalize())
        else:
            out.append(f"_get(ctx, {name!r})")
    # == and != compare strings case-insensitively, as GitHub does.
    py = "".join(out)
    py = re.sub(r"(_get\(ctx, '[^']+'\)|'[^']*')\s*(==|!=)\s*(_get\(ctx, '[^']+'\)|'[^']*')", _cmp, py)
    return bool(eval(py, {"_get": _get, "_sw": _starts_with, "_eq": _eq, "ctx": ctx}))


def _cmp(m: re.Match[str]) -> str:
    call = f"_eq({m.group(1)}, {m.group(3)})"
    return call if m.group(2) == "==" else f"(not {call})"


def jobs_started(event_name: str, event: dict[str, Any], force: bool = False) -> set[str]:
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    ctx = {
        "github": {"event_name": event_name, "event": event, "repository": REPO},
        "inputs": {"bot-login": BOT, "release-head-prefix": PREFIX, "force-reconcile": force},
    }
    return {name for name, job in wf["jobs"].items() if evaluate(job["if"], ctx)}


def pull(*, release: bool, fork: bool = False) -> dict[str, Any]:
    return {
        "pull_request": {
            "user": {"login": BOT if release else "dev"},
            "head": {
                "ref": f"{PREFIX}branches--main" if release else "feature",
                "repo": {"full_name": "fork/r" if fork else REPO},
            },
        }
    }


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_target"])
def test_a_release_pr_goes_to_reconcile(event_name):
    assert jobs_started(event_name, pull(release=True)) == {"reconcile"}


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_target"])
def test_an_ordinary_pr_goes_to_the_pr_job(event_name):
    assert jobs_started(event_name, pull(release=False)) == {"pr"}


def test_a_fork_pull_request_skips_both_jobs():
    # No secrets reach it, so the App token cannot be minted; it must skip, not fail.
    assert jobs_started("pull_request", pull(release=False, fork=True)) == set()
    assert jobs_started("pull_request", pull(release=True, fork=True)) == set()


def test_a_fork_pull_request_target_keeps_the_pr_job():
    assert jobs_started("pull_request_target", pull(release=False, fork=True)) == {"pr"}


def test_a_bot_branch_outside_the_prefix_is_an_ordinary_pr():
    event = pull(release=True)
    event["pull_request"]["head"]["ref"] = "chore/other"
    assert jobs_started("pull_request", event) == {"pr"}


@pytest.mark.parametrize("event_name", ["merge_group", "workflow_dispatch"])
def test_other_events_go_to_reconcile(event_name):
    assert jobs_started(event_name, {}) == {"reconcile"}


@pytest.mark.parametrize(
    ("run_event", "branch", "expected"),
    [
        ("push", "main", {"reconcile"}),
        ("pull_request", f"{PREFIX}branches--main", {"reconcile"}),
        ("pull_request", "feature", set()),
    ],
)
def test_workflow_run_routing(run_event, branch, expected):
    event = {"workflow_run": {"event": run_event, "head_branch": branch}}
    assert jobs_started("workflow_run", event) == expected


def test_force_reconcile_overrides_pr_routing():
    assert jobs_started("pull_request", pull(release=False), force=True) == {"reconcile"}


def test_a_forced_fork_pull_request_starts_neither_job():
    # The fork check precedes force-reconcile: the run has no secrets to mint the App token.
    assert jobs_started("pull_request", pull(release=False, fork=True), force=True) == set()
    assert jobs_started("pull_request", pull(release=True, fork=True), force=True) == set()


def test_a_forced_fork_pull_request_target_keeps_the_legacy_override():
    # pull_request_target runs with the base repository's secrets, so no fork check applies there.
    assert jobs_started("pull_request_target", pull(release=False, fork=True), force=True) == {"reconcile"}
    assert jobs_started("pull_request_target", pull(release=False, fork=True)) == {"pr"}
