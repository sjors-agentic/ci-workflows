"""The custom manager in renovate/cargo-dist.json bumps a `cargo-dist-version = "X.Y.Z"` line, and no lookalike."""

import json
import re
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "renovate" / "cargo-dist.json"
# slopvac/slopvac's dist-workspace.toml, unedited.
SLOPVAC = Path(__file__).resolve().parent / "data" / "slopvac-dist-workspace.toml"


def manager() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))["customManagers"][0]


def pin_matches(text: str) -> list[re.Match[str]]:
    """Renovate's recursive strategy: each matchString searches the previous one's matches."""
    assert manager()["matchStringsStrategy"] == "recursive"
    # RE2 names groups (?<n>), Python (?P<n>)
    table, pin = (p.replace("(?<", "(?P<") for p in manager()["matchStrings"])
    return [m for block in re.finditer(table, text) for m in re.finditer(pin, block[0])]


def matches(text: str) -> list[str]:
    return [m["currentValue"] for m in pin_matches(text)]


@pytest.mark.parametrize(
    "text",
    [
        '[workspace.metadata.dist]\ncargo-dist-version = "0.34.0"\n',
        '[dist]\r\ncargo-dist-version="0.34.0"\r\n',
        '  [dist] # release\n  cargo-dist-version = "0.34.0"\n',
        '[dist]\ncargo-dist-version-old = "1.1.1"\ncargo-dist-version = "0.34.0"\n',
        '[dist]\ntargets = ["aarch64-apple-darwin"]\ninstallers = [\n  "shell",\n]\n\n# pin\ncargo-dist-version = "0.34.0"\n',
    ],
)
def test_the_pinned_version_is_captured_once(text):
    assert matches(text) == ["0.34.0"]


def test_the_text_renovate_rewrites_is_the_pin_line_alone():
    text = '[dist]\n# was 0.34.0\nother = "0.34.0"\ncargo-dist-version = "0.34.0"\n'
    assert [m[0] for m in pin_matches(text)] == ['\ncargo-dist-version = "0.34.0"']


def test_the_real_slopvac_file_yields_its_pin():
    assert matches(SLOPVAC.read_text(encoding="utf-8")) == ["0.34.0"]


def test_the_same_key_in_another_table_is_left_alone():
    text = """\
[workspace.metadata.example]
cargo-dist-version = "1.1.1"

[workspace.metadata.dist]
cargo-dist-version = "0.34.0"

[workspace.metadata.other]
cargo-dist-version = "2.2.2"
"""
    assert matches(text) == ["0.34.0"]


@pytest.mark.parametrize(
    "text",
    [
        'cargo-dist-version = "0.34.0"\n',
        '[workspace.metadata.example]\ncargo-dist-version = "0.34.0"\n',
        '[dist]\nci = "github"\n\n[workspace.metadata.example]\ncargo-dist-version = "0.34.0"\n',
        '[dist]\n  [package.metadata.example]\ncargo-dist-version = "0.34.0"\n',
        '[dist.github-action-commits]\ncargo-dist-version = "0.34.0"\n',
        '# [dist]\ncargo-dist-version = "0.34.0"\n',
    ],
)
def test_a_pin_outside_the_dist_table_is_left_alone(text):
    assert matches(text) == []


@pytest.mark.parametrize(
    "line",
    [
        '# cargo-dist-version = "0.34.0"',
        'min-cargo-dist-version = "0.34.0"',
        'cargo-dist-version-old = "0.34.0"',
        "note = 'cargo-dist-version = \"0.34.0\"'",
        'cargo-dist-version = "0.34.0-prerelease.1"',
        'cargo-dist-version = "v0.34.0"',
    ],
)
def test_a_lookalike_is_left_alone(line):
    assert matches(f"[dist]\n{line}\n") == []


@pytest.mark.parametrize(
    ("path", "managed"),
    [
        ("dist-workspace.toml", True),
        ("Cargo.toml", True),
        ("crates/cli/Cargo.toml", True),
        ("Cargo.toml.orig", False),
        ("my-dist-workspace.toml", False),
        ("Cargo.lock", False),
    ],
)
def test_only_the_dist_config_files_are_read(path, managed):
    patterns = [p.strip("/") for p in manager()["managerFilePatterns"]]
    assert any(re.search(p, path) for p in patterns) is managed


@pytest.mark.parametrize(("tag", "version"), [("v0.34.0", "0.34.0"), ("v0.34.0-prerelease.1", None)])
def test_only_a_full_release_tag_yields_a_version_without_v(tag, version):
    m = re.search(manager()["extractVersionTemplate"].replace("(?<", "(?P<"), tag)
    assert (m["version"] if m else None) == version
