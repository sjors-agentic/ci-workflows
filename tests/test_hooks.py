"""Unit tests for the remote prek hooks in hooks/ciwf_hooks (docs/presets/hooks.md)."""

import json
from pathlib import Path

import pytest
from ciwf_hooks import attribution, close_keywords, drift, header
from ciwf_hooks import manifest as mf
from ciwf_hooks.cli import main as cli

WORKFLOW = """name: ci
on: [pull_request]
permissions: {}
jobs:
  lint:
    uses: srobroek/ci-workflows/.github/workflows/lint.yml@0000000000000000000000000000000000000000 # v2.0.0
    with:
      enforce: true
"""
LINE2 = "# ciwf: template v2.0.0 (copier update to regenerate)"


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def write_manifest(root: Path, files: list[dict]) -> None:
    write(root, str(mf.PATH), json.dumps({"ciwf": "v2.0.0", "files": files}))


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Closes #1, #2", "Closes #1, closes #2"),
        ("Fixes #1 and #2, and GH-3", "Fixes #1 and fixes #2, and fixes GH-3"),
        ("resolves owner/repo#4, #5", "resolves owner/repo#4, resolves #5"),
        ("Closes #1, closes #2", "Closes #1, closes #2"),
        ("closet #1, #2", "closet #1, #2"),
        ("Closes #1. See #2, #3", "Closes #1. See #2, #3"),
    ],
)
def test_close_keywords_distribute_over_a_list(text, want):
    assert close_keywords.normalize(text) == want
    assert close_keywords.normalize(want) == want


def test_close_keywords_rewrites_the_message_file_and_keeps_crlf(tmp_path):
    msg = tmp_path / "MSG"
    msg.write_bytes(b"feat: x\r\n\r\nCloses #1, #2\r\n")
    assert close_keywords.main([str(msg)]) == 0
    assert msg.read_bytes() == b"feat: x\r\n\r\nCloses #1, closes #2\r\n"


@pytest.mark.parametrize(
    "message",
    [
        "feat: x\n\nCo-authored-by: Claude <noreply@anthropic.com>\n",
        "feat: x\n\nCo-authored-by: Helper <helper-bot@users.noreply.github.com>\n",
        "feat: x\n\n\N{ROBOT FACE} Generated with Claude Code\n",
        "feat: x\n\nAI-generated\n",
        "feat: x\n\nSee https://claude.ai/code for details\n",
    ],
)
def test_attribution_flags_an_agent_author(message):
    assert attribution.findings(message)


@pytest.mark.parametrize(
    "message",
    [
        "fix: retry in the claude client wrapper\n",
        "feat: y\n\nSigned-off-by: Kai Smith <kai@example.com>\n",
        "docs: say why generated with AI phrases are blocked by the hook\n",
        "feat: z\n# Co-authored-by: Claude (a git comment line, dropped by git)\n",
        "feat: z\n\nbody\n# ------------------------ >8 ------------------------\nCo-authored-by: Claude\n",
    ],
)
def test_attribution_passes_prose_and_comments(message):
    assert attribution.findings(message) == []


