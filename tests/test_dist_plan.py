"""Tests for ciwf.dist_plan (actions/dist-plan): the version check, the tag, the generated-file check and
the plan run."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from ciwf import dist_plan
from ciwf.gha import CiwfError

REPO = Path(__file__).resolve().parent.parent
SHA = "7fee44ff3ff71ed0064b32d4ec62fee6b58bd37c5887b12a86aedddc5af0c7b5"
WORKSPACE = """\
[workspace]
members = ["cargo:."]

[dist]
cargo-dist-version = "0.34.0"
targets = ["x86_64-unknown-linux-gnu"]
"""


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "gh-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


def outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """A caller checkout: the manifest at its root, the dist workspace in app/, on hosted Linux x64."""
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "dist-workspace.toml").write_text(WORKSPACE)
    (root / ".release-please-manifest.json").write_text(json.dumps({".": "1.2.3", "crates/cli": "0.9.0"}))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(root))
    monkeypatch.setenv("CIWF_RUNNER_OS", "Linux")
    monkeypatch.setenv("CIWF_RUNNER_ARCH", "X64")
    monkeypatch.setenv("CIWF_DIST_VERSION", "0.34.0")
    monkeypatch.setenv("CIWF_DIST_SHA256", SHA)
    monkeypatch.setenv("CIWF_TAG", "")
    monkeypatch.setenv("CIWF_PATH", "")
    monkeypatch.chdir(root / "app")
    return root


# --- check -----------------------------------------------------------------------------------


def test_check_sets_no_tag_unless_one_is_asked_for(repo: Path, out: Path):
    """A merge group has no release tag, so the manifest is not read unless `path` names an entry."""
    (repo / ".release-please-manifest.json").write_text("not json")
    assert dist_plan.cmd_check() == 0
    assert outputs(out)["tag"] == ""


def test_check_takes_the_tag_from_the_root_manifest_entry(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_PATH", ".")
    assert dist_plan.cmd_check() == 0
    assert outputs(out)["tag"] == "v1.2.3"


def test_check_takes_the_tag_from_the_path_entry(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_PATH", "crates/cli")
    dist_plan.cmd_check()
    assert outputs(out)["tag"] == "v0.9.0"


def test_check_keeps_an_explicit_tag(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", "cli-v0.9.0")
    dist_plan.cmd_check()
    assert outputs(out)["tag"] == "cli-v0.9.0"


def test_check_names_both_versions_on_a_mismatch(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_DIST_VERSION", "0.33.1")
    with pytest.raises(CiwfError) as err:
        dist_plan.cmd_check()
    assert "0.33.1" in str(err.value) and "0.34.0" in str(err.value)
    assert "dist-workspace.toml" in str(err.value)
    assert not out.exists()


def test_check_fails_without_a_dist_workspace(repo: Path, out: Path):
    (repo / "app" / "dist-workspace.toml").unlink()
    with pytest.raises(CiwfError, match="dist-workspace.toml"):
        dist_plan.cmd_check()


def test_check_fails_without_a_pinned_version(repo: Path, out: Path):
    (repo / "app" / "dist-workspace.toml").write_text('[workspace]\nmembers = ["cargo:."]\n\n[dist]\n')
    with pytest.raises(CiwfError, match="cargo-dist-version"):
        dist_plan.cmd_check()


@pytest.mark.parametrize("sha", ["", "abc", SHA.upper(), SHA + "0"])
def test_check_refuses_a_malformed_digest(repo: Path, out: Path, monkeypatch, sha: str):
    monkeypatch.setenv("CIWF_DIST_SHA256", sha)
    with pytest.raises(CiwfError, match="dist-sha256"):
        dist_plan.cmd_check()


@pytest.mark.parametrize("version", ["", "v0.34.0", "0.34", "latest", "0.34.0; rm -rf /"])
def test_check_refuses_a_malformed_version(repo: Path, out: Path, monkeypatch, version: str):
    monkeypatch.setenv("CIWF_DIST_VERSION", version)
    with pytest.raises(CiwfError, match="dist-version"):
        dist_plan.cmd_check()


@pytest.mark.parametrize(("os_name", "arch"), [("macOS", "ARM64"), ("Windows", "X64"), ("Linux", "ARM64")])
def test_check_refuses_a_runner_other_than_linux_x64(repo: Path, out: Path, monkeypatch, os_name: str, arch: str):
    monkeypatch.setenv("CIWF_RUNNER_OS", os_name)
    monkeypatch.setenv("CIWF_RUNNER_ARCH", arch)
    with pytest.raises(CiwfError, match="Linux x64"):
        dist_plan.cmd_check()


def test_check_fails_when_the_manifest_lacks_the_path(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_PATH", "crates/missing")
    with pytest.raises(CiwfError, match="crates/missing"):
        dist_plan.cmd_check()


def test_check_fails_when_path_is_set_and_there_is_no_manifest(repo: Path, out: Path, monkeypatch):
    monkeypatch.setenv("CIWF_PATH", ".")
    (repo / ".release-please-manifest.json").unlink()
    with pytest.raises(CiwfError, match="tag"):
        dist_plan.cmd_check()


@pytest.mark.parametrize("version", ["1.2.3 ", " 1.2.3", "1.2.3\n", "1.2.3\nartifacts=[]", "1.2.3\r", "v1.2.3", "1.2", "latest"])
def test_check_refuses_a_manifest_entry_that_is_not_a_version(repo: Path, out: Path, monkeypatch, version: str):
    """The tag output is what `plan` runs, so the entry is refused rather than trimmed into another tag."""
    (repo / ".release-please-manifest.json").write_text(json.dumps({".": version}))
    monkeypatch.setenv("CIWF_PATH", ".")
    with pytest.raises(CiwfError, match="not a version"):
        dist_plan.cmd_check()
    assert not out.exists()


@pytest.mark.parametrize("tag", ["v1.2.3\nartifacts=[]", "v1.2.3\n", "v1.2.3\r", "v1.2\r\n.3"])
def test_check_refuses_a_tag_with_a_line_break(repo: Path, out: Path, monkeypatch, tag: str):
    monkeypatch.setenv("CIWF_TAG", tag)
    with pytest.raises(CiwfError, match="line break"):
        dist_plan.cmd_check()
    assert not out.exists()


# --- plan ------------------------------------------------------------------------------------


def fake_dist(tmp_path: Path, monkeypatch, body: str) -> Path:
    """A `dist` on PATH that logs its arguments and runs `body`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "dist.args"
    script = bin_dir / "dist"
    script.write_text(f'#!/usr/bin/env bash\necho "$*" > "{log}"\n{body}\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


@pytest.fixture
def planned(tmp_path: Path, monkeypatch) -> Path:
    plan = tmp_path / "plan" / "dist-plan.json"
    monkeypatch.setenv("CIWF_TAG", "v1.2.3")
    monkeypatch.setenv("CIWF_PLAN_FILE", str(plan))
    return plan


PLAN = json.dumps(
    {
        "announcement_tag": "v1.2.3",
        "releases": [{"app_name": "app", "app_version": "1.2.3"}],
        "artifacts": {"app-x86_64-unknown-linux-gnu.tar.gz": {}, "app.rb": {}},
    }
)


def test_plan_writes_dists_json_and_runs_the_tag(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    log = fake_dist(tmp_path, monkeypatch, f"echo '{PLAN}'")
    assert dist_plan.cmd_plan() == 0
    assert log.read_text().split() == ["plan", "--tag", "v1.2.3", "--output-format=json"]
    assert json.loads(planned.read_text())["announcement_tag"] == "v1.2.3"
    got = outputs(out)
    assert got["plan-file"] == str(planned)
    assert json.loads(got["artifacts"]) == ["app-x86_64-unknown-linux-gnu.tar.gz", "app.rb"]


def test_plan_fails_when_dist_fails(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    fake_dist(tmp_path, monkeypatch, "echo 'Unrecognized target: sparc-unknown-nonsense' >&2; exit 255")
    with pytest.raises(CiwfError, match="exit 255"):
        dist_plan.cmd_plan()
    assert not out.exists()


def test_plan_fails_when_dist_prints_no_json(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    fake_dist(tmp_path, monkeypatch, "echo 'not json'")
    with pytest.raises(CiwfError, match="JSON"):
        dist_plan.cmd_plan()


def test_plan_fails_when_the_announcement_is_another_tag(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    fake_dist(tmp_path, monkeypatch, f"echo '{PLAN.replace('v1.2.3', 'v1.2.4')}'")
    with pytest.raises(CiwfError, match="v1.2.4"):
        dist_plan.cmd_plan()


def test_plan_fails_when_dist_is_missing(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(CiwfError, match="exit 127"):
        dist_plan.cmd_plan()


def test_plan_without_a_tag_plans_the_whole_workspace(tmp_path: Path, monkeypatch, out: Path, planned: Path):
    monkeypatch.setenv("CIWF_TAG", "")
    log = fake_dist(tmp_path, monkeypatch, f"echo '{PLAN}'")
    assert dist_plan.cmd_plan() == 0
    assert log.read_text().split() == ["plan", "--output-format=json"]
    assert json.loads(planned.read_text())["announcement_tag"] == "v1.2.3"


# --- generate-check --------------------------------------------------------------------------


def test_generate_check_runs_dists_check(tmp_path: Path, monkeypatch):
    log = fake_dist(tmp_path, monkeypatch, "exit 0")
    assert dist_plan.cmd_generate_check() == 0
    assert log.read_text().split() == ["generate", "--check"]


def test_generate_check_fails_on_a_stale_generated_file(tmp_path: Path, monkeypatch):
    fake_dist(tmp_path, monkeypatch, "echo 'release.yml has out of date contents' >&2; exit 255")
    with pytest.raises(CiwfError, match="dist generate"):
        dist_plan.cmd_generate_check()


# --- the fixture the self-test plans -------------------------------------------------------------


def test_the_self_test_pins_the_fixture_dist_version():
    """self-test-build.yml's dist-plan job passes the version that the good fixture pins, so its good case
    passes the check, and its mismatch case passes another."""
    text = (REPO / ".github" / "workflows" / "self-test-build.yml").read_text()
    fixture = (REPO / "fixtures" / "dist-plan" / "app" / "dist-workspace.toml").read_text()
    pinned = dist_plan.workspace_dist_version(REPO / "fixtures" / "dist-plan" / "app")
    assert f'cargo-dist-version = "{pinned}"' in fixture
    assert f"DIST_VERSION: {pinned}" in text


def test_the_stale_fixture_differs_from_the_good_one_only_in_its_workflow():
    """The self-test's stale case fails for its release.yml alone: everything else is the good fixture, and
    neither workspace sets allow-dirty, which would skip the check."""
    good, stale = REPO / "fixtures" / "dist-plan" / "app", REPO / "fixtures" / "dist-plan" / "stale-workflow"
    workflow = Path(".github/workflows/release.yml")
    for name in ("Cargo.toml", "Cargo.lock", "dist-workspace.toml", "src/main.rs"):
        assert (stale / name).read_text() == (good / name).read_text(), name
    assert "allow-dirty" not in (good / "dist-workspace.toml").read_text()
    assert (stale / workflow).read_text() != (good / workflow).read_text()
