"""lint.yml `typecheck` part: one step per language (docs/lint.md, design §4.4).

    python -m ciwf.typecheck <ts|python|rust|go|shell|terraform>   # one step; appends to CIWF_TYPECHECK_FILE
    python -m ciwf.typecheck merge                                  # the part's result and verdict

Per language the status is pass, fail, error (a tool could not start), not-run (no configured
checker; never a pass) or covered (Rust: the `lang` part's clippy already type-checks every
target, so cargo check would compile twice). With typecheck-required, not-run fails.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Callable

from ciwf import gha, languages
from ciwf.cargo import cargo_metadata
from ciwf.gha import CiwfError
from ciwf.lint import js_install, rust_workspaces
from ciwf.setup_ci import cargo_metadata as setup_cargo_metadata
from ciwf.setup_ci import check_target_dirs

LANGS = ("ts", "python", "rust", "go", "shell", "terraform")
RANK = {"pass": 0, "covered": 0, "not-run": 1, "fail": 2, "error": 3}
SHELLS = ("bash", "sh", "zsh")


def jsonc(text: str) -> dict:
    """tsconfig.json is JSONC: drop comments outside strings and trailing commas, then parse."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(c)
        i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    try:
        data = json.loads(cleaned or "{}")
    except json.JSONDecodeError as exc:
        raise CiwfError(f"cannot parse tsconfig: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def check(name: str, cmd: list[str], cwd: str) -> dict:
    return {"name": name, "cmd": cmd, "cwd": cwd}


def refusal(name: str, cwd: str, reason: str) -> dict:
    """A check that fails without running: the configuration would pass vacuously."""
    return {"name": name, "cmd": [], "cwd": cwd, "refuse": reason}


# --- TypeScript -----------------------------------------------------------------------------------

PM_RUN = {"npm": ["npm", "run"], "pnpm": ["pnpm", "run"], "yarn": ["yarn", "run"], "bun": ["bun", "run"]}


def referenced(root_abs: str, project_dirs: list[str]) -> set[str]:
    """Project directories that another project's `references` reach, so `tsc -b` there covers them."""
    refs: set[str] = set()
    for d in project_dirs:
        cfg = jsonc(_read(os.path.join(root_abs, d, "tsconfig.json")))
        for r in cfg.get("references") or []:
            path = r.get("path") if isinstance(r, dict) else None
            if isinstance(path, str):
                target = os.path.normpath(os.path.join(d, path))
                if target.endswith(".json"):
                    target = os.path.dirname(target) or "."
                refs.add(target.replace(os.sep, "/"))
    return refs


def solution(cfg: dict) -> bool:
    """A solution config: no files of its own, only references."""
    return cfg.get("files") == [] and bool(cfg.get("references"))


def project_config(at: str, words: list[str]) -> dict:
    """The tsconfig a tsc command line checks: `-p`/`--project <file or dir>`, else tsconfig.json."""
    target = "tsconfig.json"
    for i, w in enumerate(words[:-1]):
        if w in ("-p", "--project"):
            target = words[i + 1]
    path = os.path.join(at, target)
    if os.path.isdir(path):
        path = os.path.join(path, "tsconfig.json")
    return jsonc(_read(path))


def script_words(script: str) -> list[str]:
    """A package script split as the shell splits it, so a quoted `-p "tsconfig.json"` is one word."""
    try:
        return shlex.split(script)
    except ValueError:
        return script.split()


def vacuous_script(script: str, at: str) -> bool:
    """`tsc --noEmit` on a solution config (`"files": []` plus references) checks nothing, with or
    without `-p`. `tsc -b` builds the references and is not vacuous."""
    words = script_words(script)
    if "tsc" not in words or "--noEmit" not in words or {"-b", "--build"} & set(words):
        return False
    return solution(project_config(at, words))


def ts_project(d: str, at: str, files: list[str], pm: str) -> list[dict]:
    """The checks of one tsconfig.json project: the package's typecheck script or tsc, plus the
    framework checkers the script does not already call."""
    cfg = jsonc(_read(os.path.join(at, "tsconfig.json")))
    script = (jsonc(_read(os.path.join(at, "package.json"))).get("scripts") or {}).get("typecheck")
    if isinstance(script, str) and vacuous_script(script, at):
        reason = (
            f'{d}/package.json typecheck runs `tsc --noEmit` on a tsconfig with "files": [] and references, '
            "which checks nothing; use `tsc -b`"
        )
        checks = [refusal("typecheck-script", at, reason)]
    elif isinstance(script, str):
        checks = [check("typecheck-script", [*PM_RUN[pm], "typecheck"], at)]
    else:
        tsc = ["-b"] if cfg.get("references") else ["--noEmit", "-p", "tsconfig.json"]
        checks = [check("tsc", ["npx", "--no-install", "tsc", *tsc], at)]
    words = script_words(script) if isinstance(script, str) else []
    prefix = "" if d == "." else d + "/"
    if "vue-tsc" not in words and any(p.startswith(prefix) and p.endswith(".vue") for p in files):
        checks.append(check("vue-tsc", ["npx", "--no-install", "vue-tsc", "--noEmit"], at))
    astro = any((os.path.dirname(p) or ".") == d and os.path.basename(p).startswith("astro.config.") for p in files)
    # `astro sync` only generates types; only `astro check` checks the templates.
    if astro and "astro check" not in " ".join(words):
        checks.append(check("astro-check", ["npx", "--no-install", "astro", "check"], at))
    return checks


def plan_ts(root: str, files: list[str]) -> tuple[list[dict], str]:
    root_abs = os.path.abspath(root)
    dirs = sorted({os.path.dirname(p) or "." for p in files if os.path.basename(p) == "tsconfig.json"})
    if not dirs:
        return [], "no tsconfig.json"
    covered = referenced(root_abs, dirs)
    checks: list[dict] = []
    installed: set[str] = set()
    for d in dirs:
        if d in covered:
            continue
        at = gha.from_root(d, root) if d != "." else root
        install = js_install(at, root_abs)
        if install and install[1] not in installed:
            installed.add(install[1])
            if not os.path.isdir(os.path.join(install[1], "node_modules")):
                checks.append(check("js-install", install[0], install[1]))
        checks += ts_project(d, at, files, install[0][0] if install else "npm")
    return checks, ""


# --- Python ---------------------------------------------------------------------------------------


def section(text: str, header: str) -> str | None:
    """The body of a TOML or INI section, or None when the section is absent."""
    m = re.search(rf"^\[{re.escape(header)}\]\s*$", text, re.MULTILINE)
    if not m:
        return None
    rest = text[m.end() :]
    nxt = re.search(r"^\[", rest, re.MULTILINE)
    return rest[: nxt.start()] if nxt else rest


def python_checkers(root: str) -> dict[str, bool]:
    """checker -> whether its config names the files to check (mypy `files`)."""
    pyproject = _read(os.path.join(root, "pyproject.toml"))
    found: dict[str, bool] = {}
    if os.path.isfile(os.path.join(root, "pyrightconfig.json")) or section(pyproject, "tool.pyright") is not None:
        found["pyright"] = True
    mypy_body = section(pyproject, "tool.mypy")
    for ini in ("mypy.ini", ".mypy.ini", "setup.cfg"):
        body = section(_read(os.path.join(root, ini)), "mypy")
        if body is not None:
            mypy_body = body
            break
    if mypy_body is not None:
        found["mypy"] = bool(re.search(r"^\s*files\s*=", mypy_body, re.MULTILINE))
    return found


def locked_package(root: str, name: str) -> bool:
    return re.search(rf'^name = "{re.escape(name)}"$', _read(os.path.join(root, "uv.lock")), re.MULTILINE) is not None


def plan_python(root: str, versions: dict[str, str]) -> tuple[list[dict], str]:
    checkers = python_checkers(root)
    if not checkers:
        gha.annotate("notice", "typecheck / python: no pyright or mypy configuration; add pyright (uv add --dev pyright)")
        return [], "no pyright or mypy configuration (the ciwf default is pyright)"
    checks: list[dict] = []
    locked = os.path.isfile(os.path.join(root, "uv.lock"))
    if locked:
        workspace = section(_read(os.path.join(root, "pyproject.toml")), "tool.uv.workspace") is not None
        checks.append(check("uv-sync", ["uv", "sync", "--locked", *(["--all-packages"] if workspace else [])], root))
    for tool, has_files in checkers.items():
        spec = f"pyright[nodejs]=={versions['pyright']}" if tool == "pyright" else f"mypy=={versions['mypy']}"
        if locked and locked_package(root, tool):
            cmd = ["uv", "run", "--locked", tool]
        elif locked:
            cmd = ["uv", "run", "--locked", "--with", spec, tool]
        else:
            cmd = ["uv", "run", "--no-project", "--with", spec, tool]
        if tool == "mypy" and not has_files:
            cmd.append(".")
        checks.append(check(tool, cmd, root))
    return checks, ""


# --- Rust, Go, shell, Terraform -------------------------------------------------------------------


def plan_rust(
    root: str,
    files: list[str],
    covered: bool,
    metadata: Callable[[str], dict] = cargo_metadata,
    guard: Callable[[list[str]], None] | None = None,
) -> tuple[list[dict], str]:
    if covered:
        return [], "covered by clippy (lang part)"
    workspaces = rust_workspaces(root, files, metadata)
    if guard is not None:
        # §20.5: never compile into a target directory outside the workspace.
        try:
            guard([ws["target"] for ws in workspaces if "error" not in ws])
        except CiwfError as exc:
            return [refusal("cargo-target-dir", root, str(exc))], ""
    checks = []
    for ws in workspaces:
        if "error" in ws:
            gha.annotate("warning", ws["error"])
        locked = ["--locked"] if ws.get("locked") else []
        checks.append(check("cargo-check", ["cargo", "check", "--workspace", "--all-targets", *locked], ws["target"]))
    return checks, "" if checks else "no Cargo workspace"


def target_guard(roots: list[str]) -> None:
    """setup-ci's CARGO_TARGET_DIR check (the variables, then Cargo's resolved target_directory)."""
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    rels = [os.path.relpath(os.path.realpath(r), os.path.realpath(ws)) for r in roots]
    check_target_dirs(ws, rels, dict(os.environ), setup_cargo_metadata)


def plan_go(root: str, files: list[str]) -> tuple[list[dict], str]:
    if "go.work" in files:
        return [check("go-build", ["go", "build", "work"], root), check("go-vet", ["go", "vet", "work"], root)], ""
    checks = []
    for d in sorted({os.path.dirname(p) or "." for p in files if os.path.basename(p) == "go.mod"}):
        at = gha.from_root(d, root) if d != "." else root
        checks += [check("go-build", ["go", "build", "./..."], at), check("go-vet", ["go", "vet", "./..."], at)]
    return checks, "" if checks else "no go.mod"


def shell_of(path: str, head: str) -> str | None:
    first = head.split("\n", 1)[0]
    if first.startswith("#!"):
        words = first[2:].split()
        if words and os.path.basename(words[0]) == "env":
            words = [w for w in words[1:] if not w.startswith("-")]
        name = os.path.basename(words[0]) if words else ""
        return name if name in SHELLS else None
    ext = os.path.splitext(path)[1]
    return {".sh": "sh", ".bash": "bash", ".zsh": "zsh"}.get(ext)


def plan_shell(root: str, files: list[str], read: Callable[[str], str] | None = None) -> tuple[list[dict], str]:
    read = read or (lambda rel: _read(os.path.join(root, rel))[:200])
    groups: dict[str, list[str]] = {}
    for p in files:
        sh = shell_of(p, read(p))
        if sh:
            groups.setdefault(sh, []).append(p)
    checks = []
    for sh, paths in sorted(groups.items()):
        for p in paths:
            checks.append(check(f"{sh} -n", [sh, "-n", p], root))
    return checks, "" if checks else "no shell scripts"


def plan_terraform(root: str, files: list[str]) -> tuple[list[dict], str]:
    dirs = sorted({os.path.dirname(p) or "." for p in files if p.endswith(".tf")})
    if not dirs:
        return [], "no .tf files"
    tool = "terraform" if shutil.which("terraform") else ("tofu" if shutil.which("tofu") else "")
    if not tool:
        return [], "no terraform or tofu on PATH; add one to mise.toml"
    checks = []
    for d in dirs:
        at = gha.from_root(d, root) if d != "." else root
        checks.append(check(f"{tool}-init", [tool, "init", "-backend=false", "-input=false", "-no-color"], at))
        checks.append(check(f"{tool}-validate", [tool, "validate", "-no-color"], at))
    return checks, ""


# --- run and merge --------------------------------------------------------------------------------


def worst(statuses: list[str]) -> str:
    return max(statuses, key=lambda s: RANK[s]) if statuses else "pass"


def run_checks(checks: list[dict], runner: Callable[..., int] = gha.run) -> dict[str, dict]:
    """Every check runs, so one failure does not hide another. A failed install stops nothing either:
    the checks after it fail on their own, with their own message."""
    results: dict[str, dict] = {}
    for c in checks:
        if "refuse" in c:
            gha.annotate("error", c["refuse"])
            status, rc = "fail", None
        else:
            rc = runner(c["cmd"], cwd=c["cwd"], **({"stdout": c["stdout"]} if "stdout" in c else {}))
            status = "pass" if rc == 0 else ("error" if rc == 127 else "fail")
            if status != "pass":
                gha.annotate(
                    "error", f"{c['name']} {'failed' if status == 'fail' else 'could not run'} in {c['cwd']} (exit {rc})"
                )
        prev = results.get(c["name"])
        if prev is None or RANK[status] > RANK[prev["status"]]:
            results[c["name"]] = {"status": status, "cwd": c["cwd"], "rc": rc}
    return results


def language_result(lang: str, checks: list[dict], reason: str, covered: bool, runner=gha.run) -> dict | None:
    if not checks:
        if lang in ("shell", "terraform") and reason.startswith("no ") and "PATH" not in reason:
            return None  # nothing of that language under root
        return {"status": "covered" if covered else "not-run", "reason": reason, "checks": {}}
    results = run_checks(checks, runner)
    return {"status": worst([r["status"] for r in results.values()]), "checks": results}


def merge(entries: dict[str, dict], required: bool) -> dict:
    """The part result: languages plus a status. not-run fails only when typecheck-required is true."""
    langs = {}
    for lang, e in entries.items():
        if e["status"] == "not-run" and required:
            e = {**e, "status": "fail", "reason": f"{e.get('reason', '')}; typecheck-required is true"}
            gha.annotate("error", f"typecheck / {lang}: not run ({e['reason']})")
        langs[lang] = e
    statuses = [e["status"] for e in langs.values()]
    if not statuses:
        status = "empty"
    elif "error" in statuses:
        status = "error"
    elif "fail" in statuses:
        status = "fail"
    elif any(s in ("pass", "covered") for s in statuses):
        status = "pass"
    else:
        status = "not-run"
    return {"status": status, "languages": langs}


def load(path: str) -> dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def main() -> int:
    store = gha.env("CIWF_TYPECHECK_FILE") or os.path.join(os.environ.get("RUNNER_TEMP", "."), "ciwf-typecheck.json")
    arg = sys.argv[1] if len(sys.argv) == 2 else ""
    if arg == "merge":
        part = merge(load(store), gha.env_bool("CIWF_TYPECHECK_REQUIRED", False))
        gha.write_outputs({"typecheck": json.dumps(part, separators=(",", ":")), "status": part["status"]})
        lines = [f"### typecheck: {part['status']}", "", "| Language | Status | Note |", "|---|---|---|"]
        lines += [f"| {k} | {v['status']} | {v.get('reason', '')} |" for k, v in part["languages"].items()]
        gha.write_summary("\n".join(lines))
        print("\n".join(lines))
        return 0
    if arg == "guard":
        # lint.yml runs this before any Rust cache restore or compile (§20.5).
        root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
        files = languages.list_files(root, languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")))
        try:
            target_guard([ws["target"] for ws in rust_workspaces(root, files) if "error" not in ws])
        except CiwfError as exc:
            gha.annotate("error", f"{exc}; the Rust cache, clippy and cargo check do not run")
            gha.write_outputs({"blocked": "true"})
            return 0
        gha.write_outputs({"blocked": "false"})
        return 0
    if arg not in LANGS:
        raise CiwfError(f"usage: python -m ciwf.typecheck {{{','.join(LANGS)},merge,guard}}")
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    files = languages.list_files(root, languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")))
    covered = arg == "rust" and gha.env("CIWF_CLIPPY_RAN") == "true"
    versions = {"pyright": gha.env("PYRIGHT_VERSION"), "mypy": gha.env("MYPY_VERSION")}
    planners: dict[str, Callable[[], tuple[list[dict], str]]] = {
        "ts": lambda: plan_ts(root, files),
        "python": lambda: plan_python(root, versions),
        "rust": lambda: plan_rust(root, files, covered, guard=target_guard),
        "go": lambda: plan_go(root, files),
        "shell": lambda: plan_shell(root, files),
        "terraform": lambda: plan_terraform(root, files),
    }
    checks, reason = planners[arg]()
    entry = language_result(arg, checks, reason, covered)
    if entry is not None:
        data = load(store)
        data[arg] = entry
        with open(store, "w", encoding="utf-8") as f:
            json.dump(data, f)
        print(f"typecheck / {arg}: {entry['status']}" + (f" ({entry['reason']})" if entry.get("reason") else ""))
    return 0


if __name__ == "__main__":
    gha.run_main(main)
