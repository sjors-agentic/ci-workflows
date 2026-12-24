"""Tests for ciwf.families channels and ciwf.registry (actions/publish-pypi, publish-npm, publish-crates)."""

from __future__ import annotations

import base64
import json
import re
import tarfile
import zipfile
from pathlib import Path

import pytest
from ciwf import families, registry
from ciwf.gha import CiwfError

FAMILIES = """\
version: 1
components:
  - name: pkg
    path: crates
    assets: assets.txt
    channels: {pypi: pypi-rc, npm: next}
    families: [{kind: stable, prefix: "pkg-"}, {kind: rc, prefix: "pkg-"}]
  - name: bare
    families: [{kind: stable}, {kind: rc, prefix: "bare-"}]
"""
STABLE, RC = "pkg-v1.2.3", "pkg-v1.2.3-rc.1"


@pytest.fixture
def fams(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "families.yml"
    path.write_text(FAMILIES)
    monkeypatch.setenv("CIWF_FAMILIES_FILE", str(path))
    monkeypatch.chdir(tmp_path)
    return path


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "gh-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


def outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


# --- channels in the families file -------------------------------------------------------------


def test_channels_default_to_none():
    comp = families.parse(FAMILIES).component("bare")
    assert comp.channels == {"pypi": "none", "npm": "none", "crates": "none"}


def test_channels_are_read():
    comp = families.parse(FAMILIES).component("pkg")
    assert comp.channels == {"pypi": "pypi-rc", "npm": "next", "crates": "none"}


@pytest.mark.parametrize(
    ("channels", "message"),
    [
        ("{crates: publish}", "channels.crates must be one of none"),
        ("{pypi: pypi}", "channels.pypi must be one of none, pypi-rc"),
        ("{npm: latest}", "channels.npm must be one of none, next"),
        ("{ghcr: next}", "unknown registry 'ghcr'"),
        ("[pypi]", "must be a mapping"),
    ],
)
def test_bad_channels_name_the_allowed_values(channels, message):
    text = f"version: 1\ncomponents: [{{name: x, channels: {channels}, families: [{{kind: stable}}]}}]\n"
    with pytest.raises(CiwfError, match=message):
        families.parse(text)


def test_registry_targets_by_family():
    fams = families.parse(FAMILIES)
    pkg = fams.component("pkg")
    assert pkg.registry_targets("stable") == {"pypi-environment": "pypi", "npm-dist-tag": "latest", "crates": "publish"}
    assert pkg.registry_targets("rc") == {"pypi-environment": "pypi-rc", "npm-dist-tag": "next", "crates": "none"}
    assert fams.component("bare").registry_targets("rc") == {"pypi-environment": "none", "npm-dist-tag": "none", "crates": "none"}


def test_classify_outputs_the_targets(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", RC)
    assert families.cmd_classify() == 0
    got = outputs(out)
    assert (got["pypi-environment"], got["npm-dist-tag"], got["crates"]) == ("pypi-rc", "next", "none")


# --- guard -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "os_name", "ok"),
    [("github-hosted", "Linux", True), ("self-hosted", "Linux", False), ("github-hosted", "Windows", False), ("", "", False)],
)
def test_guard(monkeypatch, env, os_name, ok):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", env)
    monkeypatch.setenv("RUNNER_OS", os_name)
    if ok:
        assert registry.cmd_guard() == 0
    else:
        with pytest.raises(CiwfError, match="runs-on: ubuntu-latest"):
            registry.cmd_guard()


# --- channel -----------------------------------------------------------------------------------


def jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def test_channel_for_a_stable_tag(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    assert registry.cmd_channel() == 0
    got = outputs(out)
    assert (got["environment"], got["version"], got["pep440"], got["component"]) == ("pypi", "1.2.3", "1.2.3", "pkg")


def test_channel_for_an_rc_tag(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    registry.cmd_channel()
    assert outputs(out)["environment"] == "pypi-rc"
    assert outputs(out)["pep440"] == "1.2.3rc1"
    monkeypatch.setenv("CIWF_REGISTRY", "npm")
    registry.cmd_channel()
    assert outputs(out)["dist-tag"] == "next"


def test_channel_none_for_an_rc_fails(fams, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", "bare-v1.2.3-rc.1")
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    for reg in ("pypi", "npm"):
        monkeypatch.setenv("CIWF_REGISTRY", reg)
        with pytest.raises(CiwfError, match=f"publishes no RC to {reg}; set channels.{reg}"):
            registry.cmd_channel()


def test_crates_refuses_an_rc_and_takes_stable(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "crates")
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.setenv("CIWF_TAG", RC)
    with pytest.raises(CiwfError, match="publishes no RC to crates"):
        registry.cmd_channel()
    monkeypatch.setenv("CIWF_TAG", STABLE)
    registry.cmd_channel()
    assert outputs(out)["environment"] == "crates"


def test_component_must_match_the_tag(fams, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "npm")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_COMPONENT", "bare")
    with pytest.raises(CiwfError, match="belongs to 'pkg'"):
        registry.cmd_channel()


def test_dist_tag_rules(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "npm")
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DIST_TAG", "latest")
    with pytest.raises(CiwfError, match="never publishes to dist-tag latest"):
        registry.cmd_channel()
    monkeypatch.setenv("CIWF_DIST_TAG", "1.2.3")
    with pytest.raises(CiwfError, match="not a valid npm tag"):
        registry.cmd_channel()
    monkeypatch.setenv("CIWF_DIST_TAG", "beta")  # not the component's channel
    with pytest.raises(CiwfError, match="conflicts with the channel .* 'next'"):
        registry.cmd_channel()
    monkeypatch.setenv("CIWF_DIST_TAG", "next")
    registry.cmd_channel()
    assert outputs(out)["dist-tag"] == "next"
    monkeypatch.setenv("CIWF_TAG", STABLE)  # a stable tag goes to latest only
    monkeypatch.setenv("CIWF_DIST_TAG", "next")
    with pytest.raises(CiwfError, match="conflicts with the channel .* 'latest'"):
        registry.cmd_channel()
    monkeypatch.setenv("CIWF_DIST_TAG", "latest")
    registry.cmd_channel()
    assert outputs(out)["dist-tag"] == "latest"


def test_environment_claim_is_checked_on_a_real_run(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/token")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "x")
    seen = []

    def fake(audience: str) -> str:
        seen.append(audience)
        return jwt({"environment": "pypi"})

    monkeypatch.setattr(registry, "fetch_id_token", fake)
    with pytest.raises(CiwfError, match="from environment 'pypi-rc', but this job runs in 'pypi'"):
        registry.cmd_channel()
    assert seen == ["ciwf-registry-check"]
    monkeypatch.setattr(registry, "fetch_id_token", lambda a: jwt({"environment": "pypi-rc"}))
    assert registry.cmd_channel() == 0


def real_run(monkeypatch, claims: dict | None):
    """A real run with OIDC credentials whose token carries `claims`."""
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DRY_RUN", "false")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/token")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "x")
    monkeypatch.setattr(registry, "fetch_id_token", lambda a: jwt(claims or {}))


def test_environment_claim_is_skipped_on_a_dry_run(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setattr(registry, "fetch_id_token", lambda a: pytest.fail("no token needed"))
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    for setting in ("auto", "none"):
        monkeypatch.setenv("CIWF_ENVIRONMENT", setting)
        assert registry.cmd_channel() == 0
    assert outputs(out)["dry-run"] == "true"
    monkeypatch.setenv("CIWF_ENVIRONMENT", "release")  # a named environment is not checked either
    assert registry.cmd_channel() == 0
    assert outputs(out)["environment"] == "release"


def test_environment_defaults_to_auto_when_unset(fams, out, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.delenv("CIWF_ENVIRONMENT", raising=False)
    assert registry.cmd_channel() == 0
    assert outputs(out)["environment"] == "pypi-rc"


@pytest.mark.parametrize("bad", ["", "   ", "re lease", "-release", "release/x", "x" * 256])
def test_a_malformed_environment_name_fails(fams, monkeypatch, bad):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.setenv("CIWF_ENVIRONMENT", bad)
    with pytest.raises(CiwfError, match="environment must be auto, none or an environment name"):
        registry.cmd_channel()


def test_a_named_environment_needs_that_claim(fams, out, monkeypatch):
    real_run(monkeypatch, {"environment": "release"})
    monkeypatch.setenv("CIWF_ENVIRONMENT", "release")
    assert registry.cmd_channel() == 0
    assert outputs(out)["environment"] == "release"
    real_run(monkeypatch, {"environment": "pypi-rc"})  # the auto environment does not satisfy a name
    with pytest.raises(CiwfError, match="from environment 'release', but this job runs in 'pypi-rc'"):
        registry.cmd_channel()
    real_run(monkeypatch, {})
    with pytest.raises(CiwfError, match="runs in 'no environment'; set `environment: release`"):
        registry.cmd_channel()


@pytest.mark.parametrize("name", ["pypi", "PyPI"])
@pytest.mark.parametrize("dry_run", ["true", "false"])
def test_a_candidate_never_names_the_stable_pypi_environment(fams, out, monkeypatch, name, dry_run):
    real_run(monkeypatch, {"environment": name})
    monkeypatch.setenv("CIWF_DRY_RUN", dry_run)
    monkeypatch.setenv("CIWF_ENVIRONMENT", name)
    with pytest.raises(CiwfError, match="never publishes from the stable environment 'pypi'"):
        registry.cmd_channel()


def test_a_stable_tag_may_name_the_pypi_environment(fams, out, monkeypatch):
    real_run(monkeypatch, {"environment": "pypi"})
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_ENVIRONMENT", "pypi")
    assert registry.cmd_channel() == 0


def test_a_real_run_needs_the_oidc_request_credentials(fams, out, monkeypatch):
    real_run(monkeypatch, {})
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL")
    for setting in ("auto", "none"):
        monkeypatch.setenv("CIWF_ENVIRONMENT", setting)
        with pytest.raises(CiwfError, match="id-token: write"):
            registry.cmd_channel()
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/token")
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    with pytest.raises(CiwfError, match="id-token: write"):
        registry.cmd_channel()


def test_environment_none_needs_a_token_without_an_environment_claim(fams, out, monkeypatch):
    real_run(monkeypatch, {"sub": "repo:o/r"})
    monkeypatch.setenv("CIWF_ENVIRONMENT", "none")
    assert registry.cmd_channel() == 0
    assert outputs(out)["dry-run"] == "false"
    real_run(monkeypatch, {"environment": "pypi"})  # an RC job misplaced in `pypi`
    with pytest.raises(CiwfError, match="runs in environment 'pypi'"):
        registry.cmd_channel()
    real_run(monkeypatch, {"environment": None})  # a present but null claim is not "no environment"
    with pytest.raises(CiwfError, match="runs in environment 'None'"):
        registry.cmd_channel()


def test_environment_auto_needs_the_claim(fams, out, monkeypatch):
    real_run(monkeypatch, {})  # no environment claim
    monkeypatch.setenv("CIWF_ENVIRONMENT", "auto")
    with pytest.raises(CiwfError, match="runs in 'no environment'"):
        registry.cmd_channel()


@pytest.mark.parametrize(("raw", "want"), [("true", True), ("true ", True), (" false\n", False), ("false", False)])
def test_dry_run_is_parsed_after_trimming(monkeypatch, raw, want):
    monkeypatch.setenv("CIWF_DRY_RUN", raw)
    assert registry.parse_dry_run() is want


@pytest.mark.parametrize("raw", ["", "True", "yes", "1", "truee"])
def test_dry_run_is_strict(monkeypatch, raw):
    monkeypatch.setenv("CIWF_DRY_RUN", raw)
    with pytest.raises(CiwfError, match="exactly true or false"):
        registry.parse_dry_run()


def test_dry_run_is_false_when_unset(monkeypatch):
    monkeypatch.delenv("CIWF_DRY_RUN", raising=False)
    assert registry.parse_dry_run() is False


def test_a_padded_dry_run_value_reaches_the_step_output_canonical(fams, out, monkeypatch):
    """`true ` is a dry run for the check and for the output the upload step is gated on."""
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_DRY_RUN", "true ")
    monkeypatch.setattr(registry, "fetch_id_token", lambda a: pytest.fail("a dry run mints no token"))
    assert registry.cmd_channel() == 0
    assert outputs(out)["dry-run"] == "true"
    monkeypatch.setenv("CIWF_DRY_RUN", "maybe")
    with pytest.raises(CiwfError, match="exactly true or false"):
        registry.cmd_channel()


def test_pypi_repository_is_validated(fams, monkeypatch):
    monkeypatch.setenv("CIWF_REGISTRY", "pypi")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    monkeypatch.setenv("CIWF_REPOSITORY", "elsewhere")
    with pytest.raises(CiwfError, match="pypi or testpypi"):
        registry.cmd_channel()


# --- pypi-verify -------------------------------------------------------------------------------


def make_wheel(
    path: Path, name="ciwf_pubfix", version="1.2.3rc1", tag="py3-none-any", meta_name=None, meta_version=None, wheel_tag=None
):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            f"{name}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {meta_name or name}\nVersion: {meta_version or version}\n",
        )
        z.writestr(f"{name}-{version}.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {wheel_tag or tag}\n")


def make_sdist(path: Path, name="ciwf_pubfix", version="1.2.3rc1", meta_version=None):
    pkg_info = path.parent / "PKG-INFO"
    pkg_info.write_text(f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {meta_version or version}\n")
    with tarfile.open(path, "w:gz") as t:
        t.add(pkg_info, arcname=f"{name}-{version}/PKG-INFO")
    pkg_info.unlink()


@pytest.fixture
def dist(fams, tmp_path: Path, out, monkeypatch) -> Path:
    (tmp_path / "assets.txt").write_text(
        "# the distributions\nciwf_pubfix-{pep440}-py3-none-any.whl\nciwf_pubfix-{pep440}.tar.gz\nSHA256SUMS\n"
    )
    d = tmp_path / "dist"
    d.mkdir()
    make_wheel(d / "ciwf_pubfix-1.2.3rc1-py3-none-any.whl")
    make_sdist(d / "ciwf_pubfix-1.2.3rc1.tar.gz")
    monkeypatch.setenv("CIWF_DIST_DIR", str(d))
    monkeypatch.setenv("CIWF_TAG", RC)
    return d


def test_pypi_verify_passes_and_outputs_urls(dist, out):
    assert registry.cmd_pypi_verify() == 0
    assert json.loads(outputs(out)["urls"]) == ["https://pypi.org/project/ciwf-pubfix/1.2.3rc1/"]


def test_pypi_verify_testpypi_urls(dist, out, monkeypatch):
    monkeypatch.setenv("CIWF_REPOSITORY", "testpypi")
    registry.cmd_pypi_verify()
    assert json.loads(outputs(out)["urls"]) == ["https://test.pypi.org/project/ciwf-pubfix/1.2.3rc1/"]


def test_pypi_verify_ignores_the_uv_marker(dist):
    (dist / ".gitignore").write_text("*\n")
    assert registry.cmd_pypi_verify() == 0


def test_pypi_verify_rejects_an_extra_file(dist):
    (dist / "stray-1.0-py3-none-any.whl").write_bytes(b"")
    with pytest.raises(CiwfError, match="verify-metadata failed"):
        registry.cmd_pypi_verify()


def test_pypi_verify_rejects_a_missing_sdist(dist):
    (dist / "ciwf_pubfix-1.2.3rc1.tar.gz").unlink()
    with pytest.raises(CiwfError, match="verify-metadata failed"):
        registry.cmd_pypi_verify()


def test_pypi_verify_rejects_a_misnamed_wheel(dist, capsys):
    (dist / "ciwf_pubfix-1.2.3rc1-py3-none-any.whl").rename(dist / "ciwf_pubfix-1.2.3rc1-py3-none-manylinux_2_17_x86_64.whl")
    with pytest.raises(CiwfError):
        registry.cmd_pypi_verify()
    assert "are exactly" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"meta_name": "other"}, "metadata Name is 'other'"),
        ({"meta_version": "1.2.4"}, "metadata Version is '1.2.4'"),
        ({"wheel_tag": "py3-none-win_amd64"}, "WHEEL tags"),
    ],
)
def test_pypi_verify_reads_the_wheel_metadata(dist, capsys, kwargs, message):
    make_wheel(dist / "ciwf_pubfix-1.2.3rc1-py3-none-any.whl", **kwargs)
    with pytest.raises(CiwfError):
        registry.cmd_pypi_verify()
    assert message in capsys.readouterr().out


def test_pypi_verify_reads_the_sdist_metadata(dist, capsys):
    make_sdist(dist / "ciwf_pubfix-1.2.3rc1.tar.gz", meta_version="9.9.9")
    with pytest.raises(CiwfError):
        registry.cmd_pypi_verify()
    assert "metadata Version is '9.9.9'" in capsys.readouterr().out


def test_pypi_verify_normalises_the_name(dist):
    make_wheel(dist / "ciwf_pubfix-1.2.3rc1-py3-none-any.whl", meta_name="CIWF.pubfix")
    assert registry.cmd_pypi_verify() == 0


def test_pypi_verify_expands_compressed_tags(dist, tmp_path):
    (tmp_path / "assets.txt").write_text("ciwf_pubfix-{pep440}-py2.py3-none-any.whl\nciwf_pubfix-{pep440}.tar.gz\n")
    (dist / "ciwf_pubfix-1.2.3rc1-py3-none-any.whl").unlink()
    make_wheel(dist / "ciwf_pubfix-1.2.3rc1-py2.py3-none-any.whl", wheel_tag="py2-none-any\nTag: py3-none-any")
    assert registry.cmd_pypi_verify() == 0


def test_pypi_verify_off_skips_the_checks(dist, out, monkeypatch):
    (dist / "ciwf_pubfix-1.2.3rc1.tar.gz").unlink()
    monkeypatch.setenv("CIWF_VERIFY", "false")
    assert registry.cmd_pypi_verify() == 0
    assert json.loads(outputs(out)["urls"]) == ["https://pypi.org/project/ciwf-pubfix/1.2.3rc1/"]


def test_pypi_verify_needs_a_distribution_in_the_asset_list(dist, tmp_path):
    (tmp_path / "assets.txt").write_text("SHA256SUMS\nother-{version}-x86_64-unknown-linux-gnu.tar.gz\n")
    with pytest.raises(CiwfError, match="lists no Python distribution"):
        registry.cmd_pypi_verify()


MIXED = """\
ciwf_pubfix-{pep440}-py3-none-any.whl
ciwf_pubfix-{pep440}.tar.gz
ciwf_pubfix-cli-{version}-x86_64-unknown-linux-gnu.tar.gz
ciwf_pubfix-cli-{version}-aarch64-apple-darwin.tar.gz
SHA256SUMS
"""


def test_pypi_verify_ignores_other_assets_of_the_release(dist, tmp_path, out):
    """A Rust archive in the inventory is not an sdist, and need not be in dist-dir."""
    (tmp_path / "assets.txt").write_text(MIXED)
    assert registry.cmd_pypi_verify() == 0
    assert json.loads(outputs(out)["urls"]) == ["https://pypi.org/project/ciwf-pubfix/1.2.3rc1/"]


def test_pypi_verify_refuses_a_rust_archive_in_dist_dir(dist, tmp_path):
    (tmp_path / "assets.txt").write_text(MIXED)
    (dist / "ciwf_pubfix-cli-1.2.3-rc.1-x86_64-unknown-linux-gnu.tar.gz").write_bytes(b"")
    with pytest.raises(CiwfError, match="verify-metadata failed"):
        registry.cmd_pypi_verify()


def test_pypi_verify_takes_several_packages(dist, tmp_path, out, capsys):
    (tmp_path / "assets.txt").write_text(
        "ciwf_pubfix-{pep440}-py3-none-any.whl\nciwf_pubfix-{pep440}.tar.gz\n"
        "second_pkg-{pep440}-py3-none-any.whl\nsecond_pkg-{pep440}.tar.gz\nSHA256SUMS\n"
    )
    make_wheel(dist / "second_pkg-1.2.3rc1-py3-none-any.whl", name="second_pkg")
    make_sdist(dist / "second_pkg-1.2.3rc1.tar.gz", name="second_pkg")
    assert registry.cmd_pypi_verify() == 0
    assert json.loads(outputs(out)["urls"]) == [
        "https://pypi.org/project/ciwf-pubfix/1.2.3rc1/",
        "https://pypi.org/project/second-pkg/1.2.3rc1/",
    ]
    make_sdist(dist / "second_pkg-1.2.3rc1.tar.gz", name="second_pkg", meta_version="9.9.9")  # each package is checked
    with pytest.raises(CiwfError):
        registry.cmd_pypi_verify()
    assert "second_pkg-1.2.3rc1.tar.gz: metadata Version is '9.9.9'" in capsys.readouterr().out


def test_pypi_verify_python_packages_names_an_sdist_only_package(dist, tmp_path, out, monkeypatch):
    (tmp_path / "assets.txt").write_text("sdistonly-{pep440}.tar.gz\nSHA256SUMS\n")
    for f in dist.iterdir():
        f.unlink()
    make_sdist(dist / "sdistonly-1.2.3rc1.tar.gz", name="sdistonly")
    with pytest.raises(CiwfError, match="lists no Python distribution"):
        registry.cmd_pypi_verify()
    monkeypatch.setenv("CIWF_PYTHON_PACKAGES", "SdistOnly")
    assert registry.cmd_pypi_verify() == 0
    assert json.loads(outputs(out)["urls"]) == ["https://pypi.org/project/sdistonly/1.2.3rc1/"]
    monkeypatch.setenv("CIWF_PYTHON_PACKAGES", "sdistonly\nabsent")
    with pytest.raises(CiwfError, match=r"python-packages names \['absent'\]"):
        registry.cmd_pypi_verify()


def test_declared_distributions_needs_the_pep440_version():
    listed = ["a-1.2.3rc1-py3-none-any.whl", "a-1.2.3rc1.tar.gz", "a-1.2.3rc1-x86_64.tar.gz", "a-src.tar.gz"]
    assert registry.declared_distributions(listed, "1.2.3rc1", []) == ["a-1.2.3rc1-py3-none-any.whl", "a-1.2.3rc1.tar.gz"]


def test_a_stale_sdist_of_a_known_package_is_an_error_not_skipped():
    listed = ["a-1.2.3rc1-py3-none-any.whl", "a-9.9.9.tar.gz"]
    with pytest.raises(CiwfError, match=r"sdist a-9\.9\.9\.tar\.gz for package a, but the tag's version is 1\.2\.3rc1"):
        registry.declared_distributions(listed, "1.2.3rc1", [])


def test_pypi_verify_refuses_a_channelless_rc(dist, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", "bare-v1.2.3-rc.1")
    with pytest.raises(CiwfError, match="publishes no RC to pypi"):
        registry.cmd_pypi_verify()


# --- npm ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("npm", "node", "ok"),
    [("11.5.1", "22.14.0", True), ("11.6.2", "v24.1.0", True), ("10.9.0", "v24.1.0", False), ("11.5.1", "v20.9.0", False)],
)
def test_npm_check(monkeypatch, npm, node, ok):
    monkeypatch.setattr(registry, "tool_output", lambda cmd: npm if cmd[0] == "npm" else node)
    if ok:
        assert registry.cmd_npm_check() == 0
    else:
        with pytest.raises(CiwfError, match="is older than"):
            registry.cmd_npm_check()


def npm_env(monkeypatch, tmp_path, version="1.2.3-rc.1", packages="pkgdir", rel="pkgdir"):
    d = tmp_path / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "package.json").write_text(json.dumps({"name": "demo", "version": version}))
    monkeypatch.setenv("CIWF_REGISTRY", "npm")
    monkeypatch.setenv("CIWF_TAG", RC)
    monkeypatch.setenv("CIWF_PACKAGES", packages)
    calls: list[list[str]] = []
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: calls.append(cmd) or 0)
    return calls


