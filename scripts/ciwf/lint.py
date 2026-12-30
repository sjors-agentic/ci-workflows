"""lint.yml: prek on the change, then the repository's own task or the built-in checks per language.

Each check records pass | fail | error (error: the tool is missing or could not start). The
verdict is `error` if any check errored, `fail` if any failed, `pass` if one ran, else `empty`.
"""

from __future__ import annotations

import json
import os
import re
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


class FeatureError(CiwfError):
    """The `clippy-features` input is not empty, 'all' or a list of feature names."""


def feature_name(name: str) -> bool:
    """A Cargo feature name: `_`, a digit or an XID start character first, then XID continue
    characters and `-`, `+`, `.`, `/`, `:`. `str.isidentifier` applies the XID rules."""
    if not name:
        return False
    first = name[0] == "_" or name[0].isdecimal() or name[0].isidentifier()
    return first and all(("a" + c).isidentifier() or c in "-+./:" for c in name[1:])


def clippy_feature_args(text: str) -> list[str]:
    """The `clippy-features` input as clippy flags. Empty is today's behaviour (the default
    features), `all` is `--all-features`, and anything else is a comma or space separated list of
    feature names for `--features`."""
    text = (text or "").strip()
    if not text:
        return []
    if text == "all":
        return ["--all-features"]
    names = [n for n in re.split(r"[,\s]+", text) if n]
    if not names or not all(feature_name(n) for n in names):
        raise FeatureError(f"clippy-features must be empty, 'all' or a list of feature names, not '{text}'")
    return ["--features", ",".join(names)]


# The opt-in parts that wrap one tool each (ciwf.checks).
CHECK_PARTS = ("shell", "spell", "docker", "patterns", "imports", "markdown", "links")
PARTS = ("prek", "lang", "typecheck", "config", *CHECK_PARTS)
V1_PARTS = ["prek", "lang"]
# Every part that is not v1: it runs this repository's scripts from the ci-workflows checkout, and the
# verdict step decides the exit code.
V2_PARTS = frozenset(PARTS) - frozenset(V1_PARTS)
# With the typecheck part on, these lang checks move to its per-language steps (ciwf.typecheck).
TYPECHECK_MOVES = frozenset({"js-install", "tsc", "uv-sync", "pyright", "go-vet"})


def parse_parts(text: str) -> list[str]:
    """The `parts` input: a JSON array of part names (PARTS). Empty means v1's prek and lang."""
    text = (text or "").strip()
    if not text:
        return list(V1_PARTS)
    try:
        parts = json.loads(text)
    except json.JSONDecodeError:
        parts = None
    if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
        raise CiwfError(f'parts must be a JSON array, for example \'["prek","lang","typecheck","config"]\'; got \'{text}\'')
    unknown = [p for p in parts if p not in PARTS]
    if unknown:
        raise CiwfError(f"parts: unknown {', '.join(unknown)}. Known: {', '.join(PARTS)}")
    return [p for p in PARTS if p in parts]


def leg_parts(parts: list[str], group: str) -> tuple[list[str], bool]:
    """typecheck-job splits the job in two matrix legs: `lint` runs every part but typecheck (and
    leaves tsc, pyright and go vet to the other leg), `typecheck` runs typecheck alone. `all` is the
    one-job form. -> (this leg's parts, whether the typecheck part runs in the other leg)."""
    if group == "all":
        return parts, False
    if "typecheck" not in parts:
        raise CiwfError('typecheck-job is true, but parts has no "typecheck"')
    if group == "typecheck":
        return ["typecheck"], False
    return [p for p in parts if p != "typecheck"], True


def plan_checks(cfg: dict, files: list[str], metadata: Callable[[str], dict] = cargo_metadata) -> list[dict]:
    """-> [{name, cmd, cwd}] in run order. Paths in `files` are root-relative."""
    parts = cfg.get("parts", V1_PARTS)
    checks = plan_v1_checks(cfg, files, metadata, prek="prek" in parts, lang="lang" in parts)
    if "typecheck" in parts or cfg.get("typecheck_elsewhere"):
        checks = [c for c in checks if c["name"] not in TYPECHECK_MOVES]
    return checks


