"""lint.yml opt-in parts: shell, spell, docker, patterns, imports, markdown and links (docs/lint.md).

    python -m ciwf.checks <shell|spell|docker|patterns|imports|markdown|links>   # one step; appends to CIWF_CHECKS_FILE
    python -m ciwf.checks merge                                                   # results.<part> for each part that ran

Each part wraps one standard tool. This module only picks the files and flags and shapes the result:
{"status": pass | fail | error | not-run, "reason", "checks": {tool: {"status", "cwd", "rc"}}}.
not-run (nothing to check, or no configuration) never counts as a pass.
"""

from __future__ import annotations

import json
import os
import posixpath
import shlex
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TypeGuard

from ciwf import gha, languages
from ciwf.gha import CiwfError
from ciwf.lint import CHECK_PARTS, absent_part_result, parse_parts
from ciwf.typecheck import check, run_checks, worst

PRESETS = Path(__file__).resolve().parents[2] / "presets"
SHELLS = frozenset({"sh", "bash", "dash", "ksh"})
SHELL_EXTENSIONS = {".sh": "sh", ".bash": "bash"}
DOCKERFILE_SKIP = frozenset({"dockerignore", "md", "txt", "yml", "yaml", "json", "toml", "sh"})
MARKDOWN_EXTENSIONS = (".md", ".markdown")
LINK_EXTENSIONS = (".md", ".markdown", ".mdx", ".html", ".htm")
ONLINE_EVENTS = frozenset({"schedule", "workflow_dispatch"})
HADOLINT_THRESHOLDS = ("error", "warning", "info", "style", "ignore", "none")
# part -> option -> allowed values (None: any string)
OPTIONS: dict[str, dict[str, tuple[str, ...] | None]] = {
    "shell": {"shfmt-args": None},
    "docker": {"failure-threshold": HADOLINT_THRESHOLDS},
    "links": {"online": ("schedule", "never")},
}