def test_npm_publish_dry_run_on_a_candidate(fams, out, tmp_path, monkeypatch):
    calls = npm_env(monkeypatch, tmp_path)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    assert registry.cmd_npm_publish() == 0
    assert calls == [["npm", "publish", str(tmp_path / "pkgdir"), "--access", "public", "--tag", "next", "--dry-run"]]
    assert outputs(out)["published"] == "[]"  # a dry run publishes nothing
    assert json.loads(outputs(out)["planned"])[0]["dist-tag"] == "next"


def test_npm_publish_provenance_only_when_asked(fams, out, tmp_path, monkeypatch):
    calls = npm_env(monkeypatch, tmp_path)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    monkeypatch.setenv("CIWF_PROVENANCE", "true")
    registry.cmd_npm_publish()
    assert calls[0] == ["npm", "publish", str(tmp_path / "pkgdir"), "--access", "public", "--tag", "next", "--provenance"]
    assert json.loads(outputs(out)["published"]) == json.loads(outputs(out)["planned"])
    assert len(json.loads(outputs(out)["published"])) == 1


DEST = registry.Destination("https://registry.example/", ())
WRITE = registry.Destination("https://write.example/", ("@acme",))


def stable_npm(monkeypatch, tmp_path, latest, protect="true", found=True):
    calls = npm_env(monkeypatch, tmp_path, version="1.2.3")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_PROTECT_LATEST", protect)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    monkeypatch.setattr(registry, "npm_registry", lambda meta, name: DEST)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(registry, "npm_latest", lambda n, url: seen.append((n, url)) or registry.LatestRead(found, latest))
    return calls, seen


