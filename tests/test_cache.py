"""The cache rule (docs/caching.md): the cache plan step, the save gates and the cache report."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import cache
from gha_expr import condition, render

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
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", "false"),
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
    values, genv = plan(tmp_path, CIWF_RUNNER_ENVIRONMENT="self-hosted", CIWF_POOL_CACHE=str(tmp_path))
    assert (values["pool"], values["hosted"]) == ("true", "false")
    assert "UV_LINK_MODE=copy" in genv.splitlines()


@pytest.mark.parametrize(("environment", "save"), [("self-hosted", "true"), ("github-hosted", "false")])
def test_a_merge_group_saves_only_into_the_pool_host_caches(tmp_path, environment, save):
    """No pull request reads a gh-readonly-queue/* cache; the pool's host caches have no ref scope."""
    values, _ = plan(
        tmp_path,
        CIWF_EVENT="merge_group",
        CIWF_REF="refs/heads/gh-readonly-queue/main/pr-7-abc",
        CIWF_RUNNER_ENVIRONMENT=environment,
        CIWF_POOL_CACHE=str(tmp_path),
    )
    assert values["save"] == save


@pytest.mark.parametrize("workflow", ["bench.yml", "hygiene.yml"])
def test_bench_and_hygiene_save_nothing_from_a_hosted_merge_group(tmp_path, workflow):
    """No pull request reads a gh-readonly-queue/* cache, and it counts against the repository's quota."""
    declared = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8")).get("env", {})
    values, _ = plan(
        tmp_path,
        CIWF_EVENT="merge_group",
        CIWF_REF="refs/heads/gh-readonly-queue/main/pr-7-abc",
        **{k: str(v) for k, v in declared.items() if k.startswith("CIWF_")},
    )
    assert (values["save"], values["hosted"]) == ("false", "true")


def test_another_self_hosted_runner_with_sccache_uses_the_github_caches(tmp_path):
    values, genv = plan(
        tmp_path, CIWF_RUNNER_ENVIRONMENT="self-hosted", SCCACHE_DIR=str(tmp_path), CIWF_POOL_CACHE=str(tmp_path / "absent")
    )
    assert (values["pool"], values["hosted"]) == ("false", "true")
    assert genv == ""


def test_a_hosted_runner_is_never_the_pool(tmp_path):
    values, _ = plan(tmp_path, CIWF_POOL_CACHE=str(tmp_path))
    assert values["pool"] == "false"


@pytest.mark.parametrize(
    ("root", "glob"), [(".", ""), ("./", ""), ("", ""), ("fixtures/cache", "fixtures/cache/"), ("a/b/", "a/b/")]
)
def test_glob_prefixes_hash_patterns_with_root(tmp_path, root, glob):
    values, _ = plan(tmp_path, CIWF_ROOT=root)
    assert values["glob"] == glob


@pytest.mark.parametrize("root", ["fixtures\nsave=true", "fixtures\r\nsave=true", "a\rsave=true", "\nsave=true\n"])
def test_a_root_with_a_line_break_fails_before_any_output(tmp_path, root):
    """A line break in root would start a second GITHUB_OUTPUT record after `save` and override it."""
    with pytest.raises(subprocess.CalledProcessError):
        plan(tmp_path, CIWF_EVENT="push", CIWF_REF="refs/heads/feature", CIWF_ROOT=root)
    out = tmp_path / "out"
    assert not out.exists() or "save=" not in out.read_text()


def test_day_is_a_utc_date(tmp_path):
    values, _ = plan(tmp_path)
    assert len(values["day"]) == 8 and values["day"].isdigit()


def steps(path: Path) -> list[dict]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [s for job in doc["jobs"].values() for s in job.get("steps", [])]


CACHING = sorted(p for p in WORKFLOWS.glob("*.yml") if "steps.cache.outputs" in p.read_text(encoding="utf-8"))


def test_every_caching_workflow_carries_the_plan_and_a_cache_input():
    assert CACHING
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
            gates = (
                "steps.cache.outputs.save == 'true'",
                "env.CIWF_SELFTEST_SAVE == 'true'",
                "steps.setup.outputs.may-save == 'true'",
                "needs.plan.outputs.save == 'true'",  # fuzz.yml: ciwf.fuzz's cache_plan
                "steps.trust.outputs.save == 'true'",  # warm-cache.yml: ciwf.warm_cache's trust check
            )
            assert any(g in s["if"] for g in gates), s["name"]
        if uses.startswith("astral-sh/setup-uv@") and w.get("enable-cache", "false") != "false":
            assert w["save-cache"] in ("${{ steps.cache.outputs.save }}", "${{ env.CIWF_SELFTEST_SAVE }}"), s.get("name")
        if uses.startswith("Swatinem/rust-cache@"):
            assert w["save-if"] == "${{ steps.cache.outputs.save }}", s.get("name")
        if uses.startswith("jdx/mise-action@") and w.get("cache", "true") != "false":
            assert w["cache_save"] == "${{ steps.cache.outputs.save }}", s.get("name")
        # setup-go caches by default, and setup-node does when package.json names a package manager.
        if uses.startswith("actions/setup-go@"):
            assert w.get("cache") == "false", s.get("name")
        if uses.startswith("actions/setup-node@"):
            assert w.get("package-manager-cache") == "false" and "cache" not in w, s.get("name")


ACTIONS = sorted((REPO / "actions").glob("*/action.yml"))


