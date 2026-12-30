"""release-please.yml's dry-run config check, run with bash and jq on synthetic configs
(docs/release-please.md#immutable-releases, #cargo-workspaces)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release-please.yml"
STEP = next(
    s
    for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    if s.get("name") == "Validate the config and manifest"
)

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the check runs jq")


def check(tmp_path: Path, config: dict) -> subprocess.CompletedProcess:
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "CONFIG": "config.json", "MANIFEST": "manifest.json"}
    return subprocess.run(["bash", "-c", STEP["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    "config",
    [
        {"packages": {".": {}}},
        {"packages": {".": {"draft": True, "force-tag-creation": True}}},
        {"draft": True, "force-tag-creation": True, "packages": {".": {}, "pkg": {}}},
        {"draft": True, "force-tag-creation": True, "packages": {".": {"draft": False}}},
        {"draft": True, "packages": {".": {"draft": False}}},
        {"force-tag-creation": True, "packages": {".": {"draft": True}}},
    ],
)
def test_a_draft_with_eager_tags_or_no_draft_passes(tmp_path, config):
    assert check(tmp_path, config).returncode == 0


@pytest.mark.parametrize(
    ("config", "named"),
    [
        ({"packages": {".": {"draft": True}}}, "."),
        ({"draft": True, "packages": {"a": {}, "b": {"draft": False}}}, "a"),
        ({"draft": True, "force-tag-creation": True, "packages": {"a": {"force-tag-creation": False}}}, "a"),
    ],
)
def test_a_draft_without_force_tag_creation_fails_and_names_the_package(tmp_path, config, named):
    out = check(tmp_path, config)
    assert out.returncode == 1
    assert f"without force-tag-creation: true for: {named}; set both" in out.stdout


@pytest.mark.parametrize("plugin", ["cargo-workspace", {"type": "cargo-workspace"}])
def test_cargo_workspace_with_the_root_package_alone_fails(tmp_path, plugin):
    out = check(tmp_path, {"plugins": [plugin], "packages": {".": {}}})
    assert out.returncode == 1
    assert "uses the cargo-workspace plugin with the single package" in out.stdout


@pytest.mark.parametrize(
    "config",
    [
        {"plugins": ["cargo-workspace"], "packages": {"crates/a": {}, "crates/b": {}}},
        {"plugins": ["cargo-workspace"], "packages": {".": {}, "crates/a": {}}},
        {"plugins": [{"type": "sentence-case"}], "packages": {".": {}}},
    ],
)
def test_cargo_workspace_with_several_packages_and_other_plugins_pass(tmp_path, config):
    assert check(tmp_path, config).returncode == 0