def parse_config(text: str) -> dict[str, dict[str, str]]:
    """The `parts-config` input: {"<part>": {"<option>": "<value>"}}. A part or option this module does not
    know is an error, so a misspelt option does not pass silently."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise CiwfError(
            f'parts-config must be a JSON object of objects, for example \'{{"links":{{"online":"never"}}}}\'; got \'{text}\''
        )
    for part, options in data.items():
        if part not in CHECK_PARTS:
            raise CiwfError(f"parts-config: unknown part {part}. Known: {', '.join(CHECK_PARTS)}")
        known = OPTIONS.get(part, {})
        for name, value in options.items():
            if name not in known:
                raise CiwfError(f"parts-config: {part} has no option {name}. Known: {', '.join(known) or 'none'}")
            allowed = known[name]
            if not isinstance(value, str) or (allowed is not None and value not in allowed):
                raise CiwfError(
                    f"parts-config: {part}.{name} must be one of {', '.join(allowed or ('a string',))}, not {value!r}"
                )
    return data


def plain_files(root: str, files: list[str]) -> list[str]:
    """The files that are regular files inside root. A tracked symlink can point out of the checkout or at
    a non-regular file, and reading it would leave root or block, so symlinks are skipped. The file a
    symlink points to is still checked under its own name when it lies inside root."""
    base = Path(root).resolve()
    keep = []
    for rel in files:
        path = Path(root, rel)
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(base):
                continue
        except OSError:
            continue
        keep.append(rel)
    return keep


def read_head(root: str, rel: str) -> str:
    try:
        with open(os.path.join(root, rel), "rb") as f:
            return f.read(200).decode("utf-8", "replace")
    except OSError:
        return ""


# --- shell ----------------------------------------------------------------------------------------


def script_shell(path: str, head: str) -> str | None:
    """The shell a file is written for: its shebang when it has one, else its .sh or .bash extension.
    None for a file shellcheck and shfmt cannot check (another shell or language)."""
    first = head.split("\n", 1)[0]
    if first.startswith("#!"):
        words = first[2:].split()
        if words and os.path.basename(words[0]) == "env":
            words = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
        name = os.path.basename(words[0]) if words else ""
        return name if name in SHELLS else None
    return SHELL_EXTENSIONS.get(os.path.splitext(path)[1])


def plan_shell(root: str, files: list[str], options: dict[str, str], read: Callable[[str], str]) -> tuple[list[dict], str]:
    scripts = [p for p in plain_files(root, files) if script_shell(p, read(p))]
    if not scripts:
        return [], "no shell scripts"
    # shfmt reads .editorconfig unless the shfmt-args set the style.
    shfmt = ["shfmt", "-d", *shlex.split(options.get("shfmt-args", ""))]
    return [check("shellcheck", ["shellcheck", "--", *scripts], root), check("shfmt", [*shfmt, "--", *scripts], root)], ""


# --- spell ----------------------------------------------------------------------------------------


def plan_spell(root: str, files: list[str]) -> tuple[list[dict], str]:
    """typos reads the repository's own typos.toml, _typos.toml, .typos.toml or pyproject.toml too: it merges
    --config with them, and --config wins a key set in both (docs/presets/typos.md). --hidden covers
    .github/; typos never walks .git or a path git excludes."""
    if not files:
        return [], "no files"
    config = str(PRESETS / "typos" / "typos.toml")
    return [check("typos", ["typos", "--hidden", "--format", "brief", "--config", config], root)], ""


# --- docker ---------------------------------------------------------------------------------------


def is_dockerfile(path: str) -> bool:
    name = os.path.basename(path)
    if name.endswith((".Dockerfile", ".Containerfile", ".dockerfile")):
        return True
    # The last extension decides: `Dockerfile.dev.dockerignore` is an ignore file, not a Dockerfile.
    return name.partition(".")[0] in ("Dockerfile", "Containerfile") and name.rpartition(".")[2] not in DOCKERFILE_SKIP


def plan_docker(root: str, files: list[str], options: dict[str, str], sarif: str | None) -> tuple[list[dict], str]:
    """hadolint reads .hadolint.yaml from root. A failure-threshold option overrides the file's. With
    `sarif`, a second run writes the findings there and never fails (the first run gates). Both
    runs start in root, so SARIF paths are relative to it; `finish_sarif` makes them repository-relative."""
    dockerfiles = [p for p in files if is_dockerfile(p)]
    if not dockerfiles:
        return [], "no Dockerfile or Containerfile"
    base = ["hadolint", "--no-color"]
    if "failure-threshold" in options:
        base += ["--failure-threshold", options["failure-threshold"]]
    checks = [check("hadolint", [*base, "--", *dockerfiles], root)]
    if sarif:
        checks.append(
            {**check("hadolint-sarif", [*base, "--no-fail", "--format", "sarif", "--", *dockerfiles], root), "stdout": sarif}
        )
    return checks, ""


# --- patterns, imports, markdown ------------------------------------------------------------------


def plan_patterns(root: str, version: str) -> tuple[list[dict], str]:
    if not os.path.isfile(os.path.join(root, "sgconfig.yml")):
        return [], "no sgconfig.yml"
    # The github format annotates each finding; only error-level rules fail the scan.
    return [check("ast-grep", ["uvx", "--from", f"ast-grep-cli=={version}", "ast-grep", "scan", "--format", "github"], root)], ""


def importlinter_configured(root: str) -> bool:
    """import-linter reads `.importlinter` and `[tool.importlinter]` in pyproject.toml; a `setup.cfg`
    `[importlinter]` section alone does not select the part."""
    if os.path.isfile(os.path.join(root, ".importlinter")):
        return True
    try:
        with open(os.path.join(root, "pyproject.toml"), "rb") as f:
            return "importlinter" in tomllib.load(f).get("tool", {})
    except (OSError, tomllib.TOMLDecodeError):
        return False


def uses_uv_workspace(root: str) -> bool:
    try:
        with open(os.path.join(root, "pyproject.toml"), "rb") as f:
            return "workspace" in tomllib.load(f).get("tool", {}).get("uv", {})
    except (OSError, tomllib.TOMLDecodeError):
        return False


def plan_imports(root: str, version: str) -> tuple[list[dict], str]:
    """lint-imports must import the package, so it runs in the project's environment (uv run). The pinned
    import-linter is always added with --with: a `uv.lock` entry for it may sit in an optional group or
    extra that a plain `uv run` does not install. --all-packages follows the workspace declaration and
    --locked the lockfile, independently: a workspace without a lockfile still needs its members."""
    if not importlinter_configured(root):
        return [], "no .importlinter and no [tool.importlinter]"
    cmd = ["uv", "run"]
    if os.path.isfile(os.path.join(root, "uv.lock")):
        cmd.append("--locked")
    if uses_uv_workspace(root):
        cmd.append("--all-packages")
    return [check("lint-imports", [*cmd, "--with", f"import-linter=={version}", "lint-imports"], root)], ""


def plan_markdown(root: str, files: list[str], version: str) -> tuple[list[dict], str]:
    """The files are passed by name (a leading `:` makes each one literal), and --no-globs ignores a
    `globs` setting in the repository's config, which still supplies the rules and `ignores`."""
    docs = [p for p in files if p.lower().endswith(MARKDOWN_EXTENSIONS)]
    if not docs:
        return [], "no Markdown files"
    return [
        check("markdownlint-cli2", ["npx", "--yes", f"markdownlint-cli2@{version}", "--no-globs", *(f":{p}" for p in docs)], root)
    ], ""