@pytest.mark.parametrize("latest", [None, "1.2.2", "0.9.0", "1.2.3-rc.4", "1.2.2+build.7"])  # None: only `next` is tagged
def test_protect_latest_lets_a_higher_version_through(fams, out, tmp_path, monkeypatch, latest):
    calls, seen = stable_npm(monkeypatch, tmp_path, latest)
    registry.cmd_npm_publish()
    assert seen == [("demo", DEST)]
    assert calls == [["npm", "publish", str(tmp_path / "pkgdir"), "--access", "public", "--tag", "latest"]]


@pytest.mark.parametrize("latest", ["1.3.0", "2.0.0-rc.1", "1.2.4+build.1"])
@pytest.mark.parametrize("dry_run", ["true", "false"])
def test_protect_latest_refuses_to_move_latest_backward(fams, tmp_path, monkeypatch, dry_run, latest):
    calls, _ = stable_npm(monkeypatch, tmp_path, latest)
    monkeypatch.setenv("CIWF_DRY_RUN", dry_run)
    with pytest.raises(CiwfError, match=f"dist-tag latest is {re.escape(latest)}, higher than 1.2.3"):
        registry.cmd_npm_publish()
    assert calls == []


def test_protect_latest_is_off_by_default(fams, out, tmp_path, monkeypatch):
    calls, seen = stable_npm(monkeypatch, tmp_path, "1.3.0")
    monkeypatch.delenv("CIWF_PROTECT_LATEST")
    registry.cmd_npm_publish()
    assert seen == []
    assert calls == [["npm", "publish", str(tmp_path / "pkgdir"), "--access", "public", "--tag", "latest"]]