def test_header_managed_and_bespoke_workflows(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", f"{header.HEADER}\n{LINE2}\n{WORKFLOW}")
    write(tmp_path, ".github/workflows/own.yml", WORKFLOW)
    write_manifest(tmp_path, [{"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "x"}])
    assert header.check(tmp_path) == []


def test_header_errors(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", f"# Managed CI: do not edit job logic here; change parameters\n{WORKFLOW}")
    write(tmp_path, ".github/workflows/own.yaml", f"{header.HEADER}\n{WORKFLOW}")
    write_manifest(tmp_path, [{"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "x"}])
    errors = header.check(tmp_path)
    assert [e.split(":")[0] for e in errors] == [
        ".github/workflows/ci.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/own.yaml",
    ]
    assert "claims to be managed" in errors[2]


def test_header_without_manifest_treats_every_header_as_a_claim(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", f"{header.HEADER}\n{LINE2}\n{WORKFLOW}")
    assert len(header.check(tmp_path)) == 1


def test_shape_ignores_with_values_comments_and_order(tmp_path):
    a = write(tmp_path, "a.yml", WORKFLOW)
    b = write(tmp_path, "b.yml", "# comment\n" + WORKFLOW.replace("enforce: true", "enforce: false\n      extra: 1"))
    c = write(tmp_path, "c.yml", WORKFLOW.replace("permissions: {}", "permissions: {contents: write}"))
    assert mf.shape(a) == mf.shape(b)
    assert mf.shape(a) != mf.shape(c)


def test_drift_synced_and_rendered(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write(tmp_path, ".editorconfig", "root = true\n")
    write(tmp_path, ".config/ciwf/ruff.toml", "line-length = 100\n")
    write(tmp_path, ".github/workflows/ci.yml", WORKFLOW)
    assert cli(["manifest", "--version", "v2.0.0", "--synced", ".editorconfig", ".config/ciwf/ruff.toml",
                "--rendered", ".github/workflows/ci.yml", "--local", "rustfmt.toml"]) == 0  # fmt: skip
    assert drift.check(tmp_path) == []
    write(tmp_path, ".github/workflows/ci.yml", WORKFLOW.replace("enforce: true", "enforce: false"))
    assert drift.check(tmp_path) == []
    write(tmp_path, ".config/ciwf/ruff.toml", "line-length = 120\n")
    write(tmp_path, ".github/workflows/ci.yml", WORKFLOW + "    secrets: inherit\n")
    (tmp_path / ".editorconfig").unlink()
    errors = drift.check(tmp_path)
    assert errors == [
        ".editorconfig is missing; .config/ciwf/MANIFEST.json lists it as synced (run copier update)",
        ".config/ciwf/ruff.toml differs from ci-workflows v2.0.0; put the change in pyproject.toml [tool.ruff] or upstream it",
        (
            ".github/workflows/ci.yml differs outside its with: values from ci-workflows v2.0.0; "
            "put the change in the template answers or upstream it"
        ),
    ]


def test_drift_verified_lint_levels(tmp_path):
    baseline = (drift.presets_dir() / "rust" / "lints.toml").read_text(encoding="utf-8")
    body = baseline.replace("[rust]", "[workspace.lints.rust]").replace("[clippy]", "[workspace.lints.clippy]")
    stricter = body.replace('unwrap_used = "warn"', 'unwrap_used = "deny"') + 'extra_lint = "warn"\n'
    write(tmp_path, "Cargo.toml", "[workspace]\nmembers = []\n\n" + stricter)
    write_manifest(tmp_path, [{"path": "Cargo.toml", "mode": "verified", "preset": "rust/lints.toml"}])
    assert drift.check(tmp_path) == []
    weaker = body.replace('unwrap_used = "warn"', 'unwrap_used = "allow"').replace('todo = "warn"\n', "")
    write(tmp_path, "Cargo.toml", "[workspace]\nmembers = []\n\n" + weaker)
    assert drift.check(tmp_path) == [
        "Cargo.toml: [workspace.lints].clippy lacks todo (baseline warn)",
        "Cargo.toml: [workspace.lints].clippy.unwrap_used is allow, below the baseline warn",
    ]


def test_drift_verified_keys(tmp_path):
    preset = (drift.presets_dir() / "rust" / "clippy.toml").read_text(encoding="utf-8")
    write(tmp_path, "clippy.toml", preset.replace("allow-dbg-in-tests = true\n", "") + "too-many-arguments-threshold = 9\n")
    write_manifest(tmp_path, [{"path": "clippy.toml", "mode": "verified", "preset": "rust/clippy.toml"}])
    assert drift.check(tmp_path) == ["clippy.toml: lacks allow-dbg-in-tests = True"]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ([{"path": "a", "mode": "copied"}], "needs a path and a mode"),
        ([{"path": "a", "mode": "synced"}], "needs sha256 or shape"),
        ([{"path": "a", "mode": "synced", "shape": "x"}], "only a rendered workflow may use shape"),
        ([{"path": "a", "mode": "verified"}], "needs a preset"),
    ],
)
def test_manifest_rejects_bad_entries(tmp_path, files, message):
    write_manifest(tmp_path, files)
    with pytest.raises(mf.ManifestError, match=message):
        mf.load(tmp_path)


def test_no_manifest_is_no_drift(tmp_path):
    assert drift.check(tmp_path) == []
