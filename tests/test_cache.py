"""The cache rule (docs/caching.md): the cache plan step, the save gates and the cache report."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import cache

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
SNIPPET = REPO / "scripts" / "snippets" / "cache-plan.yml"


def plan(tmp_path, **env) -> tuple[dict, str]:
    script = yaml.safe_load(SNIPPET.read_text(encoding="utf-8"))[0]["run"]
    out, genv = tmp_path / "out", tmp_path / "env"
    base = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "GITHUB_ENV": str(genv),
        "CIWF_CACHE": "true",
        "CIWF_EVENT": "pull_request",
        "CIWF_REF": "refs/pull/7/merge",
        "CIWF_DEFAULT_BRANCH": "main",
        "CIWF_RUNNER_ENVIRONMENT": "github-hosted",
        "CIWF_ROOT": ".",
    }
    subprocess.run(["bash", "-c", script], env={**base, **env}, check=True)
    values = dict(line.split("=", 1) for line in out.read_text().splitlines())
    return values, genv.read_text() if genv.exists() else ""


@pytest.mark.parametrize(
    ("event", "ref", "save"),
    [
        ("pull_request", "refs/pull/7/merge", "false"),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", "true"),
        ("push", "refs/heads/main", "true"),
        ("push", "refs/heads/feature", "false"),
        ("schedule", "refs/heads/main", "true"),
        ("workflow_dispatch", "refs/heads/main", "false"),
        ("pull_request_target", "refs/heads/main", "false"),
    ],
)
def test_only_trusted_runs_save(tmp_path, event, ref, save):
    values, _ = plan(tmp_path, CIWF_EVENT=event, CIWF_REF=ref)
    assert (values["enabled"], values["save"], values["hosted"]) == ("true", save, "true")


def test_cache_false_turns_everything_off_even_in_a_merge_group(tmp_path):
    values, _ = plan(tmp_path, CIWF_CACHE="false", CIWF_EVENT="merge_group")
    assert (values["enabled"], values["save"], values["hosted"]) == ("false", "false", "false")


def test_a_pool_runner_skips_the_github_caches_and_copies_uv_links(tmp_path):
    values, genv = plan(tmp_path, CIWF_RUNNER_ENVIRONMENT="self-hosted", SCCACHE_DIR="/pool-cache/sccache")
    assert (values["pool"], values["hosted"]) == ("true", "false")
    assert "UV_LINK_MODE=copy" in genv.splitlines()


@pytest.mark.skipif(Path("/pool-cache").exists(), reason="this host looks like a pool runner")
def test_another_self_hosted_runner_uses_the_github_caches(tmp_path):
    values, genv = plan(tmp_path, CIWF_RUNNER_ENVIRONMENT="self-hosted")
    assert (values["pool"], values["hosted"]) == ("false", "true")
    assert genv == ""


@pytest.mark.parametrize(
    ("root", "glob"), [(".", ""), ("./", ""), ("", ""), ("fixtures/cache", "fixtures/cache/"), ("a/b/", "a/b/")]
)
def test_glob_prefixes_hash_patterns_with_root(tmp_path, root, glob):
    values, _ = plan(tmp_path, CIWF_ROOT=root)
    assert values["glob"] == glob


def test_day_is_a_utc_date(tmp_path):
    values, _ = plan(tmp_path)
    assert len(values["day"]) == 8 and values["day"].isdigit()


def steps(path: Path) -> list[dict]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [s for job in doc["jobs"].values() for s in job.get("steps", [])]


CACHING = sorted(p for p in WORKFLOWS.glob("*.yml") if "steps.cache.outputs" in p.read_text(encoding="utf-8"))


def test_every_caching_workflow_carries_the_plan_and_a_cache_input():
    assert {p.name for p in CACHING} >= {"lint.yml", "security.yml", "supply-chain.yml", "docs-publish.yml"}
    for p in CACHING:
        text = p.read_text(encoding="utf-8")
        assert "# >>> snippet cache-plan" in text, p.name
        call = yaml.safe_load(text)[True]["workflow_call"]
        assert call["inputs"]["cache"] == {**call["inputs"]["cache"], "type": "boolean", "default": True}, p.name


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_every_cache_write_is_gated_on_the_save_rule(path):
    """A pull_request run restores only: no step may save outside the plan's `save`."""
    for s in steps(path):
        uses = s.get("uses", "")
        w = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in s.get("with", {}).items()}
        assert not uses.startswith("actions/cache@"), f"{path.name}: actions/cache saves on every event; use restore and save"
        if uses.startswith("actions/cache/save@"):
            assert "steps.cache.outputs.save == 'true'" in s["if"] or "env.CIWF_SELFTEST_SAVE == 'true'" in s["if"], s["name"]
        if uses.startswith("astral-sh/setup-uv@") and w.get("enable-cache", "false") != "false":
            assert w["save-cache"] in ("${{ steps.cache.outputs.save }}", "${{ env.CIWF_SELFTEST_SAVE }}"), s.get("name")
        if uses.startswith("Swatinem/rust-cache@"):
            assert w["save-if"] == "${{ steps.cache.outputs.save }}", s.get("name")
        if uses.startswith("jdx/mise-action@") and w.get("cache", "true") != "false":
            assert w["cache_save"] == "${{ steps.cache.outputs.save }}", s.get("name")
        if uses.startswith(("actions/setup-node@", "actions/setup-go@")):
            assert w.get("cache", "false") == w.get("package-manager-cache", "false") == "false", s.get("name")


def test_sccache_is_read_only_unless_the_run_saves():
    text = (WORKFLOWS / "lint.yml").read_text(encoding="utf-8")
    assert 'if [ "$SAVE" != true ]; then echo "SCCACHE_GHA_RW_MODE=READ_ONLY"; fi' in text


@pytest.mark.parametrize(
    ("entry", "status"),
    [
        ({"on": False, "hit": "true"}, "off"),
        ({"on": True, "hit": "true", "matched": "k"}, "hit"),
        ({"on": True, "hit": "false", "matched": "ciwf-go-Linux-X64-"}, "partial"),
        ({"on": True, "hit": "false", "matched": ""}, "miss"),
        ({"on": True, "hit": ""}, "miss"),
    ],
)
def test_report_status(entry, status):
    assert cache.status(entry) == status


def test_report_reads_the_plan_strings():
    r = cache.report({"enabled": "true", "save": "false", "pool": "false"}, {"uv": {"on": True, "hit": "true"}})
    assert r == {"enabled": True, "save": False, "pool": False, "caches": {"uv": "hit"}}
    assert cache.report({}, {})["enabled"] is False
