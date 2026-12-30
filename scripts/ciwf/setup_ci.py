"""actions/setup-ci: the plan, probe, keys, install, Playwright and report steps (docs/setup-ci.md).

Each subcommand is one step of actions/setup-ci/action.yml and reads its inputs from CIWF_*
variables. The cache rules are the design's table T4 and §20.2:

- `may-save` is decided once (`may_save`). Pull requests, tags, releases, dispatches and other
  branches never save, whatever `cache-save` says.
- Every key is `ciwf-v1-<family>-<os>-<arch>-<toolchain>-<lockfile hash>[-<cache-key>]`.
- Only the download stores get a restore prefix, and only without `cache-key`; the Go build
  cache gets none.
- On the pool, the image's host caches serve every family, so no GitHub cache step runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ciwf import gha
from ciwf.gha import CiwfError

KEY_VERSION = "ciwf-v1"
GO_BUILD_KEY_VERSION = "ciwf-v2"  # v2: day stamp and namespace token; no v1 entry may restore
MISE_CONFIGS = ("mise.toml", ".mise.toml", "mise/config.toml", ".config/mise.toml", ".config/mise/config.toml")
# Download stores are content-addressed: a partial restore from an older lockfile is safe.
DOWNLOAD_STORES = ("uv", "pnpm", "npm", "bun", "go-mod")
# Lockfiles per family, in the precedence used when one directory has several JS lockfiles.
JS_LOCKS = (("pnpm", ("pnpm-lock.yaml",)), ("bun", ("bun.lock", "bun.lockb")), ("npm", ("package-lock.json",)))
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
ROUTE = "route this job to ubuntu-latest"


def fail_route(reason: str) -> CiwfError:
    return CiwfError(f"setup-ci needs a hosted runner ({reason}); {ROUTE}")


# --- plan -------------------------------------------------------------------------------------


def may_save(*, cache_save: str, event: str, ref: str, default_branch: str, pool: bool, actor: str, fork: bool) -> bool:
    """T4: the one save decision. No input turns a pull request, tag, release or dispatch save on."""
    if cache_save == "never" or fork or actor == "dependabot[bot]" or event == "pull_request_target":
        return False
    if event == "push":
        return bool(default_branch) and ref == f"refs/heads/{default_branch}"
    if event == "schedule":
        return True
    if event == "merge_group":
        return pool
    return False


def cgroup_cpus(path: str = "/sys/fs/cgroup/cpu.max") -> float | None:
    try:
        with open(path, encoding="utf-8") as f:
            quota, period = f.read().split()[:2]
    except (OSError, ValueError):
        return None
    return None if quota == "max" else int(quota) / int(period)


def pool_class(pool: bool, declared: str, cpus: float | None) -> str:
    """light (pool-x86, 2 CPU) or heavy (pool-x86-large, 4 CPU); none off the pool.

    A runner cannot read the labels its job asked for, so the image's CIWF_POOL_CLASS wins, and the
    container's CPU quota decides otherwise (assumption: the classes keep their 2 and 4 CPU limits)."""
    if not pool:
        return "none"
    if declared in ("light", "heavy"):
        return declared
    cpus = cpus if cpus is not None else float(os.cpu_count() or 1)
    return "heavy" if cpus >= 4 else "light"


def parse_dirs(raw: str, workspace: str) -> list[str]:
    text = raw.strip() or '["."]'
    try:
        dirs = json.loads(text)
    except json.JSONDecodeError:
        dirs = None
    if not isinstance(dirs, list) or not dirs or not all(isinstance(d, str) for d in dirs):
        raise CiwfError(
            f"install-dirs must be a non-empty JSON array of directories, for example '[\".\", \"ui\"]'; got '{text}'"
        )
    out: list[str] = []
    for d in dirs:
        n = gha.normalize_root(d)
        if not os.path.isdir(os.path.join(workspace, n)):
            raise CiwfError(f"install-dirs: '{d}' is not a directory in the repository")
        if n not in out:
            out.append(n)
    return out