def test_protect_latest_skips_a_published_version(fams, out, tmp_path, monkeypatch):
    calls, seen = stable_npm(monkeypatch, tmp_path, "1.3.0")
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: True)
    registry.cmd_npm_publish()
    assert (seen, calls) == ([], [])


def test_protect_latest_skips_a_candidate(fams, out, tmp_path, monkeypatch):
    npm_env(monkeypatch, tmp_path)
    monkeypatch.setenv("CIWF_PROTECT_LATEST", "true")
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    monkeypatch.setattr(registry, "npm_latest", lambda n, url: pytest.fail("a candidate goes to next; latest stays"))
    assert registry.cmd_npm_publish() == 0


@pytest.mark.parametrize("access", ["public", "restricted"])
def test_protect_latest_refuses_an_e404_without_first_publish(fams, tmp_path, monkeypatch, access):
    """An E404 is a new package or one this run cannot read; the requested access does not tell which."""
    calls, _ = stable_npm(monkeypatch, tmp_path, None, found=False)
    monkeypatch.setenv("CIWF_ACCESS", access)
    with pytest.raises(CiwfError, match="Set first-publish to true"):
        registry.cmd_npm_publish()
    assert calls == []


def test_protect_latest_first_publish_accepts_an_e404(fams, out, tmp_path, monkeypatch):
    calls, _ = stable_npm(monkeypatch, tmp_path, None, found=False)
    monkeypatch.setenv("CIWF_FIRST_PUBLISH", "true")
    registry.cmd_npm_publish()
    assert calls == [["npm", "publish", str(tmp_path / "pkgdir"), "--access", "public", "--tag", "latest"]]


