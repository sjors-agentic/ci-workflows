"""ciwf.route: many keys in one job, and parity with select-runner.yml's decision (ciwf.runner)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from ciwf import route, runner
from ciwf.gha import CiwfError

REPO = "acme/widget"
MG_HEAD = f"refs/heads/gh-readonly-queue/main/pr-12-{'b' * 40}"


def ctx(**over) -> runner.Context:
    base = {
        "run_number": 7,
        "blacksmith": False,
        "owner_type": "Organization",
        "private": "false",
        "event": "pull_request",
        "actor": "octocat",
        "repository": REPO,
        "head_repo": REPO,
        "ref": "refs/pull/1/merge",
        "default_branch": "main",
        "off": "",
        "force": "",
        "run_id": "1001",
        "run_attempt": "1",
        "workflow": "ci",
        "fallback": "",
        "share_input": "",
        "share_var": "",
        "share_light_input": "",
        "share_light_var": "",
        "mg_base_ref": "refs/heads/main",
        "mg_head_ref": MG_HEAD,
        "mg_head_sha": "a" * 40,
        "token": "",
    }
    return runner.Context(**{**base, **over})


SPEC = {"select": "light", "tests-1": "heavy", "tests-2": "heavy", "docs": "hosted", "big": "hosted-heavy"}
SCENARIOS = {
    "public pr, share 50": {"share_var": "50", "share_light_var": "50"},
    "public pr, default share": {},
    "pool off": {"off": "true"},
    "force": {"force": "true", "share_var": "0"},
    "private org": {"private": "true"},
    "personal": {"owner_type": "User"},
    "fork": {"head_repo": "fork/widget"},
    "dependabot": {"actor": "dependabot[bot]"},
    "blacksmith odd": {"blacksmith": True, "run_number": 9, "share_var": "0", "share_light_var": "0"},
}


@pytest.mark.parametrize("over", SCENARIOS.values(), ids=SCENARIOS.keys())
def test_each_key_gets_what_a_select_runner_call_with_that_job_key_gets(over):
    c = ctx(**over)
    decisions, _ = route.route_all(c, SPEC)
    for key, cls in SPEC.items():
        if cls.startswith("hosted"):
            continue
        alone, _ = runner.decide(c, cls, key)
        assert decisions[key].runs_on == alone.runs_on
        assert decisions[key].reason == alone.reason


@pytest.mark.parametrize("over", SCENARIOS.values(), ids=SCENARIOS.keys())
def test_a_hosted_key_never_takes_the_pool(over):
    decisions, _ = route.route_all(ctx(**over), SPEC)
    for key in ("docs", "big"):
        assert not decisions[key].pooled
        assert isinstance(json.loads(decisions[key].runs_on), str)


def test_a_hosted_heavy_key_takes_the_heavy_fallback():
    c = ctx(blacksmith=True, run_number=9)
    decisions, _ = route.route_all(c, {"a": "hosted", "b": "hosted-heavy"})
    assert json.loads(decisions["a"].runs_on) == runner.BLACKSMITH["light"]
    assert json.loads(decisions["b"].runs_on) == runner.BLACKSMITH["heavy"]


def test_keys_spread_over_the_split_and_one_key_is_stable():
    c = ctx(share_var="50")
    spec = {f"k{i}": "heavy" for i in range(40)}
    first, _ = route.route_all(c, spec)
    again, _ = route.route_all(c, spec)
    assert {k: d.runs_on for k, d in first.items()} == {k: d.runs_on for k, d in again.items()}
    assert 5 < sum(d.pooled for d in first.values()) < 35


def test_a_merge_group_reads_the_queue_once_for_all_keys():
    calls = []

    def trust():
        calls.append(1)
        return True, "every PR in the merge group is from this repository: #12"

    c = ctx(event="merge_group", head_repo="", private="true")
    decisions, _ = route.route_all(c, {"a": "light", "b": "heavy", "c": "light"}, trust)
    assert len(calls) == 1
    assert all(d.pooled for d in decisions.values())


def test_an_untrusted_merge_group_takes_the_fallback_for_every_key():
    c = ctx(event="merge_group", head_repo="")
    decisions, _ = route.route_all(
        c, {"a": "light", "b": "heavy"}, lambda: (False, "PR #3 in the group is not from this repository")
    )
    assert not any(d.pooled for d in decisions.values())
    assert all(json.loads(d.runs_on) == "ubuntu-latest" for d in decisions.values())


def test_a_merge_group_that_stays_off_the_pool_makes_no_queue_read():
    def boom():
        raise AssertionError("no queue read")

    route.route_all(ctx(event="merge_group", off="true", head_repo=""), {"a": "light"}, boom)


def test_encode_double_encodes_each_runs_on_for_fromjson():
    decisions, _ = route.route_all(ctx(private="true"), {"a": "light", "b": "hosted"})
    doc = route.encode(decisions)
    assert json.loads(doc["routes"]["a"]) == ["self-hosted", "linux", "x64", "pool-x86-large"]
    assert json.loads(doc["routes"]["b"]) == "ubuntu-latest"
    assert doc["pooled"] == ["a"]


@pytest.mark.parametrize("raw", ["[]", "3", "{bad", '{"a": "medium"}', '{"": "light"}', '{"a": 1}'])
def test_a_bad_spec_is_an_error(raw):
    with pytest.raises(CiwfError):
        route.parse_routes(raw)


def test_an_empty_spec_routes_nothing():
    assert route.parse_routes("") == {}


@pytest.mark.parametrize("label", ["gpu", "my-runner", "ubuntu-private", "windows-2099"])
@pytest.mark.parametrize("over", [{}, {"head_repo": "fork/widget"}, {"off": "true"}], ids=["hosted key", "fork", "pool off"])
def test_a_route_that_stays_hosted_ignores_a_self_hosted_fallback(label, over):
    decisions, _ = route.route_all(ctx(fallback=label, **over), {"docs": "hosted", "big": "hosted-heavy", "lint": "light"})
    keys = ("docs", "big") if not over else ("docs", "big", "lint")
    for key in keys:
        assert json.loads(decisions[key].runs_on) == "ubuntu-latest"
        assert "is not a hosted runner label" in decisions[key].fallback_why


def test_a_hosted_fallback_input_still_wins_on_a_hosted_key():
    decisions, _ = route.route_all(ctx(fallback="ubuntu-24.04"), {"docs": "hosted"})
    assert json.loads(decisions["docs"].runs_on) == "ubuntu-24.04"


def test_the_launcher_never_imports_a_module_from_the_working_directory(tmp_path):
    """scripts/ciwf-run probes for PyYAML; a yaml.py in the caller's checkout must not run."""
    launcher = Path(__file__).resolve().parent.parent / "scripts" / "ciwf-run"
    marker = tmp_path / "imported"
    (tmp_path / "yaml.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "CIWF_ROUTES": "{}",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    proc = subprocess.run(["bash", str(launcher), "route"], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "routes=" in (tmp_path / "out").read_text(encoding="utf-8")
    assert not marker.exists()
