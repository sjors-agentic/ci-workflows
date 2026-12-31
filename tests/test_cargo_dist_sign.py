"""cargo-dist-sign.yml's file checks, run in a scratch directory: the run's artifacts land in a fresh directory under
runner.temp, never the caller's checkout; dist's plan is validated before any file is checked, so a malformed plan
fails instead of checking nothing; the aggregate dist-manifest.json that `host` uploads, and announce attaches to
the release, is kept and required, so it is signed; the plan's and the builds' `*-dist-manifest.json` are dropped;
no file of the directory goes to announce without its signature; and the key comes only from the environment."""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "cargo-dist-sign.yml"
DOC = REPO / "docs" / "cargo-dist.md"
DIR = "${{ runner.temp }}/cargo-dist-sign"
ARCHIVE = "app-x86_64-unknown-linux-gnu.tar.gz"


def plan(**changes) -> str:
    base = {"announcement_tag": "v1.2.3", "announcement_is_prerelease": False, "releases": [{"artifacts": [ARCHIVE]}]}
    return json.dumps(base | changes)


def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def steps() -> list[dict]:
    return workflow()["jobs"]["sign"]["steps"]


def step(name: str) -> dict:
    return next(s for s in steps() if s.get("name") == name)


def run(
    tmp_path: Path, name: str, files: list[str], env: dict | None = None, checkout: tuple[str, ...] = ()
) -> tuple[int, list[str], str]:
    """(exit code, the files left in the download directory, stdout) of step `name` with `files` downloaded, and
    `checkout` in the caller's checked-out dist/."""
    download = tmp_path / "temp" / "cargo-dist-sign"
    download.mkdir(parents=True)
    for f in files:
        (download / f).write_text(f)
    (tmp_path / "work" / "dist").mkdir(parents=True)
    for f in checkout:
        (tmp_path / "work" / "dist" / f).write_text(f)
    values = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path / "temp"), "CIWF_DIR": str(download)} | (env or {})
    done = subprocess.run(
        ["bash", "-c", step(name)["run"]],
        cwd=tmp_path / "work",
        env=values,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, sorted(p.name for p in download.iterdir()), done.stdout


def require(tmp_path: Path, files: list[str], plan_text: str, **kwargs) -> tuple[int, list[str], str]:
    env = {"PLAN": plan_text, "ALLOW_PRERELEASE": "false"}
    return run(tmp_path, "Require every planned artifact", files, env, **kwargs)


def test_every_step_uses_one_fresh_directory_under_runner_temp():
    assert step("Download the release artifacts")["with"]["path"] == DIR
    assert step("Require every planned artifact")["env"]["CIWF_DIR"] == DIR
    assert step("Sign and verify")["with"]["dir"] == DIR
    assert step("Require a signature beside every release asset")["env"]["CIWF_DIR"] == DIR
    assert step("Upload the signatures for announce")["with"]["path"] == f"{DIR}/*.minisig"
    for s in steps():
        assert "dist/" not in s.get("run", ""), s.get("name")


def test_the_aggregate_manifest_stays_to_be_signed_and_the_granular_ones_go(tmp_path):
    files = [ARCHIVE, "dist-manifest.json", "plan-dist-manifest.json", "x86_64-unknown-linux-gnu-dist-manifest.json"]
    code, left, _ = require(tmp_path, files, plan())
    assert (code, left) == (0, [ARCHIVE, "dist-manifest.json"])


def test_a_run_without_the_aggregate_manifest_fails(tmp_path):
    code, _, stdout = require(tmp_path, [ARCHIVE], plan())
    assert code == 1 and "planned artifact dist-manifest.json was not built" in stdout


def test_a_missing_listed_file_fails(tmp_path):
    code, _, stdout = require(tmp_path, ["dist-manifest.json"], plan())
    assert code == 1 and f"planned artifact {ARCHIVE} was not built" in stdout


def test_a_same_named_file_in_the_checkout_does_not_stand_in_for_a_download(tmp_path):
    code, _, stdout = require(tmp_path, ["dist-manifest.json"], plan(), checkout=(ARCHIVE, "dist-manifest.json"))
    assert code == 1 and f"planned artifact {ARCHIVE} was not built" in stdout


@pytest.mark.parametrize(
    "plan_text",
    [
        pytest.param("", id="empty"),
        pytest.param("not json", id="not-json"),
        pytest.param("[]", id="a-list"),
        pytest.param(plan(releases=None), id="releases-null"),
        pytest.param(json.dumps({"announcement_tag": "v1.2.3", "announcement_is_prerelease": False}), id="no-releases"),
        pytest.param(plan(releases=[]), id="releases-empty"),
        pytest.param(plan(releases={"artifacts": [ARCHIVE]}), id="releases-object"),
        pytest.param(plan(releases=[{}]), id="no-artifacts"),
        pytest.param(plan(releases=[{"artifacts": None}]), id="artifacts-null"),
        pytest.param(plan(releases=[{"artifacts": []}]), id="no-artifact-at-all"),
        pytest.param(plan(releases=[{"artifacts": [ARCHIVE]}, {"artifacts": "x"}]), id="artifacts-a-string"),
        pytest.param(plan(releases=[{"artifacts": [ARCHIVE, 7]}]), id="artifact-not-a-string"),
        pytest.param(plan(releases=[{"artifacts": [""]}]), id="artifact-empty"),
        pytest.param(plan(releases=[{"artifacts": ["../x.tar.gz"]}]), id="artifact-a-path"),
        pytest.param(plan(announcement_is_prerelease="false"), id="prerelease-a-string"),
        pytest.param(plan(announcement_is_prerelease=None), id="prerelease-null"),
    ],
)
def test_a_malformed_or_empty_plan_fails_before_any_file_is_checked(tmp_path, plan_text):
    code, left, stdout = require(tmp_path, [ARCHIVE, "dist-manifest.json", "x.tar.gz"], plan_text)
    assert code == 1 and "::error::dist's plan" in stdout
    assert "plan-dist-manifest.json" not in left  # nothing ran past the validation


def test_a_prerelease_plan_fails_unless_allowed(tmp_path):
    files = [ARCHIVE, "dist-manifest.json"]
    assert require(tmp_path / "a", files, plan(announcement_is_prerelease=True))[0] == 1
    env = {"PLAN": plan(announcement_is_prerelease=True), "ALLOW_PRERELEASE": "true"}
    assert run(tmp_path / "b", "Require every planned artifact", files, env)[0] == 0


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
    names = [s.get("name") for s in steps()]
    sign, check = names.index("Sign and verify"), names.index("Require a signature beside every release asset")
    assert sign < check < names.index("Upload the signatures for announce")


def test_the_key_comes_only_from_the_signing_environment():
    on = workflow()[True]["workflow_call"]
    assert "secrets" not in on  # a caller cannot forward a repository-level key
    job = workflow()["jobs"]["sign"]
    assert job["environment"] == "${{ inputs.environment }}"
    sign = step("Sign and verify")["with"]
    assert sign["secret-key"] == "${{ secrets.MINISIGN_SECRET_KEY }}"
    assert sign["password"] == "${{ secrets.MINISIGN_PASSWORD }}"


def test_the_docs_sign_example_forwards_no_secret():
    text = DOC.read_text(encoding="utf-8")
    blocks = [b for b in re.findall(r"```yaml\n(.*?)```", text, re.DOTALL) if "cargo-dist-sign.yml@" in b]
    assert blocks
    for block in blocks:
        assert "secrets:" not in block and "MINISIGN" not in block


def test_no_download_directory_fails(tmp_path):
    env = {"PLAN": plan(), "ALLOW_PRERELEASE": "false", "CIWF_DIR": str(tmp_path / "absent")}
    code, _, stdout = run(tmp_path, "Require every planned artifact", [], env)
    assert code == 1 and "were not downloaded" in stdout
