"""Self-test for the shared config presets (docs/presets/README.md#self-test).

Each case copies a consumer fixture from fixtures/presets/<case>/{clean,bad}/ to a temporary
repository, puts the preset where the template puts it (.config/ciwf/ for an extended base, the
repository root for a synced file), and runs the tool the way a consumer runs it. The clean fixture
must pass, and the bad fixture must fail and name the expected rule.

Each case also has controls: the same fixture with the preset replaced by a neutral base (or
removed), whose outcome must flip. A preset that adds a rule has a bad control that must pass
without it; a preset that relaxes a default has a clean control that must fail without it. So a
consumer config that stops loading the preset fails the self-test.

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
# renovate: datasource=npm depName=jscpd
JSCPD_VERSION = "5.4.4"


@dataclass
class Control:
    """The variant run without the presets in `drop`; its outcome must be `want_pass`."""

    variant: str
    want_pass: bool
    drop: tuple[str, ...] = ()  # sync keys to replace with `base`
    base: str | None = None  # neutral content for the dropped presets; None leaves the file out
    skip_prepare: bool = False
    tweak: Callable[[Path], None] | None = None  # change the fixture instead of a preset
    expect: tuple[str, ...] = ()  # text a failing control's output must contain


@dataclass
class Case:
    name: str
    command: list[str]
    expect: tuple[str, ...]  # text the bad case's output must contain: rules only the preset enables
    sync: dict[str, str] = field(default_factory=dict)  # preset path -> path in the consumer repository
    prepare: Callable[[Path, str], None] | None = None
    check: Callable[[Path, str], str] | None = None  # extra clean-case check; returns an error or ""
    controls: tuple[Control, ...] = ()


def _token() -> str:
    """A GitHub-token-shaped string, made at run time so the repository never holds one."""
    return "ghp_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def _check_jscpd(repo: Path, variant: str) -> str:
    """The preset sets minTokens itself: jscpd's default is 50 too, so the control cannot catch its removal."""
    del variant
    cfg = json.loads((repo / ".jscpd.json").read_text(encoding="utf-8"))
    return "" if cfg.get("minTokens") == 50 else f"the jscpd preset must set minTokens to 50, not {cfg.get('minTokens')!r}"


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


def _drop_exceptions(repo: Path) -> None:
    answers = json.loads((repo / "answers.json").read_text(encoding="utf-8"))
    answers.pop("deny_licence_exceptions", None)
    (repo / "answers.json").write_text(json.dumps(answers), encoding="utf-8")


def _append_lints(repo: Path, variant: str) -> None:
    """Copy the lint baseline into Cargo.toml as [lints], as the template does for a new crate."""
    del variant
    baseline = (PRESETS / "rust" / "lints.toml").read_text(encoding="utf-8")
    body = "\n".join(line.replace("[", "[lints.", 1) if line.startswith("[") else line for line in baseline.splitlines())
    with (repo / "Cargo.toml").open("a", encoding="utf-8") as fh:
        fh.write("\n" + body + "\n")


def _copy_ast_grep_rules(repo: Path, variant: str) -> None:
    """The template copies the shared rules and their tests to .config/ciwf/ast-grep/."""
    del variant
    for sub in ("rules", "tests"):
        shutil.copytree(PRESETS / "ast-grep" / sub, repo / ".config" / "ciwf" / "ast-grep" / sub)


def _check_ast_grep_tests(repo: Path, variant: str) -> str:
    """The shared rules' own tests: every rule fires on its invalid snippets and not on its valid ones."""
    del variant
    proc = subprocess.run(["ast-grep", "test", "--skip-snapshot-tests"], cwd=repo, capture_output=True, text=True, check=False)
    return "" if proc.returncode == 0 else f"ast-grep test failed:\n{proc.stdout}{proc.stderr}"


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


def _own_zizmor_config(repo: Path) -> None:
    """Make the manifest list .github/zizmor.yml as the repository's own, unchecked file."""
    (repo / "local-config").touch()


def _prepare_zizmor(repo: Path, variant: str) -> None:
    del variant
    mode = "--local" if (repo / "local-config").exists() else "--verified"
    _manifest(repo, mode, ".github/zizmor.yml" if mode == "--local" else ".github/zizmor.yml=zizmor/zizmor.yml")
    _hooks_config(repo, ["ciwf-presets-drift"])


def _prepare_commit_msg(repo: Path, variant: str) -> None:
    del variant
    _hooks_config(repo, ["close-keywords", "no-ai-attribution"])


