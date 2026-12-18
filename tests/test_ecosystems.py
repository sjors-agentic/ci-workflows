"""ciwf.ecosystems: the caller `paths:` list, GitHub glob semantics and vendored-tree detection."""

import pytest
from ciwf import ecosystems

LOCATIONS = ["", "docs/", "site/", "packages/app/nested/"]
# One basename per OSV ecosystem; each must select supply-chain as the only changed file.
LOCKFILES = [
    "Cargo.lock", "uv.lock", "pylock.toml", "pylock.dev.toml", "poetry.lock", "Pipfile.lock", "requirements-dev.txt",
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "go.sum", "go.work.sum", "Gemfile.lock",
    "gems.locked", "packages.lock.json", "packages.config", "app.deps.json", "pubspec.lock", "package_config.json",
    "composer.lock", "pom.xml", "gradle.lockfile", "buildscript-gradle.lockfile", "Package.resolved", "mix.lock",
    "renv.lock", "conan.lock", "cabal.project.freeze", "stack.yaml.lock", "deny.toml", "osv-scanner.toml",
    ".cargo/config.toml", "action.yml",
]  # fmt: skip


@pytest.mark.parametrize("where", LOCATIONS)
@pytest.mark.parametrize("name", LOCKFILES)
def test_caller_paths_match_a_single_lockfile_anywhere(name, where):
    assert ecosystems.matches_any(ecosystems.supply_chain_paths(), where + name)


@pytest.mark.parametrize("path", ["README.md", "docs/index.md", "src/main.rs", "site/app.ts"])
def test_caller_paths_ignore_source_and_docs(path):
    assert not ecosystems.matches_any(ecosystems.supply_chain_paths(), path)


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", "mise.toml", ".github/zizmor.yml"])
def test_caller_paths_include_root_policy_files(path):
    assert ecosystems.matches_any(ecosystems.supply_chain_paths(), path)


def test_caller_paths_use_only_portable_glob_syntax():
    # GitHub reads `?` and `+` as quantifiers of the previous character, unlike fnmatch.
    assert not [p for p in ecosystems.supply_chain_paths() if "?" in p or "+" in p]


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**/Cargo.lock", "Cargo.lock", True),
        ("**/Cargo.lock", "a/b/Cargo.lock", True),
        ("**/Cargo.lock", "a/Cargo.lock.bak", False),
        (".github/workflows/*.yml", ".github/workflows/ci.yml", True),
        (".github/workflows/*.yml", ".github/workflows/sub/ci.yml", False),
        (".github/workflows/**", ".github/workflows/sub/ci.yml", True),
        ("**/requirements*.txt", "requirements.txt", True),
        ("**/Dockerfile*", "svc/Dockerfile.prod", True),
    ],
)
def test_glob_match_follows_github_semantics(pattern, path, expected):
    assert ecosystems.glob_match(pattern, path) is expected


@pytest.mark.parametrize(
    ("path", "expected"), [("vendor/x/go.mod", True), ("a/node_modules/p/package.json", True), ("vendor.go", False)]
)
def test_vendored_trees_are_recognised_by_segment(path, expected):
    assert ecosystems.is_vendored(path) is expected


@pytest.mark.parametrize("path", [".github/actions/build/entrypoint.sh", ".github/workflows/ci.yml", "mise.toml"])
def test_the_published_path_table_covers_every_full_scan_trigger(path):
    assert ecosystems.matches_any(ecosystems.FULL_SCAN_TRIGGERS, path)
    assert ecosystems.matches_any(ecosystems.supply_chain_paths(), path)


def test_selftest_assert_knows_every_supply_chain_auditor():
    import selftest_assert
    from ciwf import supply_plan

    assert selftest_assert.SUPPLY_AUDITORS == supply_plan.AUDITORS


def _merge_group_out(mode: str, cargo_deny: str) -> dict:
    import json

    results = {"osv-scanner": {"status": "ran"}, "cargo-deny": {"status": cargo_deny}}
    return {"mode": mode, "mode-reason": "merge_group diff (1 files)", "verdict": "pass", "results": json.dumps(results)}


@pytest.mark.parametrize("mode", ["diff", "full"])
def test_live_merge_group_assertion_requires_cargo_deny(mode):
    import selftest_assert

    assert selftest_assert.check_merge_group(_merge_group_out(mode, "ran")) == []
    errs = selftest_assert.check_merge_group(_merge_group_out(mode, "skipped"))
    assert errs == ["cargo-deny status 'skipped', expected 'ran'"]
