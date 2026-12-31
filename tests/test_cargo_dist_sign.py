"""cargo-dist-sign.yml's file checks, run in a scratch directory: the aggregate dist-manifest.json that `host`
uploads, and announce attaches to the release, is kept and required, so it is signed; the plan's and the builds'
`*-dist-manifest.json` are dropped; and no file of the directory goes to announce without its signature."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "cargo-dist-sign.yml"
ARCHIVE = "app-x86_64-unknown-linux-gnu.tar.gz"
PLAN = json.dumps({"announcement_tag": "v1.2.3", "announcement_is_prerelease": False, "releases": [{"artifacts": [ARCHIVE]}]})


def step(name: str) -> dict:
    return next(s for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["sign"]["steps"] if s.get("name") == name)


def run(tmp_path: Path, name: str, files: list[str], env: dict | None = None) -> tuple[int, list[str], str]:
    """(exit code, the files left in dist/, stdout) of step `name` with `files` in dist/."""
    dist = tmp_path / "dist"
    dist.mkdir()
    for f in files:
        (dist / f).write_text(f)
    done = subprocess.run(
        ["bash", "-c", step(name)["run"]],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"} | (env or {}),
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, sorted(p.name for p in dist.iterdir()), done.stdout


def test_the_aggregate_manifest_stays_to_be_signed_and_the_granular_ones_go(tmp_path):
    files = [ARCHIVE, "dist-manifest.json", "plan-dist-manifest.json", "x86_64-unknown-linux-gnu-dist-manifest.json"]
    code, left, _ = run(tmp_path, "Require every planned artifact", files, {"PLAN": PLAN, "ALLOW_PRERELEASE": "false"})
    assert (code, left) == (0, [ARCHIVE, "dist-manifest.json"])


def test_a_run_without_the_aggregate_manifest_fails(tmp_path):
    code, _, stdout = run(tmp_path, "Require every planned artifact", [ARCHIVE], {"PLAN": PLAN, "ALLOW_PRERELEASE": "false"})
    assert code == 1 and "planned artifact dist-manifest.json was not built" in stdout


def test_every_release_asset_and_the_aggregate_manifest_carry_a_signature(tmp_path):
    files = [ARCHIVE, f"{ARCHIVE}.minisig", "dist-manifest.json", "dist-manifest.json.minisig"]
    assert run(tmp_path, "Require a signature beside every release asset", files)[0] == 0


@pytest.mark.parametrize(
    "files",
    [
        pytest.param([ARCHIVE, f"{ARCHIVE}.minisig", "dist-manifest.json"], id="unsigned-aggregate-manifest"),
        pytest.param(
            [ARCHIVE, f"{ARCHIVE}.minisig", "dist-manifest.json", "dist-manifest.json.minisig", "SHA256SUMS"],
            id="side-file-the-signer-skips",
        ),
        pytest.param(
            [ARCHIVE, f"{ARCHIVE}.minisig", "app.cdx.json", "dist-manifest.json", "dist-manifest.json.minisig"],
            id="sbom-the-signer-skips",
        ),
        pytest.param([f"{ARCHIVE}.minisig", "dist-manifest.json.minisig"], id="signatures-only"),
    ],
)
def test_a_release_asset_without_a_signature_stops_the_upload(tmp_path, files):
    code, _, stdout = run(tmp_path, "Require a signature beside every release asset", files)
    assert code == 1 and "::error::release asset" in stdout


def test_the_check_runs_after_signing_and_before_the_upload():
    steps = [s.get("name") for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["sign"]["steps"]]
    sign, check = steps.index("Sign and verify"), steps.index("Require a signature beside every release asset")
    assert sign < check < steps.index("Upload the signatures for announce")