def test_protect_latest_first_publish_still_refuses_a_higher_latest(fams, tmp_path, monkeypatch):
    calls, _ = stable_npm(monkeypatch, tmp_path, "1.3.0")
    monkeypatch.setenv("CIWF_FIRST_PUBLISH", "true")
    with pytest.raises(CiwfError, match="higher than 1.2.3"):
        registry.cmd_npm_publish()
    assert calls == []


def test_npm_publish_skips_a_published_version(fams, out, tmp_path, monkeypatch):
    calls = npm_env(monkeypatch, tmp_path)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: True)
    registry.cmd_npm_publish()
    assert calls == []
    assert outputs(out)["published"] == "[]"
    assert outputs(out)["planned"] == "[]"


def test_npm_publish_requires_the_stamped_version(fams, tmp_path, monkeypatch):
    npm_env(monkeypatch, tmp_path, version="0.1.0")
    with pytest.raises(CiwfError, match="run version-stamp"):
        registry.cmd_npm_publish()


def test_npm_publish_reads_a_tarball(fams, out, tmp_path, monkeypatch):
    calls = npm_env(monkeypatch, tmp_path, packages="demo.tgz")
    src = tmp_path / "package.json"
    src.write_text(json.dumps({"name": "demo", "version": "1.2.3-rc.1"}))
    with tarfile.open(tmp_path / "demo.tgz", "w:gz") as t:
        t.add(src, arcname="package/package.json")
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    registry.cmd_npm_publish()
    assert calls[0][2] == str(tmp_path / "demo.tgz")


def test_npm_publish_publishes_the_tarball_package_contents_checked(fams, out, tmp_path, monkeypatch):
    """package-contents block packs a directory with its scripts; publish ships that tarball, and the outputs keep
    the packages entry as given."""
    calls = npm_env(monkeypatch, tmp_path)
    src = tmp_path / "package.json"
    src.write_text(json.dumps({"name": "demo", "version": "1.2.3-rc.1"}))
    with tarfile.open(tmp_path / "demo-1.2.3-rc.1.tgz", "w:gz") as t:
        t.add(src, arcname="package/package.json")
    monkeypatch.setenv("CIWF_PACKED", json.dumps({"pkgdir": str(tmp_path / "demo-1.2.3-rc.1.tgz")}))
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    registry.cmd_npm_publish()
    assert calls == [["npm", "publish", str(tmp_path / "demo-1.2.3-rc.1.tgz"), "--access", "public", "--tag", "next"]]
    assert json.loads(outputs(out)["planned"])[0]["path"] == "pkgdir"


@pytest.mark.parametrize(
    ("spec", "rel"), [("packages/web", "packages/web"), ("pkgdir", "pkgdir"), ("./packages/web/", "packages/web")]
)
def test_npm_publish_passes_an_absolute_path(fams, out, tmp_path, monkeypatch, spec, rel):
    """npm reads `packages/web` as a git spec and `pkgdir` as a registry name; an absolute path is a folder."""
    calls = npm_env(monkeypatch, tmp_path, packages=spec, rel=rel)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    registry.cmd_npm_publish()
    assert calls[0][2] == str(tmp_path / rel)
    assert Path(calls[0][2]).is_absolute()
    assert json.loads(outputs(out)["planned"])[0]["path"] == spec


def test_npm_publish_rejects_bad_input(fams, tmp_path, monkeypatch):
    npm_env(monkeypatch, tmp_path, packages="missing")
    with pytest.raises(CiwfError, match="not a directory"):
        registry.cmd_npm_publish()
    monkeypatch.setenv("CIWF_PACKAGES", "")
    with pytest.raises(CiwfError, match="packages is empty"):
        registry.cmd_npm_publish()


def test_npm_publish_refuses_when_npm_fails(fams, tmp_path, monkeypatch):
    npm_env(monkeypatch, tmp_path)
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: False)
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: 1)
    with pytest.raises(CiwfError, match="npm publish of demo@1.2.3-rc.1 failed"):
        registry.cmd_npm_publish()


def test_npm_has_version(monkeypatch):
    class R:
        def __init__(self, code, out="", err=""):
            self.returncode, self.stdout, self.stderr = code, out, err

    answers = iter([R(0, "1.0.0\n"), R(0, ""), R(1, "", "npm error code E404"), R(1, "", "npm error code EAI_AGAIN")])
    monkeypatch.setattr(registry.subprocess, "run", lambda *a, **k: next(answers))
    assert registry.npm_has_version("x", "1.0.0") is True
    assert registry.npm_has_version("x", "1.0.0") is False
    assert registry.npm_has_version("x", "1.0.0") is False
    with pytest.raises(CiwfError, match="npm view x@1.0.0 failed"):
        registry.npm_has_version("x", "1.0.0")


