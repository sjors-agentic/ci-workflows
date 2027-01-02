"""Unit tests for the remote prek hooks in hooks/ciwf_hooks (docs/presets/hooks.md)."""

import json
import tomllib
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
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@0000000000000000000000000000000000000000 # v2.0.0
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
        "feat: x\n\nCo-authored-by: Copilot <175728472+Copilot@users.noreply.github.com>\n",
        "feat: x\n\nCo-authored-by: Claude Opus 4.1\n",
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
        "feat: y\n\nSigned-off-by: Claude Martin <claude@example.org>\n",
        "chore: y\n\nCo-authored-by: dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>\n",
        "feat: y\n\nCo-authored-by: Jane Doe <jane@openai.com>\n",
        "feat: y\n\nSigned-off-by: Jane Doe <jane@codeium.com>\n",
        "feat: y\n\nSigned-off-by: Jane Doe <jane@cognition.ai>\n",
        "feat: y\n\nSigned-off-by: Jane Doe <jane@anthropic.com>\n",
        "feat: y\n\nSigned-off-by: Jane Doe <jane@cursor.com>\n",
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
    write(tmp_path, ".github/workflows/notes.yml", f"# Managed CI migration notes\n{WORKFLOW}")
    write_manifest(tmp_path, [{"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "x"}])
    errors = header.check(tmp_path)
    assert [e.split(":")[0] for e in errors] == [
        ".github/workflows/ci.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/own.yaml",
    ]
    assert "claims to be managed" in errors[2]


def test_header_line_two_names_the_manifest_version(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", f"{header.HEADER}\n{LINE2.replace('v2.0.0', 'v1.9.0')}\n{WORKFLOW}")
    write_manifest(tmp_path, [{"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "x"}])
    assert header.check(tmp_path) == [f".github/workflows/ci.yml:2: line 2 must be exactly: {LINE2}"]


def test_header_without_manifest_passes(tmp_path):
    # A repository off the template has no manifest to check a header against.
    write(tmp_path, ".github/workflows/ci.yml", f"{header.HEADER}\n{LINE2}\n{WORKFLOW}")
    write(tmp_path, ".github/workflows/own.yml", WORKFLOW)
    assert header.check(tmp_path) == []


def test_shape_ignores_with_values_comments_and_order(tmp_path):
    a = write(tmp_path, "a.yml", WORKFLOW)
    b = write(tmp_path, "b.yml", "# comment\n" + WORKFLOW.replace("enforce: true", "enforce: false\n      extra: 1"))
    c = write(tmp_path, "c.yml", WORKFLOW.replace("permissions: {}", "permissions: {contents: write}"))
    assert mf.shape(a) == mf.shape(b)
    assert mf.shape(a) != mf.shape(c)


def test_shape_keeps_a_job_named_with_and_scalar_spelling(tmp_path):
    job = "jobs:\n  with:\n    runs-on: {}\n    steps:\n      - run: echo\n"
    assert mf.shape(write(tmp_path, "a.yml", job.format("ubuntu-latest"))) != mf.shape(
        write(tmp_path, "b.yml", job.format("self-hosted"))
    )
    push = "on:\n  push:\n    branches: [{}]\njobs: {{}}\n"
    assert mf.shape(write(tmp_path, "c.yml", push.format("on"))) != mf.shape(write(tmp_path, "d.yml", push.format("yes")))


def test_shape_keeps_scalar_types(tmp_path):
    matrix = "jobs:\n  a:\n    strategy: {{matrix: {{enabled: [{}]}}}}\n    steps:\n      - if: matrix.enabled\n"
    for plain, quoted in (("false", '"false"'), ("0e0", '"0e0"'), ("1", "'1'")):
        assert mf.shape(write(tmp_path, "a.yml", matrix.format(plain))) != mf.shape(
            write(tmp_path, "b.yml", matrix.format(quoted))
        ), plain
    # An explicit tag changes the value's type, so it changes the hash.
    for plain, tagged in (("0", "!!str 0"), ("0", '!!int "0"'), ("true", "!!str true")):
        assert mf.shape(write(tmp_path, "a.yml", matrix.format(plain))) != mf.shape(
            write(tmp_path, "b.yml", matrix.format(tagged))
        ), tagged
    assert mf.shape(write(tmp_path, "a.yml", matrix.format("!!str 0"))) == mf.shape(
        write(tmp_path, "b.yml", matrix.format('"0"'))
    )
    # Two quoting styles of one string are the same value.
    assert mf.shape(write(tmp_path, "c.yml", matrix.format('"x"'))) == mf.shape(write(tmp_path, "d.yml", matrix.format("'x'")))


def test_shape_ignores_step_inputs_only(tmp_path):
    step = "jobs:\n  a:\n    runs-on: x\n    steps:\n      - uses: o/a@1\n        with: {{v: {}}}\n"
    assert mf.shape(write(tmp_path, "a.yml", step.format(1))) == mf.shape(write(tmp_path, "b.yml", step.format(2)))
    moved = step.format(1).replace("o/a@1", "o/a@2")
    assert mf.shape(write(tmp_path, "c.yml", step.format(1))) != mf.shape(write(tmp_path, "d.yml", moved))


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
        "Cargo.toml [workspace.lints].clippy lacks todo (baseline warn)",
        "Cargo.toml [workspace.lints].clippy.unwrap_used is allow, below the baseline warn",
    ]
    raised = body.replace("priority = -1", "priority = 0")
    write(tmp_path, "Cargo.toml", "[workspace]\nmembers = []\n\n" + raised)
    assert drift.check(tmp_path) == ["Cargo.toml [workspace.lints].clippy.pedantic has priority 0, above the baseline -1"]


def test_drift_verified_root_package_needs_its_own_lints(tmp_path):
    baseline = (drift.presets_dir() / "rust" / "lints.toml").read_text(encoding="utf-8")
    body = baseline.replace("[rust]", "[workspace.lints.rust]").replace("[clippy]", "[workspace.lints.clippy]")
    package = '[package]\nname = "root"\n\n[workspace]\nmembers = []\n\n'
    write(tmp_path, "Cargo.toml", package + body)
    write_manifest(tmp_path, [{"path": "Cargo.toml", "mode": "verified", "preset": "rust/lints.toml"}])
    missing = sorted(error.split(" (baseline ")[0] for error in drift.check(tmp_path))
    assert missing == sorted(
        f"Cargo.toml [lints].{tool} lacks {name}" for tool, table in tomllib.loads(baseline).items() for name in table
    )
    write(tmp_path, "Cargo.toml", package + body + "\n[lints]\nworkspace = true\n")
    assert drift.check(tmp_path) == []


@pytest.mark.parametrize("member", ["crates/a/Cargo.toml", "nested/b/Cargo.toml"])
def test_drift_verified_member_inherits_workspace_lints(tmp_path, member):
    baseline = (drift.presets_dir() / "rust" / "lints.toml").read_text(encoding="utf-8")
    body = baseline.replace("[rust]", "[workspace.lints.rust]").replace("[clippy]", "[workspace.lints.clippy]")
    explicit = 'workspace = "../.."\n' if member.startswith("nested") else ""
    root = "ws/" if explicit else ""
    write(tmp_path, f"{root}Cargo.toml", "[workspace]\nmembers = []\n\n" + body)
    write(tmp_path, f"{root}{member}", f'[package]\nname = "a"\n{explicit}\n[lints]\nworkspace = true\n')
    write_manifest(tmp_path, [{"path": f"{root}{member}", "mode": "verified", "preset": "rust/lints.toml"}])
    assert drift.check(tmp_path) == []


def test_drift_verified_editorconfig_and_yaml(tmp_path):
    presets = drift.presets_dir()
    editorconfig = (presets / "editorconfig" / ".editorconfig").read_text(encoding="utf-8")
    golangci = (presets / "golangci" / "golangci.yml").read_text(encoding="utf-8")
    write(tmp_path, ".editorconfig", editorconfig + "\n[*.proto]\nindent_size = 4\n")
    write(tmp_path, ".golangci.yml", golangci.replace("    - revive\n", "    - revive\n    - wsl\n"))
    write_manifest(
        tmp_path,
        [
            {"path": ".editorconfig", "mode": "verified", "preset": "editorconfig/.editorconfig"},
            {"path": ".golangci.yml", "mode": "verified", "preset": "golangci/golangci.yml"},
        ],
    )
    assert drift.check(tmp_path) == []
    write(tmp_path, ".editorconfig", editorconfig.replace("indent_style = tab", "indent_style = space"))
    write(tmp_path, ".golangci.yml", golangci.replace("    - gosec\n", ""))
    assert drift.check(tmp_path) == [
        ".editorconfig: *.go.indent_style is 'space', the shared value is 'tab'",
        ".golangci.yml: linters.enable lacks 'gosec'",
    ]


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", "link/x"])
def test_manifest_rejects_paths_outside_the_repository(tmp_path, path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "link").symlink_to(tmp_path)
    write_manifest(tmp_path / "repo", [{"path": path, "mode": "local"}])
    with pytest.raises(mf.ManifestError, match="not a path inside the repository"):
        mf.load(tmp_path / "repo")


def test_drift_verified_values_keep_their_type(tmp_path):
    preset = (drift.presets_dir() / "rust" / "clippy.toml").read_text(encoding="utf-8")
    write(tmp_path, "clippy.toml", preset.replace("allow-panic-in-tests = true", "allow-panic-in-tests = 1"))
    write_manifest(tmp_path, [{"path": "clippy.toml", "mode": "verified", "preset": "rust/clippy.toml"}])
    assert drift.check(tmp_path) == ["clippy.toml: allow-panic-in-tests is 1, the shared value is True"]


def test_manifest_file_behind_a_symlink_is_refused(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    (repo / ".config").mkdir(parents=True)
    (repo / ".config" / "ciwf").symlink_to(outside)
    write(outside, "MANIFEST.json", json.dumps({"ciwf": "v2.0.0", "files": []}))
    with pytest.raises(mf.ManifestError, match="resolves outside the repository"):
        mf.load(repo)
    monkeypatch.chdir(repo)
    write(repo, ".editorconfig", "root = true\n")
    assert cli(["manifest", "--version", "v2.0.0", "--synced", ".editorconfig"]) == 1
    assert json.loads((outside / "MANIFEST.json").read_text(encoding="utf-8"))["files"] == []


def test_manifest_writer_refuses_inputs_outside_the_repository(tmp_path, monkeypatch):
    (tmp_path / "repo").mkdir()
    write(tmp_path, "secret.txt", "x")
    monkeypatch.chdir(tmp_path / "repo")
    assert cli(["manifest", "--version", "v2.0.0", "--synced", "../secret.txt"]) == 1
    assert not (tmp_path / "repo" / mf.PATH).exists()


def test_drift_rejects_a_preset_outside_the_presets(tmp_path):
    write(tmp_path, "clippy.toml", "")
    write_manifest(tmp_path, [{"path": "clippy.toml", "mode": "verified", "preset": "../pyproject.toml"}])
    assert drift.check(tmp_path) == ["clippy.toml: '../pyproject.toml' is not a preset of ci-workflows v2.0.0"]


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