def families(dirs: list[str], workspace: str) -> dict[str, list[str]]:
    """family -> the install-dirs that have its lockfile (rust: a Cargo.toml)."""
    found: dict[str, list[str]] = {}

    def has(d: str, name: str) -> bool:
        return os.path.isfile(os.path.join(workspace, d, name))

    for d in dirs:
        if has(d, "uv.lock"):
            found.setdefault("uv", []).append(d)
        js = [fam for fam, locks in JS_LOCKS if any(has(d, lock) for lock in locks)]
        if js:
            if len(js) > 1:
                gha.annotate("notice", f"setup-ci: {d} has lockfiles for {', '.join(js)}; using {js[0]}")
            found.setdefault(js[0], []).append(d)
        if has(d, "go.mod"):
            found.setdefault("go", []).append(d)
        if has(d, "Cargo.toml"):
            found.setdefault("rust", []).append(d)
    return found


def mise_config(workspace: str) -> str:
    return next((c for c in MISE_CONFIGS if os.path.isfile(os.path.join(workspace, c))), "")


def mise_inputs(tools: str, inline: str, existing: str) -> tuple[str, str]:
    """(mise_toml to write, install_args). `tools` is a subset of the repository's mise.toml; with no
    mise.toml and no inline config, `tools` entries with a version (`node@24`) become the config."""
    if inline.strip():
        if existing:
            raise CiwfError(f"mise-toml is set but the repository already has {existing}; drop one of them")
        return inline.rstrip("\n") + "\n", tools
    if existing or not tools.strip():
        return "", tools
    entries = tools.split()
    bad = [t for t in entries if "@" not in t]
    if bad:
        raise CiwfError(f"tools: {', '.join(bad)} need a version (name@version), because the repository has no mise.toml")
    lines = ["[tools]"] + [f'"{t.rsplit("@", 1)[0]}" = "{t.rsplit("@", 1)[1]}"' for t in entries]
    return "\n".join(lines) + "\n", ""