class NpmResult:
    def __init__(self, code, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


E404_JSON = '{"error": {"code": "E404", "summary": "Not Found"}}'


TAGS_LATEST_AND_NEXT = "latest: 1.3.0\nnext: 2.0.0-rc.1\n"


@pytest.mark.parametrize(
    ("result", "want"),
    [
        (NpmResult(0, TAGS_LATEST_AND_NEXT), registry.LatestRead(True, "1.3.0")),
        (NpmResult(0, "next: 2.0.0-rc.1\n"), registry.LatestRead(True, None)),  # a valid map without latest
        (NpmResult(1, E404_JSON, "npm error code E404"), registry.LatestRead(False, None)),
    ],
)
def test_npm_latest_reads_the_registry_dist_tags(monkeypatch, result, want):
    """`npm view` overlays a manifest's own `dist-tags`; `npm dist-tag ls` prints the registry's map."""
    seen = []
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: seen.append(cmd) or result)
    assert registry.npm_latest("demo", DEST) == want
    (cmd,) = seen
    assert cmd[:4] == ["npm", "dist-tag", "ls", "demo"]
    assert cmd[-2:] == ["--registry", "https://registry.example/"]


@pytest.mark.parametrize(
    "result",
    [
        NpmResult(1, '{"error": {"code": "EAI_AGAIN"}}', "npm error code EAI_AGAIN demo404"),
        NpmResult(1, '{"error": {"summary": "No dist-tags found for demo"}}', "npm error"),
        NpmResult(1, "", "npm error 404 in a log line without JSON"),
        NpmResult(0, ""),
        NpmResult(0, "\n"),
        NpmResult(0, "not a tag line\n"),
        NpmResult(0, '{"latest": "1.0.0"}'),
        NpmResult(0, "latest: 1.0.0\nnext:\n"),
        NpmResult(0, "latest: invalid (1.0.0)\n"),
        NpmResult(0, "latest: 1.0.0-\n"),
        NpmResult(0, "latest: 1.0.0"),  # no final newline: the output was cut
        NpmResult(0, "latest: 1.0.0\nlatest: 9.9.9\n"),  # a tag name with a line break can print as a second latest
        NpmResult(0, "next: nonsense\n"),  # a malformed answer is no proof that latest is absent
        NpmResult(0, "latest: 1.0.0\nnext: nonsense\n"),  # every version is checked, not only latest
        NpmResult(0, "latest: 1.0.0\n\nnext: 2.0.0-rc.1\n"),
        NpmResult(0, "latest: 1.0.0\r\n"),
        NpmResult(0, "latest:  1.0.0\n"),
        NpmResult(0, " latest: 1.0.0\n"),
    ],
)
def test_npm_latest_fails_unless_npm_gives_a_tag_map_or_e404(monkeypatch, result):
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: result)
    with pytest.raises(CiwfError, match=r"npm dist-tag ls demo|not a SemVer"):
        registry.npm_latest("demo", DEST)


def test_npm_latest_reads_through_an_empty_cache_of_its_own(monkeypatch, tmp_path):
    """npm answers from a stale cache when the network fails; an empty cache turns that into an error."""
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "caller-cache"))
    (tmp_path / "caller-cache").mkdir()
    (tmp_path / "caller-cache" / "primed-with-old-latest").write_text("1.0.0")
    seen = []

    def run(cmd, **kwargs):
        cache = Path(cmd[cmd.index("--cache") + 1])
        seen.append((cache, list(cache.iterdir()) if cache.is_dir() else None))
        return NpmResult(0, "latest: 1.0.0\n")

    monkeypatch.setattr(registry.subprocess, "run", run)
    registry.npm_latest("demo", DEST)
    registry.npm_latest("demo", DEST)
    (first, listing), (second, _) = seen
    assert listing == []
    assert first != tmp_path / "caller-cache"
    assert first != second
    assert not first.exists()  # removed again


@pytest.mark.parametrize(
    ("scopes", "want"),
    [
        (("@acme",), ["--registry", "https://write.example/", "--@acme:registry=https://write.example/"]),
        (
            ("@acme", "@build"),
            [
                "--registry",
                "https://write.example/",
                "--@acme:registry=https://write.example/",
                "--@build:registry=https://write.example/",
            ],
        ),
        ((), ["--registry", "https://write.example/"]),
    ],
)
def test_npm_latest_pins_the_scoped_registries(monkeypatch, scopes, want):
    """`--registry` loses to a configured `@scope:registry`, so a read mirror there would answer instead."""
    seen = []
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: seen.append(cmd) or NpmResult(0, "latest: 1.0.0\n"))
    registry.npm_latest("demo", registry.Destination("https://write.example/", scopes))
    assert seen[0][-len(want) :] == want


@pytest.mark.parametrize(
    "text",
    ["invalid (1.0.0)", "v1.0.0", "1.0", "01.0.0", "1.0.0 ", "1.0.0\n", "1.0.0-", "latest", "", "1\u0662.0.0", "1.0.0-\u0662a"],
)
def test_semver_core_refuses_text_that_is_not_a_version(text):
    with pytest.raises(CiwfError, match="not a SemVer version"):
        registry.semver_core(text)


@pytest.mark.parametrize(
    ("text", "want"),
    [("1.2.3", (1, 2, 3)), ("10.0.0-rc.1", (10, 0, 0)), ("1.2.3+build.5", (1, 2, 3)), ("0.0.1-0.a-b+x.y", (0, 0, 1))],
)
def test_semver_core_reads_a_whole_version(text, want):
    assert registry.semver_core(text) == want


@pytest.mark.parametrize(
    ("name", "meta", "config", "want"),
    [
        (
            "@acme/demo",
            {"publishConfig": {"@acme:registry": "https://write.example/", "registry": "https://x/"}},
            {},
            "https://write.example/",
        ),
        (  # a configured scoped registry beats publishConfig.registry, as in npm's pickRegistry
            "@acme/demo",
            {"publishConfig": {"registry": "https://npm.pkg.example/"}},
            {"@acme:registry": "https://scoped/"},
            "https://scoped/",
        ),
        (
            "@acme/demo",
            {"publishConfig": {"registry": "https://npm.pkg.example/"}},
            {"registry": "https://default/"},
            "https://npm.pkg.example/",
        ),
        ("@acme/demo", {}, {"@acme:registry": "https://scoped/", "registry": "https://default/"}, "https://scoped/"),
        (
            "demo",
            {"publishConfig": {"@acme:registry": "https://write.example/"}},
            {"registry": "https://default/"},
            "https://default/",
        ),
        ("@acme/demo", {}, {"registry": "https://default/"}, "https://default/"),
    ],
)
def test_npm_registry_follows_npm_precedence(monkeypatch, name, meta, config, want):
    monkeypatch.setattr(registry, "npm_config", lambda key: config.get(key))
    assert registry.npm_registry(meta, name).url == want


