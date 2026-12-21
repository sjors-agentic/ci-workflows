"""The prek baseline fragments in presets/prek and the drift check of them (docs/presets/hooks.md#baseline)."""

import json
import re
from pathlib import Path

import pytest
import yaml
from ciwf_hooks import drift

ROOT = Path(__file__).resolve().parents[1]
PREK = ROOT / "presets" / "prek"
FRAGMENTS = sorted(PREK.glob("*.yaml"))
LINT = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["env"]

# hook repository -> the lint.yml pin it pairs with, and how the hook's tag spells that version
PAIRS = {
    "https://github.com/crate-ci/typos": ("TYPOS_VERSION", "v{}"),
    "https://github.com/DavidAnson/markdownlint-cli2": ("MARKDOWNLINT_CLI2_VERSION", "v{}"),
    "https://github.com/shellcheck-py/shellcheck-py": ("SHELLCHECK_VERSION", "v{}.1"),
    "https://github.com/scop/pre-commit-shfmt": ("SHFMT_VERSION", "v{}-1"),
    "https://github.com/AleksaC/hadolint-py": ("HADOLINT_VERSION", "v{}"),
    "https://github.com/astral-sh/ruff-pre-commit": ("RUFF_VERSION", "v{}"),
    "https://github.com/biomejs/pre-commit": ("BIOME_VERSION", "v{}"),
    "https://github.com/golangci/golangci-lint": ("GOLANGCI_LINT_VERSION", "v{}"),
}


def load(name: str) -> dict:
    return yaml.safe_load((PREK / f"{name}.yaml").read_text(encoding="utf-8"))


def repos():
    for f in FRAGMENTS:
        for r in yaml.safe_load(f.read_text(encoding="utf-8"))["repos"]:
            yield f.stem, r


def test_the_language_fragments_exist():
    assert {f.stem for f in FRAGMENTS} == {"base", "rust", "python", "ts", "go", "shell", "docker"}


@pytest.mark.parametrize(("name", "repo"), list(repos()), ids=lambda v: v if isinstance(v, str) else v["repo"])
def test_a_remote_repo_has_a_rev_and_hooks(name, repo):
    assert repo["hooks"], name
    if repo["repo"] in ("local", "builtin"):
        assert "rev" not in repo
    else:
        assert repo["repo"].startswith("https://github.com/")
        assert repo["rev"]


@pytest.mark.parametrize(("url", "pair"), list(PAIRS.items()))
def test_a_hook_rev_is_the_version_lint_yml_runs(url, pair):
    pin, tag = pair
    revs = {r["rev"] for _, r in repos() if r["repo"] == url}
    assert revs == {tag.format(LINT[pin])}


def test_check_jsonschema_rev_is_the_one_the_docs_show():
    revs = {r["rev"] for _, r in repos() if "check-jsonschema" in r["repo"]}
    docs = (ROOT / "docs/presets/hooks.md").read_text(encoding="utf-8")
    assert all(f"rev: {rev}" in docs for rev in revs)


def test_generated_files_are_excluded_from_every_hook():
    exclude = re.compile(load("base")["exclude"])
    for generated in (
        "CHANGELOG.md",
        "packages/a/CHANGELOG.md",
        ".release-please-manifest.json",
        "pkg/.release-please-manifest.json",
    ):
        assert exclude.search(generated), generated
    for owned in ("README.md", "docs/CHANGELOG-policy.md", "release-please-config.json"):
        assert not exclude.search(owned), owned


def test_typos_hook_excludes_what_the_shared_typos_toml_excludes():
    exclude = next(h["exclude"] for _, r in repos() for h in r["hooks"] if h["id"] == "typos")
    pattern = re.compile(exclude)
    for skipped in ("a/testdata/x.txt", "vendor/y.go", "logo.svg", "app.js.map", "x.min.js", "x.min.css"):
        assert pattern.search(skipped), skipped
    assert not pattern.search("src/main.rs")
    shared = (ROOT / "presets/typos/typos.toml").read_text(encoding="utf-8")
    for glob in ("**/testdata/**", "**/vendor/**", "*.svg", "*.min.js", "*.min.css", "*.map"):
        assert f'"{glob}"' in shared


def test_the_standalone_markdownlint_config_has_the_shared_rules():
    text = (PREK / "markdownlint-cli2.jsonc").read_text(encoding="utf-8")
    standalone = json.loads("\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//")))
    shared = yaml.safe_load((ROOT / "presets/markdownlint/markdownlint.yaml").read_text(encoding="utf-8"))
    assert standalone["config"] == shared
    assert "CHANGELOG.md" in standalone["ignores"]


BASE = load("base")


def config(**overrides) -> dict:
    cfg = yaml.safe_load(yaml.safe_dump(BASE))
    for r in cfg["repos"]:
        if r["repo"].endswith("/ci-workflows"):
            r["rev"] = "v2.1.0"
    cfg.update(overrides)
    return cfg


def test_drift_passes_the_baseline_itself_and_extras():
    cfg = config()
    cfg["repos"][1]["hooks"][0]["args"] = ["--different"]
    cfg["repos"].append({"repo": "local", "hooks": [{"id": "own"}]})
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.1.0") == []


def test_drift_passes_a_newer_tag_and_a_commit_sha():
    cfg = config()
    cfg["repos"][1]["rev"] = "v1.60.0"
    cfg["repos"][2]["rev"] = "a" * 40
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.1.0") == []


def test_drift_names_an_older_tag_a_missing_hook_and_a_missing_repo():
    cfg = config()
    cfg["repos"][1]["rev"] = "v1.2.0"
    cfg["repos"][2]["hooks"] = []
    cfg["repos"] = [r for r in cfg["repos"] if "zizmor" not in r["repo"]]
    errors = drift.check_prek("c.yaml", cfg, BASE, "v2.1.0")
    assert any("crate-ci/typos is at 'v1.2.0', older than the baseline 'v1.53.0'" in e for e in errors)
    assert any("markdownlint-cli2 lacks the hook markdownlint-cli2" in e for e in errors)
    assert any("lacks the repo https://github.com/zizmorcore/zizmor-pre-commit" in e for e in errors)


def test_drift_ties_the_ciwf_rev_to_the_manifest_version():
    cfg = config()
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.2.0") == [
        "c.yaml: https://github.com/sjors-agentic/ci-workflows is at 'v2.1.0', the manifest's ciwf version is 'v2.2.0'"
    ]


def test_drift_needs_the_commit_msg_hook_type_and_the_generated_file_exclude():
    cfg = config(default_install_hook_types=["pre-commit"], exclude="^x$")
    errors = drift.check_prek("c.yaml", cfg, BASE, "v2.1.0")
    assert "c.yaml: default_install_hook_types lacks 'commit-msg'" in errors
    assert any("top-level exclude lacks the generated-file pattern" in e for e in errors)
    assert drift.check_prek("c.yaml", config(exclude=f"({BASE['exclude']})|^extra$"), BASE, "v2.1.0") == []