def check_choice(name: str, value: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise CiwfError(f"{name} must be one of {', '.join(choices)}, not '{value}'")
    return value


def plan() -> int:
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    cache_save = check_choice("cache-save", gha.env("CIWF_CACHE_SAVE", "auto"), ("auto", "trusted", "never"))
    check_choice("install", gha.env("CIWF_INSTALL", "auto"), ("auto", "none"))
    rust_cache = check_choice("rust-cache", gha.env("CIWF_RUST_CACHE", "auto"), ("auto", "rust-cache", "none"))
    cache_key = gha.env("CIWF_CACHE_KEY")
    if cache_key and not NAME.match(cache_key):
        raise CiwfError(f"cache-key may hold letters, digits, '.', '_', '+' and '-' only, not '{cache_key}'")
    for name in ("system-packages", "playwright", "cargo-tools"):
        for item in gha.env("CIWF_" + name.upper().replace("-", "_")).replace(",", " ").split():
            if not NAME.match(item.split("@", 1)[0]):
                raise CiwfError(f"{name}: '{item}' is not a package name")
    dirs = parse_dirs(gha.env("CIWF_INSTALL_DIRS"), ws)
    fams = families(dirs, ws)
    pool = gha.env("CIWF_RUNNER_ENVIRONMENT") == "self-hosted" and os.path.isdir(gha.env("CIWF_POOL_CACHE", "/pool-cache"))
    head_repo = gha.env("CIWF_HEAD_REPO")
    save = may_save(
        cache_save=cache_save,
        event=gha.env("CIWF_EVENT"),
        ref=gha.env("CIWF_REF"),
        default_branch=gha.env("CIWF_DEFAULT_BRANCH"),
        pool=pool,
        actor=gha.env("CIWF_ACTOR"),
        fork=bool(head_repo) and head_repo != gha.env("CIWF_REPOSITORY"),
    )
    existing = mise_config(ws)
    mise_toml, install_args = mise_inputs(gha.env("CIWF_TOOLS"), os.environ.get("CIWF_MISE_TOML", ""), existing)
    env = {}
    if os.path.isfile(os.path.join(ws, "mise.lock")):
        env["MISE_LOCKED"] = "1"
    if "rust" in fams:
        env["CARGO_INCREMENTAL"] = "0"
    if pool:
        env["UV_LINK_MODE"] = "copy"
    # Byte-compile on install (opt-in; test.yml asks for it): a test run then skips compiling every import.
    # A caller's own value wins.
    if gha.env_bool("CIWF_UV_COMPILE_BYTECODE", False) and "UV_COMPILE_BYTECODE" not in os.environ:
        env["UV_COMPILE_BYTECODE"] = "1"
    env.update(pool_sccache_env(pool=pool, rust="rust" in fams and rust_cache != "none", save=save))
    write_env(env)
    outputs = {
        "pool": str(pool).lower(),
        "pool-class": pool_class(pool, gha.env("CIWF_POOL_CLASS"), cgroup_cpus()),
        "may-save": str(save).lower(),
        "hosted": str(not pool).lower(),
        "mise-toml": mise_toml,
        "mise-generated": str(bool(mise_toml)).lower(),
        "install-args": install_args,
        "install-dirs": json.dumps(dirs),
        "families": json.dumps(fams, separators=(",", ":")),
        "rust-cache": str("rust" in fams and not pool and rust_cache != "none").lower(),
    }
    gha.write_outputs(outputs)
    print(f"setup-ci: pool={outputs['pool']} class={outputs['pool-class']} may-save={outputs['may-save']} families={fams}")
    return 0


def pool_sccache_env(*, pool: bool, rust: bool, save: bool, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """On the pool, Rust compiles through the image's sccache and its per-org, per-class SCCACHE_DIR
    (design §20.4), which this never changes. A job that may not save reads that cache only."""
    env_in: Mapping[str, str] = os.environ if environ is None else environ
    if not (pool and rust):
        return {}
    if env_in.get("RUSTC_WRAPPER"):
        print(f"setup-ci: RUSTC_WRAPPER is already {env_in['RUSTC_WRAPPER']}")
        out: dict[str, str] = {}
    elif shutil.which("sccache") is None:
        gha.annotate("notice", "setup-ci: no sccache on this pool runner; Rust builds run uncached")
        return {}
    else:
        out = {"RUSTC_WRAPPER": "sccache"}
    if not save:
        out["SCCACHE_LOCAL_RW_MODE"] = "READ_ONLY"
    return out


def write_env(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_ENV")
    if path and values:
        with open(path, "a", encoding="utf-8") as f:
            f.write("".join(f"{k}={v}\n" for k, v in values.items()))


# --- probe: the CARGO_TARGET_DIR guard and missing package managers ---------------------------------


def inside(path: str, root: str) -> bool:
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def target_error(path: str, source: str = "CARGO_TARGET_DIR") -> str:
    return f"{source}={path} is outside the workspace; remove it (sccache shares compiler output, ops-no-global-cargo-target)"


def check_target_dirs(ws: str, roots: list[str], environ: dict[str, str], metadata: Callable[[str], dict]) -> list[str]:
    """§20.5: the variables first, then Cargo's resolved target_directory from each build root, which
    also sees `[build] target-dir` in .cargo/config.toml and a symlinked target/. -> rust-cache lines."""
    for var in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR"):
        value = environ.get(var, "")
        if value and not inside(os.path.join(ws, value), ws):
            raise CiwfError(target_error(value, var))
    lines: list[str] = []
    for root in roots:
        meta = metadata(os.path.join(ws, root))
        target = meta["target_directory"]
        if not inside(target, ws):
            raise CiwfError(target_error(os.path.realpath(target), f"cargo target_directory in {root}"))
        # Cargo reports resolved paths; compare them with the resolved workspace.
        root_real = os.path.realpath(meta["workspace_root"])
        ws_root = os.path.relpath(root_real, os.path.realpath(ws)).replace(os.sep, "/")
        rel_target = os.path.relpath(os.path.realpath(target), root_real).replace(os.sep, "/")
        line = f"{ws_root} -> {rel_target}"
        if line not in lines:
            lines.append(line)
    return lines


def cargo_metadata(directory: str) -> dict:
    if shutil.which("cargo") is None:
        raise CiwfError(f"{directory}/Cargo.toml needs cargo on PATH; add rust to mise.toml or the tools input")
    try:
        out = subprocess.run(
            ["cargo", "metadata", "--offline", "--no-deps", "--format-version", "1"],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise CiwfError(f"cargo metadata failed in {directory}: {exc.stderr.strip()[-400:]}") from exc
    return json.loads(out)


def probe() -> int:
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    fams = json.loads(gha.env("CIWF_FAMILIES", "{}") or "{}")
    lines = check_target_dirs(ws, fams.get("rust", []), dict(os.environ), cargo_metadata)
    pnpm_dirs = fams.get("pnpm", [])
    missing = bool(pnpm_dirs) and shutil.which("pnpm") is None
    package_json = os.path.join(pnpm_dirs[0], "package.json") if pnpm_dirs else "package.json"
    gha.write_outputs(
        {
            "rust-workspaces": "\n".join(lines),
            "pnpm-missing": str(missing).lower(),
            "pnpm-package-json": os.path.normpath(package_json).replace(os.sep, "/"),
        }
    )
    return 0


# --- keys ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Family:
    name: str
    tool: str  # the command that must be on PATH
    locks: tuple[str, ...]
    probes: tuple[tuple[str, ...], ...]  # version commands for <toolchain>
    path_cmd: tuple[str, ...] | None  # prints the cache directory
    path_default: str = ""


FAMILIES: dict[str, Family] = {
    "uv": Family("uv", "uv", ("uv.lock",), (("uv", "--version"), ("python3", "-VV")), ("uv", "cache", "dir")),
    "pnpm": Family(
        "pnpm", "pnpm", ("pnpm-lock.yaml",), (("node", "--version"), ("pnpm", "--version")), ("pnpm", "store", "path")
    ),
    "npm": Family(
        "npm", "npm", ("package-lock.json",), (("node", "--version"), ("npm", "--version")), ("npm", "config", "get", "cache")
    ),
    "bun": Family("bun", "bun", ("bun.lock", "bun.lockb"), (("bun", "--version"),), None, "~/.bun/install/cache"),
    "go-mod": Family("go-mod", "go", ("go.mod", "go.sum"), (("go", "env", "GOVERSION"),), ("go", "env", "GOMODCACHE")),
    "go-build": Family("go-build", "go", ("go.mod", "go.sum"), (("go", "env", "GOVERSION"),), ("go", "env", "GOCACHE")),
}


def short(text: str, n: int = 12) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:n]


def lock_hash(ws: str, dirs: list[str], locks: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for d in sorted(dirs):
        for lock in locks:
            p = os.path.join(ws, d, lock)
            if os.path.isfile(p):
                h.update(f"{d}/{lock}\0".encode())
                with open(p, "rb") as f:
                    h.update(f.read())
                h.update(b"\0")
    return h.hexdigest()[:16]


def resolve(cmd: list[str] | tuple[str, ...]) -> list[str]:
    """The command with its program found on PATH. Windows needs the full name of a .cmd shim
    (npm.cmd, pnpm.cmd), because CreateProcess does not apply PATHEXT."""
    return [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]


def output_of(cmd: tuple[str, ...], cwd: str) -> str:
    try:
        return subprocess.run(resolve(cmd), cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def make_key(family: str, os_name: str, arch: str, toolchain: str, locks: str, cache_key: str, day: str = "") -> tuple[str, str]:
    """(key, restore-keys) per §20.2; cache-key namespaces a separate cache. A download store without
    cache-key gets a restore prefix that drops the toolchain and lockfile hash.

    go-build is the one build cache with prefix restores: GOCACHE is content-addressed and its action IDs
    cover the toolchain and inputs, so a stale entry is only a miss, and go trims entries unused for 5 days.
    Its key ends in the UTC day, so each day saves a fresh entry. It restores the latest earlier day of the
    same lockfiles, else of the same toolchain (never another toolchain). The length-prefixed namespace token
    before the toolchain keeps each cache-key, and the default, out of every other namespace's prefixes."""
    if family == "go-build":
        scope = f"{GO_BUILD_KEY_VERSION}-{family}-{os_name}-{arch}-ns{len(cache_key)}-{cache_key}-{toolchain}-"
        return f"{scope}{locks}-{day}", f"{scope}{locks}-\n{scope}"
    base = f"{KEY_VERSION}-{family}-{os_name}-{arch}"
    key = f"{base}-{toolchain}-{locks}" + (f"-{cache_key}" if cache_key else "")
    restore = f"{base}-" if family in DOWNLOAD_STORES and not cache_key else ""
    return key, restore


def keys(run: Callable[[tuple[str, ...], str], str] = output_of) -> int:
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    fams = json.loads(gha.env("CIWF_FAMILIES", "{}") or "{}")
    if "go" in fams:
        fams = {**fams, "go-mod": fams["go"], "go-build": fams["go"]}
    hosted = gha.env("CIWF_HOSTED") == "true"
    install = gha.env("CIWF_INSTALL", "auto")
    now = time.time()
    day = time.strftime("%Y%m%d", time.gmtime(now))
    out: dict[str, str] = {"t": f"{now:.3f}"}
    for name, fam in FAMILIES.items():
        dirs = fams.get(name)
        out.update({f"{name}-key": "", f"{name}-restore": "", f"{name}-path": ""})
        if not dirs or not hosted:
            continue
        cwd = os.path.join(ws, dirs[0])
        if shutil.which(fam.tool) is None:
            lock = next(lk for lk in fam.locks if os.path.isfile(os.path.join(cwd, lk)))
            msg = f"{dirs[0]}/{lock} needs {fam.tool} on PATH; add it to mise.toml or the tools input"
            if install == "none":
                gha.annotate("notice", f"setup-ci: {msg}; the {name} cache is off")
                continue
            raise CiwfError(msg)
        versions = "\n".join(run(p, cwd) for p in fam.probes)
        path = (
            run(fam.path_cmd, cwd)
            if fam.path_cmd
            else os.path.expanduser(os.environ.get("BUN_INSTALL_CACHE_DIR") or fam.path_default)
        )
        if not path:
            gha.annotate("warning", f"setup-ci: could not find the {name} cache directory; the {name} cache is off")
            continue
        key, restore = make_key(
            name,
            gha.env("CIWF_OS"),
            gha.env("CIWF_ARCH"),
            short(versions),
            lock_hash(ws, dirs, fam.locks),
            gha.env("CIWF_CACHE_KEY"),
            day,
        )
        out.update({f"{name}-key": key, f"{name}-restore": restore, f"{name}-path": path})
    gha.write_outputs(out)
    return 0


# --- install ------------------------------------------------------------------------------------


def install_commands(fams: dict[str, list[str]], install_args: str) -> list[tuple[list[str], str]]:
    """(command, directory) per install-dir, chosen by its lockfiles. install-args go to `uv sync`."""
    cmds: list[tuple[list[str], str]] = []
    by_family = {
        "pnpm": ["pnpm", "install", "--frozen-lockfile"],
        "bun": ["bun", "install", "--frozen-lockfile"],
        "npm": ["npm", "ci"],
        "uv": ["uv", "sync", "--locked", *install_args.split()],
        "go": ["go", "mod", "download"],
    }
    for fam, cmd in by_family.items():
        for d in fams.get(fam, []):
            cmds.append((cmd, d))
    return cmds


def install() -> int:
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    t0 = f"{time.time():.3f}"
    if gha.env("CIWF_INSTALL", "auto") == "none":
        gha.write_outputs({"t": t0})
        return 0
    fams = json.loads(gha.env("CIWF_FAMILIES", "{}") or "{}")
    for cmd, d in install_commands(fams, gha.env("CIWF_INSTALL_ARGS")):
        rc = gha.run(resolve(cmd), cwd=os.path.join(ws, d))
        if rc:
            raise CiwfError(f"{' '.join(cmd)} failed in {d} (exit {rc})")
    gha.write_outputs({"t": t0})
    return 0


# --- system packages and Playwright ------------------------------------------------------------------


def system_packages() -> int:
    pkgs = gha.env("CIWF_SYSTEM_PACKAGES").replace(",", " ").split()
    if not pkgs:
        return 0
    if gha.env("CIWF_RUNNER_OS") != "Linux":
        raise CiwfError(f"system-packages is for Linux runners only, not {gha.env('CIWF_RUNNER_OS')}")
    if gha.env("CIWF_POOL") == "true":
        missing = [p for p in pkgs if subprocess.run(["dpkg", "-s", p], check=False, capture_output=True).returncode != 0]
        if missing:
            raise fail_route(f"the pool image lacks {', '.join(missing)} and has no sudo apt")
        print(f"setup-ci: the pool image has {', '.join(pkgs)}")
        return 0
    for cmd in (
        ["sudo", "apt-get", "update", "-q"],
        ["sudo", "apt-get", "install", "-y", "-q", "--no-install-recommends", *pkgs],
    ):
        rc = gha.run(cmd)
        if rc:
            raise CiwfError(f"{' '.join(cmd[:3])} failed (exit {rc})")
    return 0


def playwright_version(ws: str, d: str) -> str:
    for pkg in ("playwright-core", "playwright", "@playwright/test"):
        p = os.path.join(ws, d, "node_modules", pkg, "package.json")
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f).get("version", "")
    return ""


def playwright() -> int:
    """Outputs the browser cache key and the install command; hosted only (`--with-deps` runs apt)."""
    browsers = gha.env("CIWF_PLAYWRIGHT").replace(",", " ").split()
    if gha.env("CIWF_POOL") == "true":
        raise fail_route("Playwright's --with-deps needs sudo apt")
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    fams = json.loads(gha.env("CIWF_FAMILIES", "{}") or "{}")
    for fam, runner in (("pnpm", ["pnpm", "exec"]), ("bun", ["bunx"]), ("npm", ["npx", "--no-install"])):
        for d in fams.get(fam, []):
            version = playwright_version(ws, d)
            if version:
                deps = ["--with-deps"] if gha.env("CIWF_RUNNER_OS") == "Linux" else []
                key, _ = make_key(
                    "playwright",
                    gha.env("CIWF_OS"),
                    gha.env("CIWF_ARCH"),
                    short(version),
                    short(" ".join(browsers), 16),
                    gha.env("CIWF_CACHE_KEY"),
                )
                home = os.path.expanduser("~")
                cache = {"Linux": ".cache/ms-playwright", "macOS": "Library/Caches/ms-playwright"}.get(
                    gha.env("CIWF_RUNNER_OS"), "AppData/Local/ms-playwright"
                )
                gha.write_outputs(
                    {
                        "key": key,
                        "path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.join(home, cache),
                        "dir": d,
                        "cmd": json.dumps([*runner, "playwright", "install", *deps, *browsers]),
                    }
                )
                return 0
    raise CiwfError("playwright is set but no install-dir has Playwright in node_modules; add @playwright/test")


def playwright_install() -> int:
    ws = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    cmd = json.loads(gha.env("CIWF_PLAYWRIGHT_CMD"))
    rc = gha.run(resolve(cmd), cwd=os.path.join(ws, gha.env("CIWF_PLAYWRIGHT_DIR", ".")))
    if rc:
        raise CiwfError(f"{' '.join(cmd)} failed (exit {rc})")
    return 0


# --- report -------------------------------------------------------------------------------------


def dir_size(path: str) -> int:
    total = 0
    for dirpath, _, names in os.walk(path):
        for n in names:
            try:
                total += os.lstat(os.path.join(dirpath, n)).st_size
            except OSError:
                pass
    return total


def status(entry: dict) -> str:
    if not entry.get("key"):
        return "off"
    if entry.get("hit") == "true":
        return "hit"
    return "partial" if entry.get("matched") else "miss"


def build_report(caches: dict[str, dict], sizes: Callable[[str], int] = dir_size) -> dict[str, dict]:
    report = {}
    for name, e in caches.items():
        s = status(e)
        row = {"key": e.get("key", ""), "hit": s, "saved": (e["saved"] == "success") if "saved" in e else None}
        if s != "off" and e.get("path"):
            row["size"] = sum(sizes(p) for p in e["path"].splitlines() if p)
        report[name] = row
    return report


def tool_versions(raw: str) -> dict[str, str]:
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    out = {}
    for name, entries in data.items():
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            out[name] = str(entries[0].get("version", ""))
        elif isinstance(entries, str):
            out[name] = entries
    return out


def report() -> int:
    caches = json.loads(gha.env("CIWF_CACHES", "{}"))
    now = time.time()
    times = {k: float(v) for k, v in json.loads(gha.env("CIWF_TIMES", "{}")).items() if v}
    r = build_report(caches)
    restore_s = times["install"] - times["keys"] if {"install", "keys"} <= times.keys() else None
    save_s = now - times["save"] if "save" in times else None
    on = [v for v in r.values() if v["hit"] != "off"]
    hit = bool(on) and all(v["hit"] == "hit" for v in on)
    tools = tool_versions(gha.env("CIWF_MISE_VERSIONS"))
    timing = {
        "restore_s": round(restore_s, 1) if restore_s is not None else None,
        "save_s": round(save_s, 1) if save_s is not None else None,
    }
    payload = {"may_save": gha.env("CIWF_MAY_SAVE") == "true", "pool": gha.env("CIWF_POOL") == "true", "caches": r, **timing}
    gha.write_outputs(
        {
            "cache-report": json.dumps(payload, separators=(",", ":")),
            "cache-hit": str(hit).lower(),
            "tools": json.dumps(tools, separators=(",", ":")),
        }
    )
    lines = [
        f"### setup-ci: may-save {payload['may_save']}, pool {payload['pool']}".lower(),
        "",
        f"Restore {timing['restore_s']} s, save {timing['save_s']} s.",
        "",
        "| Cache | Result | Saved | Size (MB) | Key |",
        "|---|---|---|---|---|",
    ]
    for name, row in r.items():
        size = f"{row['size'] / 1e6:.1f}" if "size" in row else ""
        saved = "" if row["hit"] == "off" else ("own step" if row["saved"] is None else str(row["saved"]).lower())
        lines.append(f"| {name} | {row['hit']} | {saved} | {size} | `{row['key']}` |")
    if tools:
        lines += ["", "Tools: " + ", ".join(f"{k} {v}" for k, v in sorted(tools.items()))]
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 0


def mark() -> int:
    gha.write_outputs({"t": f"{time.time():.3f}"})
    return 0


COMMANDS = {
    "mark": mark,
    "plan": plan,
    "probe": probe,
    "keys": keys,
    "install": install,
    "system-packages": system_packages,
    "playwright": playwright,
    "playwright-install": playwright_install,
    "report": report,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.setup_ci {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