# --- links ----------------------------------------------------------------------------------------


def links_online(event: str, options: dict[str, str]) -> bool:
    """Fully online only on schedule and workflow_dispatch, and never with `online: never`. Every other
    event, pull_request and merge_group included, checks local links only."""
    return options.get("online", "schedule") == "schedule" and event in ONLINE_EVENTS


def plan_links(root: str, files: list[str], event: str, options: dict[str, str]) -> tuple[list[dict], str]:
    """lychee merges repeated --config, the later one winning: the shared base, then the repository's lychee.toml."""
    inputs = [p for p in files if p.lower().endswith(LINK_EXTENSIONS)]
    if not inputs:
        return [], "no Markdown or HTML files"
    cmd = ["lychee", "--no-progress", "--config", str(PRESETS / "lychee" / "lychee.toml")]
    if os.path.isfile(os.path.join(root, "lychee.toml")):
        cmd += ["--config", "lychee.toml"]
    # Links such as /docs/a.md are relative to the repository root, as GitHub renders them.
    cmd += ["--root-dir", os.path.abspath(root)]
    cmd += ["--cache"] if links_online(event, options) else ["--offline"]
    return [check("lychee", [*cmd, "--", *inputs], root)], ""


# --- run and merge --------------------------------------------------------------------------------


def entry(checks: list[dict], reason: str, runner: Callable[..., int] = gha.run) -> dict:
    if not checks:
        return {"status": "not-run", "reason": reason, "checks": {}}
    results = run_checks(checks, runner)
    return {"status": worst([r["status"] for r in results.values()]), "reason": "", "checks": results}


def load(path: str) -> dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def localize_sarif(report: dict, root: str) -> dict:
    """Prefix each artifact URI with root, so the paths are repository-relative as the uploader needs."""
    for run in report["runs"]:
        for result in run.get("results", []):
            for location in result.get("locations", []):
                artifact = location.get("physicalLocation", {}).get("artifactLocation", {})
                if "uri" in artifact:
                    artifact["uri"] = posixpath.normpath(posixpath.join(root, artifact["uri"]))
    return report


def uploadable(report: object) -> TypeGuard[dict]:
    """What sarif-upload.yml accepts: SARIF 2.1.0 with at least one run."""
    return isinstance(report, dict) and report.get("version") == "2.1.0" and bool(report.get("runs"))


def finish_sarif(path: str, root: str, result: dict) -> None:
    """Keep the SARIF file only when its hadolint run passed and it is a report sarif-upload.yml accepts
    (`uploadable`): the runner opens the file before it starts hadolint, so a launch failure leaves an
    empty one. Else delete it."""
    report = load(path) if result["checks"].get("hadolint-sarif", {}).get("status") == "pass" else None
    if not uploadable(report):
        if os.path.exists(path):
            os.remove(path)
        gha.annotate("warning", "docker: hadolint wrote no valid SARIF report; none is saved")
        return
    with open(path, "w", encoding="utf-8") as f:
        json.dump(localize_sarif(report, root), f)


