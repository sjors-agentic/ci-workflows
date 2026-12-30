"""lint.yml's Cargo.lock check on a release PR, run with bash and cargo on a synthetic workspace
(docs/release-please.md#cargo-workspaces)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lint.yml"
STEP = next(
    s
    for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["lint"]["steps"]
    if s.get("name") == "Check Cargo.lock on a release PR"
)

pytestmark = pytest.mark.skipif(shutil.which("cargo") is None, reason="the check runs cargo")


def run(args: list[str], cwd: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, check=False)


def workspace(tmp_path: Path) -> Path:
    """A root package with one member, both at 0.1.0, and their Cargo.lock."""
    for crate, extra in ((tmp_path, '[workspace]\nmembers = ["member"]\n'), (tmp_path / "member", "")):
        (crate / "src").mkdir(parents=True)
        (crate / "src" / "lib.rs").write_text("", encoding="utf-8")
        name = "member" if crate.name == "member" else "root"
        (crate / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}', encoding="utf-8"
        )
    assert run(["cargo", "generate-lockfile", "--offline"], tmp_path).returncode == 0
    return tmp_path


def test_a_current_lock_passes(tmp_path):
    assert run(["bash", "-c", STEP["run"]], workspace(tmp_path), ROOT=".").returncode == 0


def test_a_member_bumped_without_the_lock_fails(tmp_path):
    manifest = workspace(tmp_path) / "member" / "Cargo.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("0.1.0", "0.2.0"), encoding="utf-8")
    lock = (tmp_path / "Cargo.lock").read_text(encoding="utf-8")
    out = run(["bash", "-c", STEP["run"]], tmp_path, ROOT=".", CARGO_NET_OFFLINE="true")
    assert out.returncode != 0
    assert "--locked" in out.stderr
    assert (tmp_path / "Cargo.lock").read_text(encoding="utf-8") == lock


def test_a_root_without_a_lock_passes(tmp_path):
    assert run(["bash", "-c", STEP["run"]], tmp_path, ROOT=".").returncode == 0
