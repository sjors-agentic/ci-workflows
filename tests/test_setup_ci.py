import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf import setup_ci
from ciwf.gha import CiwfError

TRUSTED = {"cache_save": "auto", "default_branch": "main", "pool": False, "actor": "someone", "fork": False}


@pytest.mark.parametrize(
    ("event", "ref", "over", "want"),
    [
        ("push", "refs/heads/main", {}, True),
        ("schedule", "refs/heads/main", {}, True),
        ("push", "refs/heads/feature", {}, False),
        ("push", "refs/tags/v1.2.3", {}, False),
        ("pull_request", "refs/pull/7/merge", {}, False),
        ("pull_request", "refs/pull/7/merge", {"cache_save": "trusted"}, False),
        ("pull_request_target", "refs/heads/main", {"cache_save": "trusted"}, False),
        ("workflow_dispatch", "refs/heads/main", {"cache_save": "trusted"}, False),
        ("release", "refs/tags/v1.2.3", {"cache_save": "trusted"}, False),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", {}, False),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", {"cache_save": "trusted"}, False),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7-abc", {"pool": True}, True),
        ("push", "refs/heads/main", {"cache_save": "never"}, False),
        ("push", "refs/heads/main", {"actor": "dependabot[bot]"}, False),
        ("schedule", "refs/heads/main", {"fork": True}, False),
    ],
)
def test_may_save_follows_t4(event, ref, over, want):
    assert setup_ci.may_save(event=event, ref=ref, **{**TRUSTED, **over}) is want


@pytest.mark.parametrize(
    ("pool", "declared", "cpus", "want"),
    [(False, "heavy", 4.0, "none"), (True, "light", 4.0, "light"), (True, "", 4.0, "heavy"), (True, "", 2.0, "light")],
)
def test_pool_class(pool, declared, cpus, want):
    assert setup_ci.pool_class(pool, declared, cpus) == want


def test_download_stores_restore_from_the_family_prefix_and_build_caches_never():
    key, restore = setup_ci.make_key("uv", "Linux", "X64", "t1", "l1", "", "20261230")
    assert (key, restore) == ("ciwf-v1-uv-Linux-X64-t1-l1", "ciwf-v1-uv-Linux-X64-")
    assert setup_ci.make_key("playwright", "Linux", "X64", "t1", "l1", "", "20261230")[1] == ""


def go_build(toolchain, locks, day, cache_key=""):
    return setup_ci.make_key("go-build", "Linux", "X64", toolchain, locks, cache_key, day)


def restored(restore, saved):
    """The entry actions/cache would pick: the first restore prefix that matches, newest first."""
    for prefix in restore.splitlines():
        matches = [k for k in saved if k.startswith(prefix)]
        if matches:
            return matches[-1]
    return ""


def test_the_go_build_cache_saves_daily_and_restores_the_latest_earlier_day():
    saved = [go_build("t1", "l1", "20261228")[0], go_build("t1", "l1", "20261229")[0]]
    key, restore = go_build("t1", "l1", "20261230")
    assert key not in saved
    assert restored(restore, saved) == saved[-1]


def test_a_lock_bump_restores_the_same_toolchain_and_a_toolchain_bump_restores_nothing():
    saved = [go_build("t1", "l1", "20261229")[0]]
    assert restored(go_build("t1", "l2", "20261230")[1], saved) == saved[0]
    assert restored(go_build("t2", "l1", "20261230")[1], saved) == ""


def test_the_same_lockset_wins_over_a_newer_entry_of_another_lockset():
    saved = [go_build("t1", "l1", "20261228")[0], go_build("t1", "l2", "20261229")[0]]
    assert restored(go_build("t1", "l1", "20261230")[1], saved) == saved[0]


def test_a_cache_key_keeps_the_go_build_restore_inside_its_namespace():
    saved = [go_build("t1", "l1", "20261229")[0]]
    assert restored(go_build("t1", "l1", "20261230", "cold-42")[1], saved) == ""


@pytest.mark.parametrize(("own", "other"), [("release", "release-debug"), ("", "release"), ("release", ""), ("", "default")])
def test_a_go_build_restore_never_crosses_cache_key_namespaces(own, other):
    saved = [go_build("t1", "l1", "20261229", other)[0]]
    assert restored(go_build("t1", "l1", "20261230", own)[1], saved) == ""