def release_pr(event: str, head_ref: str, head_repo: str, repo: str) -> bool:
    """A release-please PR from this repository, not a fork: the rule of lint.yml's exact-head step."""
    return event == "pull_request" and head_ref.startswith("release-please--") and head_repo == repo


def release_lock() -> int:
    """release-please is meant to update Cargo.lock with the versions it bumps, and a lint task need
    not pass --locked, so a stale lock would fail only the release build
    (docs/release-please.md#cargo-workspaces).

    lint.yml runs this in a step of its own, before any step that loads a Taskfile: loading one can run
    repository shell code that rewrites the lock. On a release PR with a Cargo.lock, the `rc` output is
    the exit code that the Lint step counts as the cargo-lock check."""
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    release = release_pr(gha.env("CIWF_EVENT"), gha.env("CIWF_HEAD_REF"), gha.env("CIWF_HEAD_REPO"), gha.env("CIWF_REPO"))
    if release and os.path.isfile(os.path.join(root, "Cargo.lock")):
        cmd = ["cargo", "metadata", "--locked", "--format-version", "1"]
        gha.write_outputs({"rc": str(run(cmd, cwd=root, stdout=os.devnull))})
    return 0


def prek_check(cfg: dict) -> dict | None:
    root = cfg["root"]
    if not os.path.isfile(os.path.join(root, ".pre-commit-config.yaml")):
        gha.annotate("notice", f"no .pre-commit-config.yaml under '{root}': prek skipped")
        return None
    if cfg["event"] == "pull_request" and cfg["base_sha"]:
        cmd = ["prek", "run", "--show-diff-on-failure", "--from-ref", cfg["base_sha"], "--to-ref", "HEAD"]
    else:
        cmd = ["prek", "run", "--show-diff-on-failure", "--all-files"]
    check: dict = {"name": "prek", "cmd": cmd, "cwd": root}
    skip = skip_hooks(cfg.get("skip_hooks", ""))
    if skip:
        # prek, like pre-commit, skips the hook ids that SKIP names.
        gha.annotate("notice", f"prek skips the hooks {', '.join(skip)} (skip-hooks)")
        check["env"] = {**os.environ, "SKIP": ",".join(skip)}
    return check


HOOK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


def skip_hooks(text: str) -> list[str]:
    """The `skip-hooks` input: hook ids separated by commas or whitespace."""
    ids = [i for i in re.split(r"[,\s]+", text.strip()) if i]
    bad = [i for i in ids if not HOOK_ID.match(i)]
    if bad:
        raise CiwfError(f"skip-hooks must name prek hook ids, not {', '.join(repr(b) for b in bad)}")
    return ids