def _check_message(repo: Path, variant: str) -> str:
    del variant
    got = _git(repo, "log", "-1", "--format=%B").stdout.rstrip("\n")
    want = (repo / "expected.txt").read_text(encoding="utf-8").rstrip("\n")
    return "" if got == want else f"close-keywords left the message as:\n{got}"


# A neutral Biome base: the preset's formatter at a given line width, and Biome's default rules.
BIOME_FORMAT = '{{ "formatter": {{ "indentStyle": "space", "indentWidth": 2, "lineWidth": {} }} }}\n'

PREK = ["prek", "run", "--all-files", "--no-progress", "--color", "never"]
# `git commit` runs the commit-msg hooks prek installed; prek install happens in run_variant.
ZIZMOR = ["sh", "-c", f"{' '.join(PREK)} && zizmor --offline --min-severity low .github/workflows"]
COMMIT = ["git", "commit", "-q", "--allow-empty", "-F", "message.txt"]

CASES = [
    Case(
        "biome",
        ["biome", "ci", "--colors=off", "."],
        ("noExcessiveCognitiveComplexity",),
        sync={"biome/biome-base.json": ".config/ciwf/biome-base.json"},
        # bad: the complexity rule is off by default; clean: line width 100 against the default 80.
        controls=(
            Control("bad", True, drop=("biome/biome-base.json",), base=BIOME_FORMAT.format(100)),
            Control(
                "clean", False, drop=("biome/biome-base.json",), base=BIOME_FORMAT.format(80), expect=("src/index.ts format",)
            ),
        ),
    ),
    Case(
        "ruff",
        ["ruff", "check", "--no-cache", "."],
        ("S101",),
        sync={"ruff/ruff.toml": ".config/ciwf/ruff.toml"},
        controls=(Control("bad", True, drop=("ruff/ruff.toml",), base=""),),  # S is not a default rule set
    ),
    Case(
        "ruff-hygiene",
        ["ruff", "check", "--no-cache", "."],
        ("PERF401", "RET505"),
        sync={"ruff/ruff.toml": ".config/ciwf/ruff.toml", "ruff/ruff-hygiene.toml": ".config/ciwf/ruff-hygiene.toml"},
        # PERF and RET are not in the base, so the bad fixture passes without the hygiene file.
        controls=(Control("bad", True, drop=("ruff/ruff-hygiene.toml",), base='extend = "ruff.toml"\n'),),
    ),
    Case(
        "ruff-hygiene-report",
        ["ruff", "check", "--no-cache", "--config", ".config/ciwf/ruff-hygiene-report.toml", "."],
        ("ERA001", "ARG001"),
        sync={
            "ruff/ruff.toml": ".config/ciwf/ruff.toml",
            "ruff/ruff-hygiene.toml": ".config/ciwf/ruff-hygiene.toml",
            "ruff/ruff-hygiene-report.toml": ".config/ciwf/ruff-hygiene-report.toml",
        },
        # ERA and ARG are in neither the base nor the hygiene file.
        controls=(Control("bad", True, drop=("ruff/ruff-hygiene-report.toml",), base='extend = "ruff-hygiene.toml"\n'),),
    ),
    Case(
        "jscpd",
        ["npx", "--yes", f"jscpd@{JSCPD_VERSION}", "--config", ".jscpd.json", "--exit-code", "1", "."],
        ("Clone found",),
        sync={"jscpd/.jscpd.json": ".jscpd.json"},
        check=_check_jscpd,
        # bad: a 69-token clone passes once minTokens is 500. clean: clones under dist/ and in *_pb2.py
        # files are generated code, which only the preset's ignore list skips.
        controls=(
            Control("bad", True, drop=("jscpd/.jscpd.json",), base='{"minTokens": 500}\n'),
            Control("clean", False, drop=("jscpd/.jscpd.json",), base='{"minTokens": 50}\n', expect=("Clone found",)),
        ),
    ),
    Case(
        "gitleaks",
        ["gitleaks", "dir", ".", "--no-banner", "--no-color", "--redact", "--verbose", "--config", ".gitleaks.toml"],
        ("github-pat", "src/config.js"),
        sync={"gitleaks/gitleaks.toml": ".config/ciwf/gitleaks.toml"},
        prepare=_plant_token,
        # The base only relaxes: without its allowlist, the token under target/ is a leak.
        controls=(
            Control(
                "clean",
                False,
                drop=("gitleaks/gitleaks.toml",),
                base="[extend]\nuseDefault = true\n",
                expect=("target/debug/config.js",),
            ),
        ),
    ),
    Case(
        "markdownlint",
        ["npx", "--yes", f"markdownlint-cli2@{MARKDOWNLINT_VERSION}", "**/*.md"],
        ("MD024",),
        sync={"markdownlint/markdownlint.yaml": ".config/ciwf/markdownlint.yaml"},
        # The base only relaxes: without it, MD013 rejects the long line.
        controls=(Control("clean", False, drop=("markdownlint/markdownlint.yaml",), base="default: true\n", expect=("MD013",)),),
    ),
    Case(
        "rustfmt",
        ["cargo", "fmt", "--check"],
        ("Point { x }",),
        sync={"rust/rustfmt.toml": "rustfmt.toml"},
        controls=(Control("bad", True, drop=("rust/rustfmt.toml",)),),  # use_field_init_shorthand is off by default
    ),
    Case(
        "deny",
        ["cargo", "deny", "--offline", "check", "licenses", "bans", "sources"],
        ("GPL-3.0-only",),
        prepare=_render_deny,
        # The clean crate's ISC licence passes only through the rendered exception.
        controls=(Control("clean", False, tweak=_drop_exceptions, expect=("ISC",)),),
    ),
    Case(
        "clippy",
        ["cargo", "clippy", "--offline", "--locked", "--all-targets", "--", "-D", "warnings"],
        ("unwrap_used",),
        sync={"rust/clippy.toml": "clippy.toml"},
        prepare=_append_lints,
        # bad: unwrap_used comes from the lint baseline; clean: the test unwrap passes only with
        # clippy.toml's allow-unwrap-in-tests.
        controls=(
            Control("bad", True, skip_prepare=True),
            Control("clean", False, drop=("rust/clippy.toml",), expect=("unwrap_used",)),
        ),
    ),
    Case(
        "editorconfig",
        ["editorconfig-checker", "-no-color"],
        ("wrong indent style",),
        sync={"editorconfig/.editorconfig": ".editorconfig"},
        controls=(Control("bad", True, drop=("editorconfig/.editorconfig",)),),  # no .editorconfig, no rules
    ),
    Case(
        "pyright",
        ["uvx", f"pyright@{PYRIGHT_VERSION}"],
        ("reportUnusedVariable",),
        sync={"pyright/pyright.json": ".config/ciwf/pyright.json"},
        controls=(Control("bad", True, drop=("pyright/pyright.json",), base="{}"),),  # a warning by default
    ),
    Case(
        "tsconfig",
        ["npx", "--yes", "--package", f"typescript@{TYPESCRIPT_VERSION}", "--", "tsc", "-p", "."],
        ("TS2322",),
        sync={"tsconfig/tsconfig.base.json": ".config/ciwf/tsconfig.base.json"},
        controls=(Control("bad", True, drop=("tsconfig/tsconfig.base.json",), base="{}"),),
    ),
    Case(
        "golangci",
        ["golangci-lint", "run", "./..."],
        ("gocyclo",),
        sync={"golangci/golangci.yml": ".golangci.yml"},
        controls=(Control("bad", True, drop=("golangci/golangci.yml",)),),  # gocyclo is not a standard linter
    ),
    Case(
        "mypy",
        ["uvx", f"mypy@{MYPY_VERSION}", "."],
        ("no-untyped-def",),
        sync={"mypy/mypy.ini": "mypy.ini"},
        controls=(Control("bad", True, drop=("mypy/mypy.ini",)),),  # mypy is not strict by default
    ),
    Case(
        "shellcheck",
        ["shellcheck", "run.sh"],
        ("SC2312",),
        sync={"shellcheck/shellcheckrc": ".shellcheckrc"},
        # bad: check-extra-masked-returns is an optional check; clean: the sourced file is followed
        # only with external-sources.
        controls=(
            Control("bad", True, drop=("shellcheck/shellcheckrc",)),
            Control("clean", False, drop=("shellcheck/shellcheckrc",), expect=("SC1091",)),
        ),
    ),
    Case(
        "typos",
        ["typos", "--hidden", "--format", "brief", "--config", ".config/ciwf/typos.toml"],
        ("`teh` should be `the`",),
        sync={"typos/typos.toml": ".config/ciwf/typos.toml"},
        # The base only relaxes: without it, the changelog's typo is an error. The clean fixture also
        # passes only because typos merges --config with the repository's _typos.toml (recieve).
        controls=(Control("clean", False, drop=("typos/typos.toml",), base="", expect=("CHANGELOG.md",)),),
    ),
    Case(
        "hadolint",
        ["hadolint", "--no-color", "Dockerfile"],
        ("DL3026",),
        sync={"hadolint/hadolint.yaml": ".hadolint.yaml"},
        # bad: DL3026 needs trustedRegistries; clean: the info-level DL3059 passes only under the
        # warning threshold (hadolint's default is info).
        controls=(
            Control("bad", True, drop=("hadolint/hadolint.yaml",)),
            Control("clean", False, drop=("hadolint/hadolint.yaml",), expect=("DL3059",)),
        ),
    ),
    Case(
        "lychee",
        ["lychee", "--offline", "--no-progress", "--config", ".config/ciwf/lychee.toml", "--config", "lychee.toml", "."],
        ("missing.md",),
        sync={"lychee/lychee.toml": ".config/ciwf/lychee.toml"},
        # The base only relaxes: without it, the broken link under vendor/ is an error. The clean
        # fixture's lychee.toml adds docs-old/ to the base's excludes (arrays are appended).
        controls=(Control("clean", False, drop=("lychee/lychee.toml",), base="", expect=("vendor/theirs.md",)),),
    ),
    Case(
        "ast-grep",
        ["ast-grep", "scan", "--format", "github"],
        ("python-pragma-no-cover-reason", "rust-coverage-off-reason"),
        sync={"ast-grep/sgconfig.yml": "sgconfig.yml"},
        prepare=_copy_ast_grep_rules,
        check=_check_ast_grep_tests,
        # Without the shared rules, the same sources pass.
        controls=(Control("bad", True, drop=("ast-grep/sgconfig.yml",), base="ruleDirs:\n  - rules\n", skip_prepare=True),),
    ),
    Case(
        "zizmor",
        ZIZMOR,
        ("lacks rules.unpinned-uses.config.policies.*",),
        prepare=_prepare_zizmor,
        # zizmor accepts the bad fixture's weaker policy; listed as local, nothing checks the file.
        controls=(Control("bad", True, tweak=_own_zizmor_config),),
    ),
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


def run_variant(case: Case, variant: str, work: Path, control: Control | None = None) -> tuple[bool, str]:
    label = f"control-{variant}" if control else variant
    repo = work / case.name.replace("/", "-") / label
    shutil.copytree(FIXTURES / case.name / variant, repo)
    for preset, dest in case.sync.items():
        (repo / dest).parent.mkdir(parents=True, exist_ok=True)
        if control and preset in control.drop:
            if control.base is not None:
                (repo / dest).write_text(control.base, encoding="utf-8")
        else:
            shutil.copy(PRESETS / preset, repo / dest)
    _git_init(repo)
    if control and control.tweak:
        control.tweak(repo)
    if case.prepare and not (control and control.skip_prepare):
        case.prepare(repo, variant)
    _git(repo, "add", "-A")
    if case.name.startswith("hooks/"):
        _git(repo, "commit", "-q", "--no-verify", "-m", "fixture")  # the fixture's first commit runs no hooks
        if case.command is COMMIT:
            subprocess.run(["prek", "install", "-q", "--hook-type", "commit-msg"], cwd=repo, check=True)
    proc = subprocess.run(case.command, cwd=repo, capture_output=True, text=True, check=False)
    output = proc.stdout + proc.stderr
    if control:
        missing = [e for e in control.expect if e not in output]
        if (proc.returncode == 0) == control.want_pass and not missing:
            return True, f"without the preset: exit {proc.returncode}, as expected"
        if missing and (proc.returncode == 0) == control.want_pass:
            return False, f"without the preset: exit {proc.returncode}, but the output does not name {missing}\n{output}"
        want = "0" if control.want_pass else "a failure"
        return (
            False,
            f"without the preset: exit {proc.returncode}, want {want}; the fixture does not depend on the preset\n{output}",
        )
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
            runs = [(v, None) for v in ("clean", "bad")] + [(c.variant, c) for c in case.controls]
            for variant, control in runs:
                ok, detail = run_variant(case, variant, Path(tmp), control)
                label = f"control-{variant}" if control else variant
                failed += not ok
                first = detail.splitlines()[0] if detail else ""
                print(f"{'PASS' if ok else 'FAIL'} {case.name} {label}: {first}")
                if not ok:
                    print(f"::error::presets self-test {case.name} {label}: {first}")
                    print("\n".join(detail.splitlines()[1:40]))
                rows.append(f"| {case.name} | {label} | {'pass' if ok else '**fail**'} | {first.replace('|', '/')} |")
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