def test_npm_registry_returns_the_scope_publish_uses(monkeypatch):
    """.npmrc `scope=@read` loses to publishConfig `scope=@write`; the read must repeat the one publish uses."""
    config = {"scope": "@read", "@read:registry": "https://read-mirror/", "@write:registry": "https://write/"}
    monkeypatch.setattr(registry, "npm_config", lambda key: config.get(key))
    dest = registry.npm_registry({"publishConfig": {"scope": "@write"}}, "demo")
    assert dest == registry.Destination("https://write/", ("@write",), "@write")
    assert "--scope=@write" in registry.registry_flags(dest)


def test_npm_reads_set_the_publish_default_scope(monkeypatch):
    seen = []
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: seen.append(cmd) or NpmResult(0, "latest: 1.0.0\n"))
    dest = registry.Destination("https://write/", ("@write",), "@write")
    registry.npm_latest("demo", dest)
    registry.npm_has_version("demo", "1.0.0", dest)
    assert all("--scope=@write" in cmd for cmd in seen) and len(seen) == 2


def test_npm_reads_leave_the_scope_alone_without_a_default_scope():
    assert not [f for f in registry.registry_flags(registry.Destination("https://write/", ())) if f.startswith("--scope")]


@pytest.mark.parametrize(
    ("name", "meta", "config", "want", "pinned"),
    [
        (  # the default scope's registry beats `registry` for a package whose own scope has none
            "@app/demo",
            {},
            {"scope": "@build", "@build:registry": "https://build/", "registry": "https://default/"},
            "https://build/",
            ("@app", "@build"),
        ),
        (  # ... and for an unscoped package
            "demo",
            {},
            {"scope": "build", "@build:registry": "https://build/", "registry": "https://default/"},
            "https://build/",
            ("@build",),
        ),
        (  # the package scope still comes first
            "@app/demo",
            {},
            {"scope": "@build", "@app:registry": "https://app/", "@build:registry": "https://build/"},
            "https://app/",
            ("@app", "@build"),
        ),
        (  # publishConfig can set the default scope
            "@app/demo",
            {"publishConfig": {"scope": "@build"}},
            {"@build:registry": "https://build/", "registry": "https://default/"},
            "https://build/",
            ("@app", "@build"),
        ),
        (  # a default scope without a registry changes nothing, and is still pinned
            "demo",
            {},
            {"scope": "@build", "registry": "https://default/"},
            "https://default/",
            ("@build",),
        ),
        ("@app/demo", {}, {"scope": "@app", "registry": "https://default/"}, "https://default/", ("@app",)),
    ],
)
def test_npm_registry_uses_the_default_scope_before_the_registry(monkeypatch, name, meta, config, want, pinned):
    """npm-registry-fetch pickRegistry: package scope, then the configured `scope`, then `registry`."""
    monkeypatch.setattr(registry, "npm_config", lambda key: config.get(key))
    assert registry.npm_registry(meta, name) == registry.Destination(
        want, pinned, pinned[-1] if "scope" in config or "scope" in meta.get("publishConfig", {}) else None
    )


@pytest.mark.parametrize(("out", "want"), [("undefined\n", None), ("\n", None), ("https://default/\n", "https://default/")])
def test_npm_config_reads_one_key(monkeypatch, out, want):
    seen = []
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: seen.append(cmd) or NpmResult(0, out))
    assert registry.npm_config("@acme:registry") == want
    assert seen == [["npm", "config", "get", "@acme:registry"]]


def test_protect_latest_reads_both_lookups_from_the_publish_registry(fams, out, tmp_path, monkeypatch):
    npm_env(monkeypatch, tmp_path, version="1.2.3")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    monkeypatch.setenv("CIWF_PROTECT_LATEST", "true")
    monkeypatch.setattr(registry, "npm_registry", lambda meta, name: WRITE)
    seen = []
    monkeypatch.setattr(registry, "npm_has_version", lambda n, v, url=None: seen.append(("has", url)) or False)
    monkeypatch.setattr(registry, "npm_latest", lambda n, url: seen.append(("latest", url)) or registry.LatestRead(True, "1.3.0"))
    with pytest.raises(CiwfError, match="higher than 1.2.3"):
        registry.cmd_npm_publish()
    assert seen == [("has", WRITE), ("latest", WRITE)]


def test_npm_has_version_takes_the_registry(monkeypatch):
    seen = []
    monkeypatch.setattr(registry.subprocess, "run", lambda cmd, **k: seen.append(cmd) or NpmResult(0, "1.0.0\n"))
    assert registry.npm_has_version("x", "1.0.0", registry.Destination("https://write.example/", ())) is True
    assert registry.npm_has_version("@acme/x", "1.0.0", WRITE) is True
    assert seen == [
        ["npm", "view", "x@1.0.0", "version", "--registry", "https://write.example/"],
        [
            "npm",
            "view",
            "@acme/x@1.0.0",
            "version",
            "--registry",
            "https://write.example/",
            "--@acme:registry=https://write.example/",
        ],
    ]


# --- crates ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "path"),
    [("a", "1/a"), ("ab", "2/ab"), ("abc", "3/a/abc"), ("serde", "se/rd/serde"), ("Tokio", "to/ki/tokio")],
)
def test_index_path(name, path):
    assert registry.index_path(name) == path


def test_crate_published_reads_the_sparse_index(monkeypatch):
    urls = []
    body = '{"name":"x","vers":"1.0.0","yanked":true}\n{"name":"x","vers":"1.1.0","yanked":false}\n'

    def fake(url):
        urls.append(url)
        return body if url.endswith("/x") else None

    monkeypatch.setattr(registry, "fetch_index", fake)
    assert registry.crate_published("x", "1.0.0") is True  # a yanked version still blocks a re-publish
    assert registry.crate_published("x", "2.0.0") is False
    assert registry.crate_published("unknown", "1.0.0") is False
    assert urls[0] == "https://index.crates.io/1/x"


def pkg(root: Path, name: str, version="1.2.3", deps=(), publish=None, rel=None):
    folder = root / (rel or name)
    return {
        "name": name,
        "version": version,
        "manifest_path": str(folder / "Cargo.toml"),
        "publish": publish,
        "dependencies": [{"name": d, "kind": kind} for d, kind in deps],
    }