# The workflow logic of supply-chain.yml and security.yml, moved into composites that static-checks.yml shares.
# They keep the workflows' setup-uv, setup-go and cache steps, gated on the caller's cache plan through inputs.
CACHE_PLAN_ACTIONS = {"supply-chain", "security"}


@pytest.mark.parametrize("path", ACTIONS, ids=lambda p: p.parent.name)
def test_composites_write_caches_only_when_may_save(path):
    """T4 in the composites: every writer is gated on setup-ci's may-save, or has its cache off."""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if path.parent.name in CACHE_PLAN_ACTIONS:
        return
    for s in doc["runs"]["steps"]:
        uses = s.get("uses", "")
        w = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in s.get("with", {}).items()}
        assert not uses.startswith(("actions/cache@", "astral-sh/setup-uv@")), uses
        if uses.startswith("actions/setup-node@"):
            assert w.get("package-manager-cache") == "false" and "cache" not in w, s["name"]
        if uses.startswith("actions/setup-go@"):
            assert w.get("cache") == "false", s["name"]
        if uses.startswith("actions/cache/save@"):
            assert s["if"].startswith("${{ steps.plan.outputs.may-save == 'true' && "), s["name"]
        if uses.startswith("Swatinem/rust-cache@"):
            assert w["save-if"] == "${{ steps.plan.outputs.may-save == 'true' }}" and w["cache-on-failure"] == "false"
        if uses.startswith("jdx/mise-action@"):
            assert w.get("cache") == "false" or w["cache_save"] == "${{ steps.plan.outputs.may-save }}", s["name"]
        if uses.startswith("pnpm/action-setup@"):
            assert w.get("cache", "false") == "false", s["name"]


@pytest.mark.parametrize("name", sorted(CACHE_PLAN_ACTIONS))
def test_cache_plan_composites_save_only_on_the_may_save_input(name):
    """T4 for actions/supply-chain and actions/security: a caller that omits may-save never saves."""
    doc = yaml.safe_load((REPO / "actions" / name / "action.yml").read_text(encoding="utf-8"))
    assert doc["inputs"]["may-save"]["default"] == "false"
    assert doc["inputs"]["cache-hosted"]["default"] == "false"
    saves = 0
    for s in doc["runs"]["steps"]:
        uses = s.get("uses", "")
        w = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in s.get("with", {}).items()}
        assert not uses.startswith(("actions/cache@", "actions/setup-node@")), uses
        if uses.startswith("actions/cache/save@"):
            assert s["if"].startswith("${{ inputs.may-save == 'true' && "), s["name"]
            saves += 1
        if uses.startswith("astral-sh/setup-uv@"):
            assert w["save-cache"] == "${{ inputs.may-save }}", s["name"]
            assert w["enable-cache"] == "${{ inputs.cache-hosted }}", s["name"]
            assert "${{ env.UV_VERSION }}" in w["cache-suffix"], s["name"]
        if uses.startswith("actions/setup-go@"):
            assert w.get("cache") == "false", s["name"]
    assert saves == (4 if name == "supply-chain" else 0)


