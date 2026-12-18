"""lint.yml: prek on the change, then the repository's own recipe or the built-in checks per language.

Each check records pass | fail | error (error: the tool is missing or could not start). The
verdict is `error` if any check errored, `fail` if any failed, `pass` if one ran, else `empty`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable

from ciwf import gha, languages
from ciwf.cargo import cargo_metadata, cargo_workspaces
from ciwf.gha import CiwfError, run


def js_install(pkg_dir: str, root_abs: str) -> tuple[list[str], str] | None:
    """(frozen, script-free install command, its directory) for the lockfile nearest to pkg_dir."""
    d = pkg_dir
    while True:
        for lock, cmd in (
            ("package-lock.json", ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"]),
            ("pnpm-lock.yaml", ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts", "--prefer-offline"]),
            ("yarn.lock", ["yarn", "install", "--frozen-lockfile", "--ignore-scripts", "--prefer-offline"]),
            ("bun.lock", ["bun", "install", "--frozen-lockfile", "--ignore-scripts"]),
        ):
            if os.path.isfile(os.path.join(d, lock)):
                return cmd, d
        if os.path.abspath(d) == root_abs or d in (".", ""):
            return None
        d = os.path.dirname(d) or "."


def rust_workspaces(root: str, files: list[str], metadata: Callable[[str], dict] = cargo_metadata) -> list[dict]:
    """Cargo workspace roots under root, from `cargo metadata`, not directory ancestry: a nested
    project with its own [workspace] is its own entry. Paths in `files` are root-relative."""
    at = lambda d: gha.from_root(d, root) if d != "." else root
    manifests = sorted(at(p) for p in files if os.path.basename(p) == "Cargo.toml")
    return cargo_workspaces(manifests, metadata, os.getcwd())


def cache_workspaces(workspaces: list[dict]) -> str:
    """Swatinem/rust-cache `workspaces` lines (`<dir> -> target`) for the workspaces cargo resolved."""
    return "\n".join(f"{ws['target']} -> target" for ws in workspaces if "error" not in ws)


def plan_checks(cfg: dict, files: list[str], metadata: Callable[[str], dict] = cargo_metadata) -> list[dict]:
    """-> [{name, cmd, cwd}] in run order. Paths in `files` are root-relative."""
    root = cfg["root"]
    at = lambda d: gha.from_root(d, root) if d != "." else root
    checks: list[dict] = []
    if os.path.isfile(os.path.join(root, ".pre-commit-config.yaml")):
        if cfg["event"] == "pull_request" and cfg["base_sha"]:
            cmd = ["prek", "run", "--show-diff-on-failure", "--from-ref", cfg["base_sha"], "--to-ref", "HEAD"]
        else:
            cmd = ["prek", "run", "--show-diff-on-failure", "--all-files"]
        checks.append({"name": "prek", "cmd": cmd, "cwd": root})
    else:
        gha.annotate("notice", f"no .pre-commit-config.yaml under '{root}': prek skipped")
    if cfg["recipe_listed"]:
        checks.append({"name": f"just {cfg['recipe']}", "cmd": ["just", cfg["recipe"]], "cwd": root})
        return checks
    langs = cfg["languages"]
    if "rust" in langs:
        for ws in rust_workspaces(root, files, metadata):
            d = ws["target"]
            if "error" in ws:
                gha.annotate("warning", ws["error"])
            checks.append({"name": "cargo-fmt", "cmd": ["cargo", "fmt", "--all", "--check"], "cwd": d})
            checks.append(
                {
                    "name": "clippy",
                    "cmd": ["cargo", "clippy", "--workspace", "--all-targets", "--locked", "--", "-D", "warnings"],
                    "cwd": d,
                }
            )
    if "js" in langs:
        # Biome lints and format-checks every JS, TS and JSON file under root, with the repository's
        # biome.json when it has one. It runs before the install, so node_modules does not exist yet.
        # It skips git-ignored files, such as a target/ that clippy or the Rust cache wrote.
        vcs = ["--vcs-enabled=true", "--vcs-client-kind=git", "--vcs-use-ignore-file=true", f"--vcs-root={os.getcwd()}"]
        checks.append({"name": "biome", "cmd": ["biome", "ci", *vcs, "."], "cwd": root})
        tsconfigs = sorted(p for p in files if os.path.basename(p) == "tsconfig.json")
        if not tsconfigs:
            gha.annotate("notice", "js: no tsconfig.json, so no type check")
        installed = set()
        for t in tsconfigs:
            d = at(os.path.dirname(t) or ".")
            install = js_install(d, os.path.abspath(root))
            if install and install[1] not in installed:
                installed.add(install[1])
                checks.append({"name": "js-install", "cmd": install[0], "cwd": install[1]})
            checks.append({"name": "tsc", "cmd": ["npx", "--no-install", "tsc", "--noEmit", "-p", "tsconfig.json"], "cwd": d})
    if "python" in langs:
        ruff = f"ruff@{cfg['ruff_version']}"
        checks.append({"name": "ruff-check", "cmd": ["uvx", ruff, "check", "."], "cwd": root})
        checks.append({"name": "ruff-format", "cmd": ["uvx", ruff, "format", "--check", "."], "cwd": root})
        if os.path.isfile(os.path.join(root, "pyrightconfig.json")) or "[tool.pyright]" in _read(
            os.path.join(root, "pyproject.toml")
        ):
            if os.path.isfile(os.path.join(root, "uv.lock")):
                checks.append({"name": "uv-sync", "cmd": ["uv", "sync", "--frozen"], "cwd": root})
            pyright = ["uv", "run", "--with", f"pyright[nodejs]=={cfg['pyright_version']}", "pyright"]
            checks.append({"name": "pyright", "cmd": pyright, "cwd": root})
    if "go" in langs:
        # `./...` stops at module boundaries, so every module root is linted on its own.
        for d in sorted({os.path.dirname(p) or "." for p in files if os.path.basename(p) == "go.mod"}):
            checks.append({"name": "go-vet", "cmd": ["go", "vet", "./..."], "cwd": at(d)})
            checks.append({"name": "golangci-lint", "cmd": ["golangci-lint", "run", "./..."], "cwd": at(d)})
    return checks


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def recipe_listed(recipe: str, root: str) -> bool:
    if not recipe:
        return False
    try:
        out = subprocess.run(["just", "--summary"], cwd=root, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        gha.annotate(
            "notice", f"recipe '{recipe}' requested but `just --summary` failed under '{root}'; using the built-in checks"
        )
        return False
    listed = recipe in out.split()
    if not listed:
        gha.annotate("notice", f"recipe '{recipe}' is not in the justfile under '{root}'; using the built-in checks")
    return listed


RANK = {"pass": 0, "fail": 1, "error": 2}


def outcome(results: dict[str, dict]) -> str:
    statuses = [r["status"] for r in results.values()]
    if "error" in statuses:
        return "error"
    if "fail" in statuses:
        return "fail"
    return "pass" if "pass" in statuses else "empty"


def main() -> int:
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    if sys.argv[1:] == ["rust-workspaces"]:
        files = languages.list_files(root, languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")))
        gha.write_outputs({"workspaces": cache_workspaces(rust_workspaces(root, files))})
        return 0
    recipe = gha.env("CIWF_RECIPE")
    if recipe and not recipe.replace("-", "").replace("_", "").replace(":", "").isalnum():
        raise CiwfError(f"recipe must be a just recipe name, not '{recipe}'")
    cfg = {
        "root": root,
        "languages": json.loads(gha.env("CIWF_LANGUAGES_RESOLVED", "[]")),
        "event": gha.env("CIWF_EVENT"),
        "base_sha": gha.env("CIWF_BASE_SHA"),
        "recipe": recipe,
        "recipe_listed": recipe_listed(recipe, root),
        "ruff_version": gha.env("RUFF_VERSION"),
        "pyright_version": gha.env("PYRIGHT_VERSION"),
    }
    files = languages.list_files(root, languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")))
    results: dict[str, dict] = {}
    for c in plan_checks(cfg, files):
        rc = run(c["cmd"], cwd=c["cwd"])
        status = "pass" if rc == 0 else ("error" if rc == 127 else "fail")
        # One entry per tool: the worst status over every directory it ran in.
        prev = results.get(c["name"])
        if prev is None or RANK[status] > RANK[prev["status"]]:
            results[c["name"]] = {"status": status, "cwd": c["cwd"], "rc": rc}
        if status != "pass":
            gha.annotate("error", f"{c['name']} {'failed' if status == 'fail' else 'could not run'} in {c['cwd']} (exit {rc})")
    verdict = outcome(results)
    enforce = gha.env_bool("CIWF_ENFORCE", True)
    gha.write_outputs(
        {
            "verdict": verdict,
            "languages": json.dumps(cfg["languages"], separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
        }
    )
    lines = [
        f"### lint: {verdict}",
        "",
        f"Root: `{root}`. Languages: `{json.dumps(cfg['languages'])}`.",
        "",
        "| Check | Status | Directory |",
        "|---|---|---|",
    ]
    lines += [f"| {k} | {v['status']} | `{v['cwd']}` |" for k, v in results.items()]
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 1 if verdict in ("fail", "error") and enforce else 0


if __name__ == "__main__":
    gha.run_main(main)