def test_a_cache_key_restores_its_own_earlier_day():
    saved = [go_build("t1", "l1", "20261229", "release")[0], go_build("t1", "l1", "20261229", "release-debug")[0]]
    assert restored(go_build("t1", "l1", "20261230", "release")[1], saved) == saved[0]


def test_an_undated_go_build_entry_from_before_the_day_stamp_is_never_restored():
    saved = ["ciwf-v1-go-build-Linux-X64-t1-l1"]
    assert restored(go_build("t1", "l1", "20261230")[1], saved) == ""


def test_keys_stamps_the_go_build_key_with_the_utc_day(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("CIWF_FAMILIES", '{"go": ["."]}')
    monkeypatch.setenv("CIWF_HOSTED", "true")
    monkeypatch.setenv("CIWF_OS", "Linux")
    monkeypatch.setenv("CIWF_ARCH", "X64")
    monkeypatch.setenv("CIWF_CACHE_KEY", "")
    monkeypatch.setattr(setup_ci.shutil, "which", lambda name: "/usr/bin/go")
    monkeypatch.setattr(setup_ci.time, "time", lambda: 1798675199.0)  # 2026-12-30T23:59:59Z
    setup_ci.keys(lambda cmd, cwd: "out")
    text = out.read_text(encoding="utf-8")
    assert re.search(r"^go-build-key=ciwf-v2-go-build-Linux-X64-ns0--\w+-\w+-20261230$", text, re.MULTILINE)
    assert re.search(r"^go-mod-key=ciwf-v1-go-mod-Linux-X64-\w+-\w+$", text, re.MULTILINE)


def test_cache_key_is_the_last_segment_and_starts_a_separate_cache():
    key, restore = setup_ci.make_key("pnpm", "macOS", "ARM64", "t", "l", "cold-42", "20261230")
    assert key == "ciwf-v1-pnpm-macOS-ARM64-t-l-cold-42" and restore == ""


def test_lock_hash_changes_with_any_lockfile_of_the_family(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "go.sum").write_text("x")
    before = setup_ci.lock_hash(str(tmp_path), ["a", "b"], ("go.mod", "go.sum"))
    (tmp_path / "b" / "go.mod").write_text("module b")
    assert setup_ci.lock_hash(str(tmp_path), ["a", "b"], ("go.mod", "go.sum")) != before


def test_versioned_tools_become_the_config_when_the_repo_has_none():
    toml, args = setup_ci.mise_inputs("node@24 uv@0.13.16", "", "")
    assert toml == '[tools]\n"node" = "24"\n"uv" = "0.13.16"\n' and args == ""


def test_tools_are_a_subset_of_an_existing_config():
    assert setup_ci.mise_inputs("node", "", "mise.toml") == ("", "node")


@pytest.mark.parametrize(("tools", "inline", "existing"), [("node", "", ""), ("", "[tools]\n", "mise.toml")])
def test_mise_inputs_refuse_an_ambiguous_config(tools, inline, existing):
    with pytest.raises(CiwfError):
        setup_ci.mise_inputs(tools, inline, existing)


@pytest.mark.parametrize("raw", ['["../x"]', '["/abs"]', "[]", '"."', '["missing"]'])
def test_install_dirs_must_be_directories_in_the_repository(tmp_path, raw):
    with pytest.raises(CiwfError):
        setup_ci.parse_dirs(raw, str(tmp_path))


def test_families_by_lockfile_with_pnpm_before_npm(tmp_path):
    for rel in ("ui/pnpm-lock.yaml", "ui/package-lock.json", "uv.lock", "svc/go.mod", "Cargo.toml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert setup_ci.families([".", "ui", "svc"], str(tmp_path)) == {
        "uv": ["."],
        "rust": ["."],
        "pnpm": ["ui"],
        "go": ["svc"],
    }


def test_install_commands_are_frozen_and_install_args_go_to_uv_only():
    cmds = setup_ci.install_commands({"pnpm": ["ui"], "uv": ["."], "go": ["svc"]}, "--all-packages")
    assert cmds == [
        (["pnpm", "install", "--frozen-lockfile"], "ui"),
        (["uv", "sync", "--locked", "--all-packages"], "."),
        (["go", "mod", "download"], "svc"),
    ]


def test_report_statuses_and_sizes():
    caches = {
        "uv": {"key": "k", "hit": "true", "path": "/a\n/b", "saved": "skipped"},
        "npm": {"key": "k", "hit": "false", "matched": "ciwf-v1-npm-x", "path": "/c", "saved": "success"},
        "go-mod": {"key": "k", "hit": "", "matched": "", "path": "/d"},
        "bun": {"key": ""},
    }
    r = setup_ci.build_report(caches, sizes=lambda p: 10)
    assert {k: v["hit"] for k, v in r.items()} == {"uv": "hit", "npm": "partial", "go-mod": "miss", "bun": "off"}
    assert r["uv"]["size"] == 20 and r["npm"]["saved"] is True and r["go-mod"]["saved"] is None and "size" not in r["bun"]


def test_tool_versions_from_mise_action_output():
    raw = json.dumps({"node": [{"version": "24.1.0", "install_path": "/x"}], "uv": [{"version": "0.13.16"}]})
    assert setup_ci.tool_versions(raw) == {"node": "24.1.0", "uv": "0.13.16"}


cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")


def crate(path, config: str = "") -> None:
    (path / "src").mkdir(parents=True)
    (path / "Cargo.toml").write_text('[package]\nname = "c"\nversion = "0.0.0"\nedition = "2021"\n\n[workspace]\n')
    (path / "src" / "lib.rs").write_text("")
    if config:
        (path / ".cargo").mkdir()
        (path / ".cargo" / "config.toml").write_text(config)


@cargo
def test_cargo_config_target_dir_outside_the_workspace_fails(tmp_path):
    ws = tmp_path / "ws"
    crate(ws, '[build]\ntarget-dir = "../shared-target"\n')
    with pytest.raises(CiwfError, match="outside the workspace"):
        setup_ci.check_target_dirs(str(ws), ["."], {}, setup_ci.cargo_metadata)


@cargo
def test_nested_workspaces_keep_their_own_target(tmp_path):
    crate(tmp_path)
    crate(tmp_path / "tools")
    lines = setup_ci.check_target_dirs(str(tmp_path), [".", "tools"], {}, setup_ci.cargo_metadata)
    assert lines == [". -> target", "tools -> target"]


@cargo
def test_a_symlinked_target_outside_the_workspace_fails(tmp_path):
    ws = tmp_path / "ws"
    crate(ws)
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", ws / "target")
    with pytest.raises(CiwfError, match="outside the workspace"):
        setup_ci.check_target_dirs(str(ws), ["."], {}, setup_ci.cargo_metadata)


@pytest.mark.parametrize(("value", "bad"), [("/tmp/shared", True), ("../up", True), ("target-ci", False)])
def test_the_environment_check_comes_first(tmp_path, value, bad):
    def no_cargo(_: str) -> dict:
        raise AssertionError("cargo metadata must not run for this case")

    env = {"CARGO_TARGET_DIR": value}
    if bad:
        with pytest.raises(CiwfError, match="outside the workspace"):
            setup_ci.check_target_dirs(str(tmp_path), [], env, no_cargo)
    else:
        assert setup_ci.check_target_dirs(str(tmp_path), [], env, no_cargo) == []


def test_plan_writes_outputs_and_env(tmp_path, monkeypatch):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package-lock.json").write_text("{}")
    (tmp_path / "mise.lock").write_text("")
    out, env = tmp_path / "out", tmp_path / "env"
    for k, v in {
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_ENV": str(env),
        "CIWF_INSTALL_DIRS": '["web"]',
        "CIWF_EVENT": "pull_request",
        "CIWF_CACHE_SAVE": "trusted",
        "CIWF_RUNNER_ENVIRONMENT": "self-hosted",
        "CIWF_POOL_CACHE": str(tmp_path),
        "CIWF_POOL_CLASS": "heavy",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("UV_COMPILE_BYTECODE", raising=False)
    assert setup_ci.plan() == 0
    text = out.read_text()
    for line in ("pool=true", "pool-class=heavy", "may-save=false", "hosted=false", 'families={"npm":["web"]}'):
        assert line in text.splitlines()
    assert env.read_text().splitlines() == ["MISE_LOCKED=1", "UV_LINK_MODE=copy"]


@pytest.mark.parametrize(
    ("input_value", "preset", "want"),
    [("true", None, ["UV_COMPILE_BYTECODE=1"]), ("false", None, []), ("true", "0", [])],
)
def test_uv_compile_bytecode_is_off_unless_asked_for_and_not_set_by_the_caller(tmp_path, monkeypatch, input_value, preset, want):
    env = tmp_path / "env"
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_ENV", str(env))
    monkeypatch.setenv("CIWF_INSTALL", "none")
    monkeypatch.setenv("CIWF_UV_COMPILE_BYTECODE", input_value)
    monkeypatch.delenv("UV_COMPILE_BYTECODE", raising=False)
    if preset:
        monkeypatch.setenv("UV_COMPILE_BYTECODE", preset)
    assert setup_ci.plan() == 0
    assert (env.read_text().splitlines() if env.exists() else []) == want


def test_a_missing_package_manager_names_the_lockfile(tmp_path, monkeypatch):
    (tmp_path / "bun.lock").write_text("")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("CIWF_FAMILIES", '{"bun":["."]}')
    monkeypatch.setenv("CIWF_HOSTED", "true")
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(CiwfError, match=r"\./bun\.lock needs bun"):
        setup_ci.keys()


def test_the_module_runs_as_a_script(tmp_path):
    env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "scripts")}
    p = subprocess.run(["python3", "-m", "ciwf.setup_ci", "nope"], check=False, capture_output=True, text=True, env=env)
    assert p.returncode == 1 and "usage" in p.stdout