_PLAN_ACTION = re.compile(r"^\./\.ci-workflows/actions/(supply-chain|security)$")


def test_cache_plan_composite_callers_pass_the_plan_save():
    """Every call of those composites passes may-save from a cache-plan step, never a literal."""
    calls = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for s in steps(path):
            if not _PLAN_ACTION.match(s.get("uses", "").split(" ")[0]):
                continue
            calls += 1
            w = s.get("with", {})
            m = re.fullmatch(r"\$\{\{ steps\.(cache(?:-[a-z-]+)?)\.outputs\.save \}\}", str(w.get("may-save", "")))
            assert m, f"{path.name}: {s.get('name')} passes may-save {w.get('may-save')!r}"
            plan_ids = {st.get("id") for st in steps(path) if st.get("name") == "Cache plan"}
            assert m.group(1) in plan_ids, f"{path.name}: {m.group(1)} is not a cache-plan step"
            assert w.get("cache-hosted") == "${{ steps." + m.group(1) + ".outputs.hosted }}", f"{path.name}: {s.get('name')}"
            assert "# >>> snippet cache-plan" in text, path.name
    assert calls == 4  # supply-chain.yml, security.yml and static-checks.yml's two parts


@pytest.mark.parametrize(
    ("cache_input", "event", "ref", "dependency", "trap"),
    [
        (True, "schedule", "refs/heads/trunk", "full", True),
        (True, "schedule", "refs/heads/main", "restore", False),
        (True, "workflow_dispatch", "refs/heads/trunk", "restore", False),
        (True, "release", "refs/tags/v1.2.3", "restore", False),
        (False, "schedule", "refs/heads/trunk", "none", False),
    ],
)
def test_codeql_dependency_caching_follows_the_plan(cache_input, event, ref, dependency, trap):
    doc = yaml.safe_load((WORKFLOWS / "codeql.yml").read_text(encoding="utf-8"))
    init = next(s for s in doc["jobs"]["analyze"]["steps"] if s.get("uses", "").startswith("github/codeql-action/init@"))
    ctx = {
        "inputs.cache": cache_input,
        "github.event_name": event,
        "github.ref": ref,
        "github.event.repository.default_branch": "trunk",
    }
    assert render(init["with"]["dependency-caching"], ctx) == dependency
    assert bool(render(init["with"]["trap-caching"], ctx)) is trap
    job = doc["jobs"]["analyze"]["if"]
    assert condition(job, {"needs.guard.outputs.skip": "false"})
    assert not condition(job, {"needs.guard.outputs.skip": "true"})


def test_keys_change_with_the_tool_versions():
    """A toolchain bump with an unchanged lockfile must start a new entry, or the old one hits and nothing saves."""
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for s in steps(path):
            if s.get("uses", "").startswith("astral-sh/setup-uv@") and s.get("with", {}).get("enable-cache"):
                assert "${{ env.UV_VERSION }}" in s["with"]["cache-suffix"], f"{path.name}: {s.get('name')}"
    lint = {s.get("id"): s for s in steps(WORKFLOWS / "lint.yml")}
    js = lint["js-cache"]["with"]
    assert "steps.versions.outputs.js" in js["key"] and "steps.versions.outputs.js" in js["restore-keys"]
    assert "**/package.json" in js["key"], "the packageManager pin lives in package.json"
    assert "steps.versions.outputs.go" in lint["go-cache"]["with"]["key"]
    supply = yaml.safe_load((REPO / "actions" / "supply-chain" / "action.yml").read_text(encoding="utf-8"))
    assert "steps.go-version.outputs.go" in {s.get("id"): s for s in supply["runs"]["steps"]}["go-cache"]["with"]["key"]


