"""Self-test for the shared config presets (docs/presets/README.md#self-test).

Each case copies a consumer fixture from fixtures/presets/<case>/{clean,bad}/ to a temporary
repository, puts the preset where the template puts it (.config/ciwf/ for an extended base, the
repository root for a synced file), and runs the tool the way a consumer runs it. The clean fixture
must pass. The bad fixture must fail with the named rule, and that rule is one only the preset
enables, so a preset that the consumer config fails to load makes the bad case pass and the
self-test fail.

    uv run --frozen scripts/preset_selftest.py            # every case
    uv run --frozen scripts/preset_selftest.py ruff deny  # some cases
    uv run --frozen scripts/preset_selftest.py --list

Tools come from PATH (fixtures/presets/mise.toml pins them in CI), except the npm and PyPI tools
below, which run through npx and uvx at the pinned versions.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import jinja2

REPO = Path(__file__).resolve().parent.parent
PRESETS = REPO / "presets"
FIXTURES = REPO / "fixtures" / "presets"

# renovate: datasource=npm depName=markdownlint-cli2
MARKDOWNLINT_VERSION = "0.25.0"
# renovate: datasource=npm depName=typescript
TYPESCRIPT_VERSION = "7.1.2"
# renovate: datasource=pypi depName=pyright
PYRIGHT_VERSION = "1.1.414"
# renovate: datasource=pypi depName=mypy
MYPY_VERSION = "2.5.0"


@dataclass
class Case:
    name: str
    command: list[str]
    expect: tuple[str, ...]  # text the bad case's output must contain: rules only the preset enables
    sync: dict[str, str] = field(default_factory=dict)  # preset path -> path in the consumer repository
    prepare: Callable[[Path, str], None] | None = None
    check: Callable[[Path, str], str] | None = None  # extra clean-case check; returns an error or ""


def _token() -> str:
    """A GitHub-token-shaped string, made at run time so the repository never holds one."""
    return "ghp_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def _plant_token(repo: Path, variant: str) -> None:
    # clean: under target/, which the base's allowlist skips and gitleaks' defaults do not
    # (they already skip node_modules/); bad: in the source tree.
    target = repo / ("target/debug/config.js" if variant == "clean" else "src/config.js")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f'export const token = "{_token()}";\n', encoding="utf-8")


def _render_deny(repo: Path, variant: str) -> None:
    del variant
    answers = json.loads((repo / "answers.json").read_text(encoding="utf-8"))
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True, autoescape=False)
    template = env.from_string((PRESETS / "rust" / "deny.toml.jinja").read_text(encoding="utf-8"))
    (repo / "deny.toml").write_text(template.render(**answers), encoding="utf-8")


def _append_lints(repo: Path, variant: str) -> None:
    """Copy the lint baseline into Cargo.toml as [lints], as the template does for a new crate."""
    del variant
    baseline = (PRESETS / "rust" / "lints.toml").read_text(encoding="utf-8")
    body = "\n".join(line.replace("[", "[lints.", 1) if line.startswith("[") else line for line in baseline.splitlines())
    with (repo / "Cargo.toml").open("a", encoding="utf-8") as fh:
        fh.write("\n" + body + "\n")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def _git_init(repo: Path) -> None:
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "selftest@example.invalid"),
        ("config", "user.name", "selftest"),
        ("config", "commit.gpgsign", "false"),
    ):
        _git(repo, *args)


def _hooks_config(repo: Path, hooks: list[str]) -> None:
    """A consumer .pre-commit-config.yaml that takes the hooks from this checkout at HEAD."""
    rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True).stdout.strip()
    ids = "".join(f"      - id: {h}\n" for h in hooks)
    (repo / ".pre-commit-config.yaml").write_text(
        f"repos:\n  - repo: {REPO}\n    rev: {rev}\n    hooks:\n{ids}", encoding="utf-8"
    )


def _manifest(repo: Path, *args: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO / "hooks")}
    subprocess.run(
        [sys.executable, "-m", "ciwf_hooks.cli", "manifest", "--version", "v2.0.0", *args], cwd=repo, env=env, check=True
    )


def _overlay(repo: Path) -> None:
    """Apply edit/: what a person changed after the template rendered the files."""
    edit = repo / "edit"
    if edit.is_dir():
        shutil.copytree(edit, repo, dirs_exist_ok=True)
        shutil.rmtree(edit)


def _prepare_header(repo: Path, variant: str) -> None:
    del variant
    _manifest(repo, "--rendered", ".github/workflows/ci.yml")
    _hooks_config(repo, ["ciwf-header"])


def _prepare_drift(repo: Path, variant: str) -> None:
    shutil.copy(PRESETS / "editorconfig" / ".editorconfig", repo / ".editorconfig")
    clippy = (PRESETS / "rust" / "clippy.toml").read_text(encoding="utf-8")
    if variant == "bad":
        clippy = clippy.replace("allow-panic-in-tests = true", "allow-panic-in-tests = false")
    extra = repo / "clippy-extra.toml"
    (repo / "clippy.toml").write_text(clippy + extra.read_text(encoding="utf-8"), encoding="utf-8")
    extra.unlink()
    _manifest(
        repo,
        "--synced", ".editorconfig",
        "--rendered", ".github/workflows/ci.yml",
        "--verified", "Cargo.toml=rust/lints.toml", "clippy.toml=rust/clippy.toml",
    )  # fmt: skip
    _overlay(repo)
    _hooks_config(repo, ["ciwf-presets-drift"])


def _prepare_commit_msg(repo: Path, variant: str) -> None:
    del variant
    _hooks_config(repo, ["close-keywords", "no-ai-attribution"])


def _check_message(repo: Path, variant: str) -> str:
    del variant
    got = _git(repo, "log", "-1", "--format=%B").stdout.rstrip("\n")
    want = (repo / "expected.txt").read_text(encoding="utf-8").rstrip("\n")
    return "" if got == want else f"close-keywords left the message as:\n{got}"


PREK = ["prek", "run", "--all-files", "--no-progress", "--color", "never"]
# `git commit` runs the commit-msg hooks prek installed; prek install happens in run_variant.
COMMIT = ["git", "commit", "-q", "--allow-empty", "-F", "message.txt"]

CASES = [
    Case(
        "biome",
        ["biome", "ci", "--colors=off", "."],
        ("noExcessiveCognitiveComplexity",),
        sync={"biome/biome-base.json": ".config/ciwf/biome-base.json"},
    ),
    Case("ruff", ["ruff", "check", "--no-cache", "."], ("S101",), sync={"ruff/ruff.toml": ".config/ciwf/ruff.toml"}),
    Case(
        "gitleaks",
        ["gitleaks", "dir", ".", "--no-banner", "--no-color", "--redact", "--verbose", "--config", ".gitleaks.toml"],
        ("github-pat", "src/config.js"),
        sync={"gitleaks/gitleaks.toml": ".config/ciwf/gitleaks.toml"},
        prepare=_plant_token,
    ),
    Case(
        "markdownlint",
        ["npx", "--yes", f"markdownlint-cli2@{MARKDOWNLINT_VERSION}", "**/*.md"],
        ("MD024",),
        sync={"markdownlint/markdownlint.yaml": ".config/ciwf/markdownlint.yaml"},
    ),
    Case("rustfmt", ["cargo", "fmt", "--check"], ("Point { x }",), sync={"rust/rustfmt.toml": "rustfmt.toml"}),
    Case("deny", ["cargo", "deny", "--offline", "check", "licenses", "bans", "sources"], ("GPL-3.0-only",), prepare=_render_deny),
    Case(
        "clippy",
        ["cargo", "clippy", "--offline", "--locked", "--all-targets", "--", "-D", "warnings"],
        ("unwrap_used",),
        sync={"rust/clippy.toml": "clippy.toml"},
        prepare=_append_lints,
    ),
    Case(
        "editorconfig",
        ["editorconfig-checker", "-no-color"],
        ("wrong indent style",),
        sync={"editorconfig/.editorconfig": ".editorconfig"},
    ),
    Case(
        "pyright",
        ["uvx", f"pyright@{PYRIGHT_VERSION}"],
        ("reportUnusedVariable",),
        sync={"pyright/pyright.json": ".config/ciwf/pyright.json"},
    ),
    Case(
        "tsconfig",
        ["npx", "--yes", "--package", f"typescript@{TYPESCRIPT_VERSION}", "--", "tsc", "-p", "."],
        ("TS2322",),
        sync={"tsconfig/tsconfig.base.json": ".config/ciwf/tsconfig.base.json"},
    ),
    Case("golangci", ["golangci-lint", "run", "./..."], ("gocyclo",), sync={"golangci/golangci.yml": ".golangci.yml"}),
    Case("mypy", ["uvx", f"mypy@{MYPY_VERSION}", "."], ("no-untyped-def",), sync={"mypy/mypy.ini": "mypy.ini"}),
    Case("hooks/header", PREK, ("claims to be managed", "line 2 must be"), prepare=_prepare_header),
    Case(
        "hooks/drift",
        PREK,
        (
            ".editorconfig differs from ci-workflows v2.0.0",
            "ci.yml differs outside its with: values",
            "lacks unwrap_used",
            "dbg_macro is allow",
            "allow-panic-in-tests is False",
        ),
        prepare=_prepare_drift,
    ),
    Case("hooks/commit-msg", COMMIT, ("a trailer naming an AI agent",), prepare=_prepare_commit_msg, check=_check_message),
]
BY_NAME = {c.name: c for c in CASES}


def run_variant(case: Case, variant: str, work: Path) -> tuple[bool, str]:
    repo = work / case.name.replace("/", "-") / variant
    shutil.copytree(FIXTURES / case.name / variant, repo)
    for preset, dest in case.sync.items():
        (repo / dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(PRESETS / preset, repo / dest)
    _git_init(repo)
    if case.prepare:
        case.prepare(repo, variant)
    _git(repo, "add", "-A")
    if case.name.startswith("hooks/"):
        _git(repo, "commit", "-q", "--no-verify", "-m", "fixture")  # the fixture's first commit runs no hooks
        if case.command is COMMIT:
            subprocess.run(["prek", "install", "-q", "--hook-type", "commit-msg"], cwd=repo, check=True)
    proc = subprocess.run(case.command, cwd=repo, capture_output=True, text=True, check=False)
    output = proc.stdout + proc.stderr
    if variant == "clean":
        if proc.returncode != 0:
            return False, f"exit {proc.returncode}, want 0\n{output}"
        extra = case.check(repo, variant) if case.check else ""
        return (not extra), extra or "exit 0"
    if proc.returncode == 0:
        return False, f"exit 0, want a failure naming {list(case.expect)}\n{output}"
    missing = [e for e in case.expect if e not in output]
    if missing:
        return False, f"exit {proc.returncode}, but the output does not name {missing}\n{output}"
    return True, f"exit {proc.returncode}, names {', '.join(case.expect)}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Self-test for the shared config presets.")
    p.add_argument("cases", nargs="*", help="case names (default: all)")
    p.add_argument("--list", action="store_true", help="list the cases and exit")
    args = p.parse_args(argv)
    if args.list:
        print("\n".join(BY_NAME))
        return 0
    unknown = [n for n in args.cases if n not in BY_NAME]
    if unknown:
        p.error(f"unknown case: {', '.join(unknown)} (see --list)")
    selected = [BY_NAME[n] for n in args.cases] or CASES
    rows, failed = [], 0
    with tempfile.TemporaryDirectory(prefix="ciwf-presets-") as tmp:
        for case in selected:
            for variant in ("clean", "bad"):
                ok, detail = run_variant(case, variant, Path(tmp))
                failed += not ok
                first = detail.splitlines()[0] if detail else ""
                print(f"{'PASS' if ok else 'FAIL'} {case.name} {variant}: {first}")
                if not ok:
                    print(f"::error::presets self-test {case.name} {variant}: {first}")
                    print("\n".join(detail.splitlines()[1:40]))
                rows.append(f"| {case.name} | {variant} | {'pass' if ok else '**fail**'} | {first.replace('|', '/')} |")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(
                "### Presets self-test\n\n| Case | Fixture | Result | Detail |\n|---|---|---|---|\n" + "\n".join(rows) + "\n"
            )
    print(f"{len(rows) - failed}/{len(rows)} preset checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