@pytest.fixture
def workspace(fams, tmp_path: Path, out, monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("CIWF_REGISTRY", "crates")
    monkeypatch.setenv("CIWF_TAG", STABLE)
    packages = [
        pkg(tmp_path, "c", deps=[("b", None), ("serde", None)], rel="crates/c"),
        pkg(tmp_path, "b", deps=[("a", None)], rel="crates/b"),
        pkg(tmp_path, "a", deps=[("c", "dev")], rel="crates/a"),
        pkg(tmp_path, "internal", publish=[], rel="crates/internal"),
        pkg(tmp_path, "other", rel="elsewhere/other"),
    ]
    monkeypatch.setattr(registry, "cargo_metadata", lambda: {"packages": packages})
    monkeypatch.setattr(registry, "crate_published", lambda n, v: False)
    return tmp_path


def test_crates_plan_orders_by_dependency(workspace, out):
    assert registry.cmd_crates_plan() == 0
    got = outputs(out)
    assert json.loads(got["plan"]) == ["a", "b", "c"]
    assert got["todo"] == "true"


def test_crates_plan_skips_published_versions(workspace, out, monkeypatch):
    monkeypatch.setattr(registry, "crate_published", lambda n, v: n == "a")
    registry.cmd_crates_plan()
    assert json.loads(outputs(out)["plan"]) == ["b", "c"]


def test_crates_plan_with_nothing_left(workspace, out, monkeypatch):
    monkeypatch.setattr(registry, "crate_published", lambda n, v: True)
    registry.cmd_crates_plan()
    assert outputs(out) == {"plan": "[]", "todo": "false"}


def test_crates_plan_takes_a_list(workspace, out, monkeypatch):
    monkeypatch.setenv("CIWF_PACKAGES", "c\nb")
    registry.cmd_crates_plan()
    assert json.loads(outputs(out)["plan"]) == ["b", "c"]
    for bad in ("other", "internal", "nope"):
        monkeypatch.setenv("CIWF_PACKAGES", bad)
        with pytest.raises(CiwfError, match="not publishable workspace members"):
            registry.cmd_crates_plan()


def test_crates_plan_requires_the_tag_version(workspace, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", "pkg-v2.0.0")
    with pytest.raises(CiwfError, match="run version-stamp"):  # auto: no member is at 2.0.0
        registry.cmd_crates_plan()
    monkeypatch.setenv("CIWF_PACKAGES", "a")  # explicit stays strict
    with pytest.raises(CiwfError, match="run version-stamp"):
        registry.cmd_crates_plan()


def test_crates_plan_auto_keeps_the_members_at_the_tag_version(workspace, out, capsys, monkeypatch):
    packages = [
        pkg(workspace, "a", rel="crates/a"),
        pkg(workspace, "b", deps=[("a", None)], rel="crates/b"),
        pkg(workspace, "old", version="0.9.0", rel="crates/old"),
        pkg(workspace, "private", publish=["my-registry"], rel="crates/private"),
        pkg(workspace, "both", publish=["my-registry", "crates-io"], rel="crates/both"),
    ]
    monkeypatch.setattr(registry, "cargo_metadata", lambda: {"packages": packages})
    registry.cmd_crates_plan()
    assert json.loads(outputs(out)["plan"]) == ["a", "b", "both"]
    assert "::notice::crate old is 0.9.0, not the tag's 1.2.3; skipped" in capsys.readouterr().out
    monkeypatch.setenv("CIWF_PACKAGES", "a\nold")  # explicit: strict about versions
    with pytest.raises(CiwfError, match="crate old is 0.9.0"):
        registry.cmd_crates_plan()
    monkeypatch.setenv("CIWF_PACKAGES", "private")  # and about the registry
    with pytest.raises(CiwfError, match="not publishable workspace members"):
        registry.cmd_crates_plan()


def test_crates_plan_refuses_a_candidate(workspace, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", RC)
    with pytest.raises(CiwfError, match="publishes no RC to crates"):
        registry.cmd_crates_plan()


def test_crates_plan_detects_a_cycle(workspace, monkeypatch):
    packages = [pkg(workspace, "a", deps=[("b", None)], rel="crates/a"), pkg(workspace, "b", deps=[("a", None)], rel="crates/b")]
    monkeypatch.setattr(registry, "cargo_metadata", lambda: {"packages": packages})
    with pytest.raises(CiwfError, match="cycle"):
        registry.cmd_crates_plan()


def test_crates_plan_with_no_publishable_crate(workspace, monkeypatch):
    monkeypatch.setattr(registry, "cargo_metadata", lambda: {"packages": [pkg(workspace, "x", rel="other/x")]})
    with pytest.raises(CiwfError, match="no publishable crate"):
        registry.cmd_crates_plan()


def test_crates_publish_one_command_for_the_set(out, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: calls.append(cmd) or 0)
    monkeypatch.setenv("CIWF_PLAN", '["a", "b"]')
    monkeypatch.setenv("CIWF_DRY_RUN", "true")
    registry.cmd_crates_publish()
    assert calls == [["cargo", "publish", "--locked", "--registry", "crates-io", "-p", "a", "-p", "b", "--dry-run"]]
    assert outputs(out)["published"] == "[]"
    assert json.loads(outputs(out)["planned"]) == ["a", "b"]
    monkeypatch.setenv("CIWF_DRY_RUN", "false")
    registry.cmd_crates_publish()
    assert json.loads(outputs(out)["published"]) == ["a", "b"]


@pytest.mark.parametrize(("dry_run", "tail"), [("true", ["--no-verify", "--dry-run"]), ("false", ["--no-verify"])])
def test_crates_publish_no_verify(out, monkeypatch, dry_run, tail):
    calls: list[list[str]] = []
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: calls.append(cmd) or 0)
    monkeypatch.setenv("CIWF_PLAN", '["a"]')
    monkeypatch.setenv("CIWF_NO_VERIFY", "true")
    monkeypatch.setenv("CIWF_DRY_RUN", dry_run)
    registry.cmd_crates_publish()
    assert calls == [["cargo", "publish", "--locked", "--registry", "crates-io", "-p", "a", *tail]]


def test_crates_publish_no_verify_is_a_boolean(monkeypatch):
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: pytest.fail("no command on bad input"))
    monkeypatch.setenv("CIWF_PLAN", '["a"]')
    monkeypatch.setenv("CIWF_NO_VERIFY", "yes")
    with pytest.raises(CiwfError, match="no-verify must be true or false"):
        registry.cmd_crates_publish()


def test_crates_publish_with_an_empty_plan(out, monkeypatch):
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: pytest.fail("nothing to run"))
    monkeypatch.setenv("CIWF_PLAN", "[]")
    assert registry.cmd_crates_publish() == 0
    assert outputs(out)["published"] == "[]"


def test_crates_publish_failure(monkeypatch):
    monkeypatch.setattr(registry.gha, "run", lambda cmd, **kw: 101)
    monkeypatch.setenv("CIWF_PLAN", '["a"]')
    with pytest.raises(CiwfError, match="cargo publish failed"):
        registry.cmd_crates_publish()