def merge(store: dict[str, dict], sarif_dir: str, expected: list[str], blocked: bool = False) -> tuple[dict[str, dict], bool]:
    """The result of each part this run selected, in CHECK_PARTS order, and whether a SARIF file was
    written. A selected part that left no result died before it could write one: that is an error. When
    the Cargo target guard blocked the run, its steps were skipped on purpose and are left out."""
    parts = {}
    for p in CHECK_PARTS:
        if p in store:
            parts[p] = store[p]
        elif p in expected and not blocked:
            parts[p] = absent_part_result()
    return parts, os.path.isdir(sarif_dir) and bool(os.listdir(sarif_dir))


def main() -> int:
    store_path = gha.env("CIWF_CHECKS_FILE") or os.path.join(os.environ.get("RUNNER_TEMP", "."), "ciwf-checks.json")
    sarif_dir = gha.env("CIWF_SARIF_DIR") or os.path.join(os.environ.get("RUNNER_TEMP", "."), "ciwf-sarif")
    arg = sys.argv[1] if len(sys.argv) == 2 else ""
    if arg == "merge":
        expected = parse_parts(gha.env("CIWF_PARTS"))
        parts, sarif = merge(load(store_path), sarif_dir, expected, gha.env("CIWF_RUST_BLOCKED") == "true")
        gha.write_outputs({"checks": json.dumps(parts, separators=(",", ":")), "sarif": str(sarif).lower()})
        lines = ["### checks", "", "| Part | Status | Note |", "|---|---|---|"]
        lines += [f"| {k} | {v['status']} | {v['reason']} |" for k, v in parts.items()]
        gha.write_summary("\n".join(lines))
        print("\n".join(lines))
        return 0
    if arg == "links-online":
        # Decides the lychee cache restore with the rule the links part uses. A bad parts-config is the
        # links step's error to report, so here it only means no cache.
        try:
            options = parse_config(gha.env("CIWF_PARTS_CONFIG")).get("links", {})
        except CiwfError:
            options = {"online": "never"}
        gha.write_outputs({"online": str(links_online(gha.env("CIWF_EVENT"), options)).lower()})
        return 0
    if arg not in CHECK_PARTS:
        raise CiwfError(f"usage: python -m ciwf.checks {{{','.join(CHECK_PARTS)},links-online,merge}}")
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    files = languages.list_files(root, [])
    options = parse_config(gha.env("CIWF_PARTS_CONFIG")).get(arg, {})
    event = gha.env("CIWF_EVENT")
    sarif = None
    if arg == "docker" and event == "schedule":
        os.makedirs(sarif_dir, exist_ok=True)
        sarif = os.path.join(sarif_dir, f"hadolint-{gha.slug(root)}.sarif")
    planners: dict[str, Callable[[], tuple[list[dict], str]]] = {
        "shell": lambda: plan_shell(root, files, options, lambda p: read_head(root, p)),
        "spell": lambda: plan_spell(root, files),
        "docker": lambda: plan_docker(root, files, options, sarif),
        "patterns": lambda: plan_patterns(root, gha.env("AST_GREP_VERSION")),
        "imports": lambda: plan_imports(root, gha.env("IMPORT_LINTER_VERSION")),
        "markdown": lambda: plan_markdown(root, files, gha.env("MARKDOWNLINT_CLI2_VERSION")),
        "links": lambda: plan_links(root, files, event, options),
    }
    checks, reason = planners[arg]()
    result = entry(checks, reason)
    if sarif and result["checks"]:
        finish_sarif(sarif, root, result)
    if result["status"] == "not-run":
        gha.annotate("notice", f"{arg}: not run ({reason})")
    data = load(store_path)
    data[arg] = result
    with open(store_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"{arg}: {result['status']}" + (f" ({result['reason']})" if result["reason"] else ""))
    return 0


if __name__ == "__main__":
    gha.run_main(main)
