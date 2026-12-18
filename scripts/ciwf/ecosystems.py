"""The single table of file kinds that ci-workflows reads.

Every pattern uses GitHub's `paths:` filter syntax (`**/` for any directory depth including
none, `*` for any characters except `/`, `[...]` classes), relative to the audited root. The
planner matches paths with `glob_match`, and `gen_paths.py` copies `SUPPLY_CHAIN_PATHS` into a
caller's trigger, so the trigger and the planner cannot disagree about what a lockfile is.
"""

from __future__ import annotations

import functools
import re

# Language names accepted by the `languages` input (see languages.py).
LANGUAGES = ("rust", "python", "js", "go", "ruby", "actions", "docker", "terraform", "k8s")

# Detection: a language is present when a tracked file under the root matches one of these.
# k8s also matches a YAML file whose top level has both `apiVersion:` and `kind:`
# (languages.is_k8s_manifest).
DETECT = {
    "rust": ("**/Cargo.toml",),
    "python": (
        "**/pyproject.toml",
        "**/requirements*.txt",
        "**/requirements/*.txt",
        "**/uv.lock",
        "**/pylock*.toml",
        "**/poetry.lock",
        "**/Pipfile.lock",
        "**/*.py",
    ),
    "js": ("**/package.json", "**/tsconfig*.json"),
    "go": ("**/go.mod",),
    "ruby": ("**/Gemfile", "**/Gemfile.lock", "**/gems.locked", "**/*.gemspec"),
    "actions": (
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
        "**/action.yml",
        "**/action.yaml",
    ),
    "docker": ("**/Dockerfile*", "**/Containerfile*", "**/*.Dockerfile"),
    "terraform": ("**/*.tf", "**/*.tofu"),
    "k8s": ("**/Chart.yaml", "**/kustomization.yml", "**/kustomization.yaml"),
}

# Path segments that mark vendored or generated trees; detection and auditors skip them.
VENDORED_DIRS = ("vendor", "node_modules", "testdata", ".specify")

# Lockfiles and manifests osv-scanner v2.7.1 extracts
# (docs/supported_languages_and_lockfiles.md), grouped by ecosystem.
OSV_INPUTS = {
    "cargo": ("**/Cargo.lock", "**/Cargo.toml"),
    "pypi": (
        "**/uv.lock",
        "**/pylock.toml",
        "**/pylock.*.toml",
        "**/poetry.lock",
        "**/pdm.lock",
        "**/Pipfile.lock",
        "**/Pipfile",
        "**/requirements*.txt",
        "**/requirements/*.txt",
        "**/pyproject.toml",
    ),
    "npm": (
        "**/package-lock.json",
        "**/npm-shrinkwrap.json",
        "**/pnpm-lock.yaml",
        "**/yarn.lock",
        "**/bun.lock",
        "**/package.json",
    ),
    "go": ("**/go.mod", "**/go.sum", "**/go.work", "**/go.work.sum"),
    "rubygems": ("**/Gemfile", "**/Gemfile.lock", "**/gems.rb", "**/gems.locked", "**/*.gemspec"),
    "nuget": ("**/packages.lock.json", "**/packages.config", "**/*.deps.json", "**/*.csproj"),
    "pub": ("**/pubspec.lock", "**/pubspec.yaml", "**/package_config.json"),
    "packagist": ("**/composer.lock", "**/composer.json"),
    "maven": ("**/pom.xml", "**/gradle/verification-metadata.xml"),
    "gradle": (
        "**/gradle.lockfile",
        "**/buildscript-gradle.lockfile",
        "**/build.gradle",
        "**/build.gradle.kts",
    ),
    "swift": ("**/Package.resolved", "**/Podfile.lock"),
    "hex": ("**/mix.lock", "**/mix.exs"),
    "cran": ("**/renv.lock",),
    "conan": ("**/conan.lock", "**/conanfile.txt", "**/conanfile.py"),
    "hackage": ("**/cabal.project.freeze", "**/stack.yaml.lock"),
}

# Files whose change alters how the audit itself behaves.
POLICY_FILES = (
    "**/deny.toml",
    "**/.cargo/config.toml",
    "**/osv-scanner.toml",
    "zizmor.yml",
    ".github/zizmor.yml",
    ".github/workflows/**",
    "**/action.yml",
    "**/action.yaml",
    "mise.toml",
    ".mise.toml",
)

# What each language auditor reads, and the PR changes that select it in `mode: auto`.
AUDITOR_LANGUAGE = {
    "cargo-deny": "rust",
    "pip-audit": "python",
    "govulncheck": "go",
    "bundler-audit": "ruby",
    "zizmor": "actions",
}
AUDITOR_TRIGGERS = {
    "cargo-deny": ("**/Cargo.toml", "**/Cargo.lock", "**/deny.toml", "**/.cargo/config.toml"),
    "pip-audit": OSV_INPUTS["pypi"],
    "govulncheck": ("**/go.mod", "**/go.sum", "**/go.work", "**/go.work.sum"),
    "bundler-audit": OSV_INPUTS["rubygems"],
    "zizmor": DETECT["actions"] + ("zizmor.yml", ".github/zizmor.yml"),
}
# A PR that changes one of these runs every auditor (CI and audit policy changes).
FULL_SCAN_TRIGGERS = (
    ".github/workflows/**",
    ".github/actions/**",
    "mise.toml",
    ".mise.toml",
    "**/osv-scanner.toml",
)


def supply_chain_paths() -> list[str]:
    """The `on.pull_request.paths` list for a caller of supply-chain.yml, deduplicated in table order."""
    out: list[str] = []
    for globs in [*OSV_INPUTS.values(), POLICY_FILES, FULL_SCAN_TRIGGERS]:
        for g in globs:
            if g not in out:
                out.append(g)
    return out


@functools.cache
def _compile(pattern: str) -> re.Pattern[str]:
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "[":
            end = pattern.index("]", i)
            out.append(pattern[i : end + 1])
            i = end + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(pattern: str, path: str) -> bool:
    """Match a `/`-separated relative path against a GitHub `paths:` glob."""
    return _compile(pattern).match(path) is not None


def matches_any(patterns: tuple[str, ...] | list[str], path: str) -> bool:
    return any(glob_match(p, path) for p in patterns)


def is_vendored(path: str) -> bool:
    return any(seg in VENDORED_DIRS for seg in path.split("/")[:-1])
