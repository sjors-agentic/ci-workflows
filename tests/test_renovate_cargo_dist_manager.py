"""The custom manager in renovate/cargo-dist.json bumps a `cargo-dist-version = "X.Y.Z"` line, and no lookalike."""

import json
import re
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "renovate" / "cargo-dist.json"

# An excerpt of slopvac/slopvac's dist-workspace.toml.
DIST_WORKSPACE = """\
[workspace]
members = ["cargo:."]

[dist]
cargo-dist-version = "0.34.0"
ci = "github"
installers = ["shell", "homebrew"]
"""


def manager() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))["customManagers"][0]


def matches(text: str) -> list[str]:
    pattern = manager()["matchStrings"][0].replace("(?<", "(?P<")  # RE2 names groups (?<n>), Python (?P<n>)
    return [m["currentValue"] for m in re.finditer(pattern, text)]


@pytest.mark.parametrize(
    "text",
    [
        DIST_WORKSPACE,
        '[workspace.metadata.dist]\ncargo-dist-version = "0.34.0"\n',
        'cargo-dist-version = "0.34.0"\n',
        '[dist]\r\ncargo-dist-version="0.34.0"\r\n',
    ],
)
def test_the_pinned_version_is_captured_once(text):
    assert matches(text) == ["0.34.0"]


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