def js_key(tmp_path: Path, pnpm_version: str) -> str:
    """Run lint's Toolchain versions step in a repository whose web/ uses pnpm at pnpm_version."""
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    (repo / "web").mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(exist_ok=True)
    (repo / "web" / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (repo / "web" / "package.json").write_text("{}\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    fake = bin_dir / "pnpm"
    fake.write_text(f"#!/bin/sh\necho {pnpm_version}\n")
    fake.chmod(0o755)
    step = next(s for s in steps(WORKFLOWS / "lint.yml") if s.get("id") == "versions")
    out = tmp_path / "out"
    out.unlink(missing_ok=True)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out), "GLOB": "", "JS": "true", "HOME": str(tmp_path)}
    subprocess.run(["bash", "-c", step["run"]], cwd=repo, env=env, check=True, capture_output=True)
    return dict(line.split("=", 1) for line in out.read_text().splitlines())["js"]


def test_a_lockfile_path_with_odd_characters_stays_one_name(tmp_path):
    """A directory with a space, a quote or a trailing newline reaches the version probe whole."""
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    bin_dir.mkdir()
    dirs = ["web app", "it's", "nl\n"]
    for d in dirs:
        (repo / d).mkdir(parents=True)
        (repo / d / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    seen = tmp_path / "seen"
    fake = bin_dir / "pnpm"
    fake.write_text('#!/bin/sh\nprintf \'%s\\0\' "$PWD" >> "$SEEN"\necho 1.0.0\n')
    fake.chmod(0o755)
    step = next(s for s in steps(WORKFLOWS / "lint.yml") if s.get("id") == "versions")
    out = tmp_path / "out"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(out),
        "GLOB": "",
        "JS": "true",
        "HOME": str(tmp_path),
        "SEEN": str(seen),
    }
    subprocess.run(["bash", "-c", step["run"]], cwd=repo, env=env, check=True, capture_output=True)
    ran = {p for p in seen.read_text().split("\0") if p}
    assert ran == {str((repo / d).resolve()) for d in dirs}


def test_a_package_manager_bump_with_unchanged_manifests_changes_the_js_key(tmp_path):
    """A mise-only pnpm bump changes nothing under root, but the store moves (store/v10 to store/v11)."""
    assert js_key(tmp_path, "10.34.10") == js_key(tmp_path, "10.34.10")
    assert js_key(tmp_path, "10.34.10") != js_key(tmp_path, "11.17.0")


def test_the_sccache_installer_gets_the_release_the_workflow_configures():
    """Without `version` the action installs the latest release (docs/caching.md)."""
    env = yaml.safe_load((WORKFLOWS / "lint.yml").read_text(encoding="utf-8"))["env"]
    (step,) = [s for s in steps(WORKFLOWS / "lint.yml") if s.get("uses", "").startswith("mozilla-actions/sccache-action@")]
    ctx = {f"env.{name}": value for name, value in env.items()}
    assert render(step["with"].get("version"), ctx) == env["SCCACHE_VERSION"]


def test_sccache_is_read_only_unless_the_run_saves():
    text = (WORKFLOWS / "lint.yml").read_text(encoding="utf-8")
    assert 'if [ "$SAVE" != true ]; then echo "SCCACHE_GHA_RW_MODE=READ_ONLY"; fi' in text
    assert re.search(r'elif \[ "\$SAVE" != true \]; then\s+echo "SCCACHE_LOCAL_RW_MODE=READ_ONLY"', text)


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