ACTION = Path(__file__).resolve().parent.parent / "actions" / "setup-ci" / "action.yml"


def test_every_ciwf_step_runs_python_with_P_so_a_caller_ciwf_cannot_shadow_it():
    runs = [s.get("run", "") for s in yaml.safe_load(ACTION.read_text())["runs"]["steps"]]
    calls = [line for r in runs for line in r.splitlines() if "-m ciwf." in line]
    assert calls and all(" -P -m ciwf." in line for line in calls)


def test_cache_key_also_namespaces_the_mise_cache():
    mise = next(
        s for s in yaml.safe_load(ACTION.read_text())["runs"]["steps"] if s.get("uses", "").startswith("jdx/mise-action@")
    )
    assert "inputs.cache-key" in mise["with"]["cache_key_prefix"]


def test_pool_sccache_env(monkeypatch):
    monkeypatch.setattr(setup_ci.shutil, "which", lambda name: "/usr/bin/sccache")
    assert setup_ci.pool_sccache_env(pool=False, rust=True, save=False, environ={}) == {}
    assert setup_ci.pool_sccache_env(pool=True, rust=False, save=False, environ={}) == {}
    assert setup_ci.pool_sccache_env(pool=True, rust=True, save=True, environ={}) == {"RUSTC_WRAPPER": "sccache"}
    assert setup_ci.pool_sccache_env(pool=True, rust=True, save=False, environ={}) == {
        "RUSTC_WRAPPER": "sccache",
        "SCCACHE_LOCAL_RW_MODE": "READ_ONLY",
    }
    kept = setup_ci.pool_sccache_env(pool=True, rust=True, save=False, environ={"RUSTC_WRAPPER": "/opt/sccache"})
    assert kept == {"SCCACHE_LOCAL_RW_MODE": "READ_ONLY"}
    monkeypatch.setattr(setup_ci.shutil, "which", lambda name: None)
    assert setup_ci.pool_sccache_env(pool=True, rust=True, save=True, environ={}) == {}


def test_the_self_test_accepts_the_key_every_family_writes(monkeypatch):
    """The setup-ci self-test assertion holds each family to the key version setup_ci writes for it."""
    import selftest_assert

    report = {"caches": {}}
    for family in selftest_assert.SETUP_FAMILIES["everything"] | {"mise"}:
        key, _ = setup_ci.make_key(family, "Linux", "X64", "tool", "locks", "")
        report["caches"][family] = {"hit": "miss", "key": key, "saved": False}
    out = {
        "pool": "false",
        "pool-class": "none",
        "may-save": "false",
        "cache-report": json.dumps(report),
        "tools": json.dumps({t: "1" for t in selftest_assert.SETUP_TOOLS["everything"]}),
    }
    for name, value in {
        "CASE": "everything",
        "EXPECT": "pass",
        "OUTCOME": "success",
        "OUT": json.dumps(out),
        "EVENT": "pull_request",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }.items():
        monkeypatch.setenv(name, value)
    assert selftest_assert.check_setup() == []