def plan_v1_checks(
    cfg: dict, files: list[str], metadata: Callable[[str], dict], *, prek: bool = True, lang: bool = True
) -> list[dict]:
    root = cfg["root"]
    at = lambda d: gha.from_root(d, root) if d != "." else root
    first = prek_check(cfg) if prek else None
    checks: list[dict] = [first] if first else []
    if not lang:
        return checks
    if cfg["task_listed"]:
        checks.append({"name": f"task {cfg['task']}", "cmd": ["task", cfg["task"]], "cwd": root})
        return checks
    langs = cfg["languages"]
    if "rust" in langs:
        for ws in rust_workspaces(root, files, metadata):
            d = ws["target"]
            if "error" in ws:
                gha.annotate("warning", ws["error"])
            checks.append({"name": "cargo-fmt", "cmd": ["cargo", "fmt", "--all", "--check"], "cwd": d})
            if not cfg.get("clippy_skip"):
                checks.append(
                    {
                        "name": "clippy",
                        "cmd": [
                            "cargo",
                            "clippy",
                            "--workspace",
                            "--all-targets",
                            "--locked",
                            *clippy_feature_args(cfg.get("clippy_features", "")),
                            "--",
                            "-D",
                            "warnings",
                        ],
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


class TaskUnavailable(CiwfError):
    """task-required is true and the Taskfile cannot be listed or lacks the task."""


def task_listed(task: str, root: str, required: bool = False) -> bool:
    """Whether the Taskfile under root lists task. With required, a listing failure or a missing task raises TaskUnavailable instead of falling back to the built-ins."""
    if not task:
        return False
    try:
        out = subprocess.run(["task", "--list-all", "--json"], cwd=root, capture_output=True, text=True, check=True).stdout
        # `task` is the name a caller types; `name` can carry a namespace label, so aliases are added too.
        listing = json.loads(out)["tasks"]
        names = {t.get("task") or t["name"] for t in listing} | {a for t in listing for a in t.get("aliases") or []}
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as exc:
        message = f"task '{task}' requested but `task --list-all --json` failed under '{root}'"
        if required:
            raise TaskUnavailable(
                f"{message} ({_listing_cause(exc)}); task-required is true, so the built-in checks are not used"
            ) from exc
        gha.annotate("notice", f"{message}; using the built-in checks")
        return False
    listed = task in names
    if not listed:
        message = f"task '{task}' is not in the Taskfile under '{root}'"
        if required:
            raise TaskUnavailable(f"{message}; task-required is true, so the built-in checks are not used")
        gha.annotate("notice", f"{message}; using the built-in checks")
    return listed


def _listing_cause(exc: Exception) -> str:
    """The last stderr line of a failed `task` run, else the exception's own text."""
    if isinstance(exc, subprocess.CalledProcessError):
        lines = (exc.stderr or "").strip().splitlines()
        return f"exit {exc.returncode}: {lines[-1]}" if lines else f"exit {exc.returncode}"
    return f"{type(exc).__name__}: {exc}"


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
    if sys.argv[1:] == ["parts"]:
        skip_hooks(gha.env("CIWF_SKIP_HOOKS"))  # a bad value fails before the language toolchains are set up
        full = parse_parts(gha.env("CIWF_PARTS"))
        # The task runs in the lang part only, and every matrix leg sees the full selection here, so a
        # required task that no part would run fails both legs before any setup.
        if gha.env("CIWF_TASK") and gha.env_bool("CIWF_TASK_REQUIRED") and "lang" not in full:
            raise CiwfError(
                f"task '{gha.env('CIWF_TASK')}' is required (task-required is true) but parts has no \"lang\", "
                'the only part that runs it; add "lang" to parts or set task-required to false'
            )
        parts, elsewhere = leg_parts(full, gha.env("CIWF_GROUP", "all"))
        out = {p: str(p in parts).lower() for p in PARTS}
        out["parts"] = json.dumps(parts, separators=(",", ":"))
        out["v2"] = str(bool(V2_PARTS & set(parts)) or elsewhere).lower()
        out["checks"] = str(bool(set(CHECK_PARTS) & set(parts))).lower()
        out["typecheck-elsewhere"] = str(elsewhere).lower()
        gha.write_outputs(out)
        return 0
    if sys.argv[1:] == ["release-lock"]:
        return release_lock()
    if sys.argv[1:] == ["clippy-elsewhere"]:
        # The typecheck leg skips `cargo check` when the lint leg's built-in clippy covers Rust. A
        # listed task replaces that clippy; an unlisted one falls back to it. Run after the
        # ci-workflows checkout, in both legs' view of the Taskfile, so remote includes resolve.
        group, full = gha.env("CIWF_GROUP", "all"), parse_parts(gha.env("CIWF_PARTS"))
        task = gha.env("CIWF_TASK")
        try:
            covered = group == "typecheck" and "lang" in full and not task_listed(task, root, gha.env_bool("CIWF_TASK_REQUIRED"))
        except TaskUnavailable:
            covered = False  # the lint leg reports the error; this leg keeps its own cargo check
        try:
            # With a bad clippy-features value and no listed task, clippy never runs in the lint leg.
            if covered:
                clippy_feature_args(gha.env("CIWF_CLIPPY_FEATURES"))
        except FeatureError:
            covered = False
        gha.write_outputs({"clippy-elsewhere": str(covered).lower()})
        return 0
    if sys.argv[1:] == ["verdict"]:
        return final_verdict()
    blocked = gha.env("CIWF_RUST_BLOCKED") == "true"
    task = gha.env("CIWF_TASK")
    if task and not task.replace("-", "").replace("_", "").replace(":", "").isalnum():
        raise CiwfError(f"task must be a task name, not '{task}'")
    task_error = ""
    listed = False
    if not blocked:
        try:
            listed = task_listed(task, root, gha.env_bool("CIWF_TASK_REQUIRED"))
        except TaskUnavailable as exc:
            task_error = str(exc)
    cfg = {
        "root": root,
        "languages": json.loads(gha.env("CIWF_LANGUAGES_RESOLVED", "[]")),
        "event": gha.env("CIWF_EVENT"),
        "base_sha": gha.env("CIWF_BASE_SHA"),
        "task": task,
        # A blocked Cargo guard runs no repository command, and Task loading a Taskfile is one.
        "task_listed": listed,
        "ruff_version": gha.env("RUFF_VERSION"),
        "pyright_version": gha.env("PYRIGHT_VERSION"),
        "parts": parse_parts(gha.env("CIWF_PARTS")),
        "typecheck_elsewhere": gha.env("CIWF_TYPECHECK_ELSEWHERE") == "true",
        "clippy_features": gha.env("CIWF_CLIPPY_FEATURES"),
        "skip_hooks": gha.env("CIWF_SKIP_HOOKS"),
    }
    files = languages.list_files(root, languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")))
    results: dict[str, dict] = {}
    resolved = cfg["languages"]
    if blocked:
        # The Cargo target guard failed. A hook or a task could run Cargo as well, so no
        # repository command runs; the one result is the guard's error.
        results["cargo-target-dir"] = {"status": "error", "cwd": root, "rc": None}
    if task_error:
        # task-required: the built-in checks are no substitute for the repository's task, and no
        # other repository command runs. The one result is this error, so the verdict is error.
        gha.annotate("error", task_error)
        results["task-required"] = {"status": "error", "cwd": root, "rc": None}
    checks: list[dict] = []
    if not blocked and not task_error:
        if "rust" in resolved and not cfg["task_listed"] and "lang" in cfg["parts"]:
            try:
                clippy_feature_args(cfg["clippy_features"])
            except FeatureError as exc:
                # A bad input fails one check, not the run: clippy is skipped, the rest still runs, and
                # the verdict is error.
                gha.annotate("error", str(exc))
                results["clippy-features"] = {"status": "error", "cwd": root, "rc": None}
                cfg["clippy_skip"] = True
        checks = plan_checks(cfg, files)

    def record(name: str, cwd: str, rc: int) -> None:
        status = "pass" if rc == 0 else ("error" if rc == 127 else "fail")
        # One entry per tool: the worst status over every directory it ran in.
        prev = results.get(name)
        if prev is None or RANK[status] > RANK[prev["status"]]:
            results[name] = {"status": status, "cwd": cwd, "rc": rc}
        if status != "pass":
            gha.annotate("error", f"{name} {'failed' if status == 'fail' else 'could not run'} in {cwd} (exit {rc})")

    # The release-lock step's result, taken before this step listed the repository's tasks.
    lock_rc = gha.env("CIWF_CARGO_LOCK_RC")
    if lock_rc and not blocked and not task_error:
        record("cargo-lock", root, int(lock_rc))
    for c in checks:
        record(c["name"], c["cwd"], run(c["cmd"], cwd=c["cwd"], **{k: c[k] for k in ("env", "stdout") if k in c}))
    verdict = outcome(results)
    # With any v2 part on, the verdict step after them decides the exit code.
    v2 = V2_PARTS & set(cfg["parts"]) or cfg["typecheck_elsewhere"]
    enforce = gha.env_bool("CIWF_ENFORCE", True) and not v2
    gha.write_outputs(
        {
            "verdict": verdict,
            "task-error": str(bool(task_error)).lower(),
            "languages": json.dumps(resolved, separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
        }
    )
    lines = [
        f"### lint: {verdict}",
        "",
        f"Root: `{root}`. Languages: `{json.dumps(resolved)}`.",
        "",
        "| Check | Status | Directory |",
        "|---|---|---|",
    ]
    lines += [f"| {k} | {v['status']} | `{v['cwd']}` |" for k, v in results.items()]
    skipped = skip_hooks(cfg["skip_hooks"]) if "prek" in results else []
    if skipped:
        lines += ["", f"prek skipped these hooks (skip-hooks): {', '.join(f'`{h}`' for h in skipped)}."]
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 1 if verdict in ("fail", "error") and enforce else 0


PART_RANK = {"pass": 1, "fail": 2, "error": 3}


def absent_part_result() -> dict:
    """The result of a selected check part whose step died before it wrote one."""
    return {"status": "error", "reason": "the step ended without a result", "checks": {}}


def combine(lint_verdict: str, parts: dict[str, str]) -> str:
    """The job verdict over lint's own verdict and each part's status. not-run and empty never pass."""
    statuses = [lint_verdict, *parts.values()]
    ranked = [s for s in statuses if s in PART_RANK]
    return max(ranked, key=PART_RANK.__getitem__) if ranked else "empty"


def final_verdict() -> int:
    """lint.yml's verdict step: lint results plus results.typecheck, results.config and results.<part> for each check part."""
    results = json.loads(gha.env("CIWF_LINT_RESULTS") or "{}")
    parts: dict[str, str] = {}
    typecheck = gha.env("CIWF_TYPECHECK")
    if typecheck:
        results["typecheck"] = json.loads(typecheck)
        parts["typecheck"] = results["typecheck"]["status"]
    if gha.env("CIWF_CONFIG_RAN") == "true":
        config = json.loads(gha.env("CIWF_CONFIG_RESULTS") or "{}")
        status = gha.env("CIWF_CONFIG_VERDICT") or "error"
        results["config"] = {"status": status, "checks": config}
        parts["config"] = status
    # ciwf.checks merge reports the parts that left no result. When it did not run (the helper checkout
    # failed), a selected part with no result here is an error too. The Cargo guard skips parts on purpose.
    checks = json.loads(gha.env("CIWF_CHECKS") or "{}")
    # A required task that failed also ran nothing after it, so no part is absent for lack of a result.
    if gha.env("CIWF_RUST_BLOCKED") != "true" and gha.env("CIWF_TASK_ERROR") != "true":
        selected = parse_parts(gha.env("CIWF_PARTS"))
        for name in CHECK_PARTS:
            if name in selected and name not in checks:
                checks[name] = absent_part_result()
    for name, result in checks.items():
        results[name] = result
        parts[name] = result["status"]
    verdict = combine(gha.env("CIWF_LINT_VERDICT") or "empty", parts)
    gha.write_outputs({"verdict": verdict, "results": json.dumps(results, separators=(",", ":"))})
    print(f"lint verdict: {verdict} ({', '.join(f'{k} {v}' for k, v in parts.items())})")
    return 1 if verdict in ("fail", "error") and gha.env_bool("CIWF_ENFORCE", True) else 0


if __name__ == "__main__":
    gha.run_main(main)
