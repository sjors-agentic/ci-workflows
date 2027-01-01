"""Build, package and checksum one target (actions/build-rust, build-python, build-js; design §6.5).

Each subcommand reads CIWF_* variables, writes its artifacts under the out-dir, writes
BUILD-SHA256SUMS beside them, and reports `artifacts` (a JSON list of workspace-relative paths) and
`dist-dir`. CARGO_TARGET_DIR is never set (design §20.5).

    python -P -m ciwf.build rust|python|js
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

# renovate: datasource=pypi depName=maturin
MATURIN = "1.17.3"
SUMS = "BUILD-SHA256SUMS"


# ---------------------------------------------------------------------------------------------
# Shared pieces.


def split_list(text: str) -> list[str]:
    """A space, comma or newline separated list -> its items."""
    return [p for p in re.split(r"[\s,]+", text) if p]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_sums(out_dir: Path, files: list[Path]) -> Path:
    """`<sha256>  <name>` lines (sha256sum format), names relative to out_dir, sorted."""
    lines = [f"{sha256_file(f)}  {n}" for n, f in sorted((f.relative_to(out_dir).as_posix(), f) for f in files)]
    path = out_dir / SUMS
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def posix_rel(path: Path, base: Path) -> str:
    return Path(os.path.relpath(path, base)).as_posix()


def finish(out_dir: Path, files: list[Path], base: Path) -> None:
    if not files:
        raise CiwfError("the build produced no artifact; check the build output above")
    write_sums(out_dir, files)
    rels = [posix_rel(f, base) for f in files]
    for rel in rels:
        print(f"artifact {rel}")
    gha.write_outputs({"artifacts": json.dumps(rels), "dist-dir": posix_rel(out_dir, base)})


def out_dir_of(base: Path, name: str) -> Path:
    rel = gha.normalize_root(name or "dist")
    out = (base / rel).resolve()
    out.mkdir(parents=True, exist_ok=True)
    return out


def require_empty_out_dir(out_dir: Path, mode: str) -> None:
    """Callers publish or upload all of out-dir, so a file left by another build would ship with an exclusive mode."""
    if out_dir.is_dir() and any(out_dir.iterdir()):
        raise CiwfError(
            f"{mode} needs an empty or missing output directory, but {out_dir} holds files; set a separate out-dir for this build"
        )


def capture(cmd: list[str], cwd: Path) -> str:
    try:
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError as exc:
        raise CiwfError(f"{cmd[0]} is not installed; add it through setup-ci tools") from exc
    except subprocess.CalledProcessError as exc:
        raise CiwfError(f"`{' '.join(cmd)}` failed: {exc.stderr.strip()[:500]}") from exc


def must(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    rc = gha.run(cmd, cwd=str(cwd) if cwd else None, env=env)
    if rc == 127:
        raise CiwfError(f"{cmd[0]} is not installed; add it through setup-ci tools")
    if rc != 0:
        raise CiwfError(f"`{' '.join(cmd)}` exited {rc}; fix the build error above")


# ---------------------------------------------------------------------------------------------
# Rust.


def is_windows(target: str) -> bool:
    return "windows" in target


def archive_format(mode: str, target: str) -> str:
    """auto: zip for a Windows target, tar.gz otherwise; or none, tar.gz and zip as given."""
    if mode == "auto":
        return "zip" if is_windows(target) else "tar.gz"
    if mode in ("none", "tar.gz", "zip"):
        return mode
    raise CiwfError(f"archive must be auto, tar.gz, zip or none, not '{mode}'")


def archive_stem(name: str, version: str, target: str) -> str:
    return f"{name}-{version}-{target}"


def package_flags(packages: str) -> list[str]:
    """`--workspace` stays, a list of names becomes -p flags."""
    items = split_list(packages)
    if not items or items == ["--workspace"]:
        return ["--workspace"]
    if any(i.startswith("-") for i in items):
        raise CiwfError(f"packages must be --workspace or package names, not '{packages}'")
    return [x for name in items for x in ("-p", name)]


def profile_flags(profile: str) -> list[str]:
    return ["--release"] if profile == "release" else ["--profile", profile]


def profile_dir(profile: str) -> str:
    return "debug" if profile in ("dev", "test") else profile


@dataclass
class Bin:
    name: str
    package: str
    version: str


def select_bins(meta: dict, packages: str, bins: str) -> list[Bin]:
    """Bin targets of the selected packages (every workspace member for --workspace), in metadata order."""
    wanted = [i for i in split_list(packages) if i != "--workspace"]
    members = set(meta.get("workspace_members", []))
    pkgs = [p for p in meta["packages"] if (p["name"] in wanted if wanted else p["id"] in members or not members)]
    missing = set(wanted) - {p["name"] for p in pkgs}
    if missing:
        raise CiwfError(f"package {', '.join(sorted(missing))} is not in the workspace; fix `packages`")
    found = [Bin(t["name"], p["name"], p["version"]) for p in pkgs for t in p["targets"] if "bin" in t["kind"]]
    chosen = split_list(bins)
    if chosen:
        by_name = {b.name: b for b in found}
        absent = [c for c in chosen if c not in by_name]
        if absent:
            raise CiwfError(f"bin {', '.join(absent)} not found; the bins in scope are: {', '.join(by_name) or 'none'}")
        found = [by_name[c] for c in chosen]
    if not found:
        raise CiwfError("no bin target in scope; set `bins` or `packages`, or build a library without build-rust")
    return found


def cargo_cmd(tool: str, target: str, profile: str, packages: str, bins: str, features: str) -> list[str]:
    if tool == "dist":
        return ["dist", "build", "--artifacts=local", "--target", target]
    cmd = [tool, "build", "--locked", *profile_flags(profile), "--target", target, *package_flags(packages)]
    for b in split_list(bins):
        cmd += ["--bin", b]
    feats = split_list(features)
    if feats:
        cmd += ["--features", ",".join(feats)]
    return cmd


def maturin_cmd(wheel: str, target: str, profile: str, out_dir: Path, zig: bool, features: str, manylinux: str = "") -> list[str]:
    spec = f"maturin[zig]=={MATURIN}" if zig else f"maturin=={MATURIN}"
    cmd = [
        "uvx",
        "--from",
        spec,
        "maturin",
        "build",
        "--locked",
        *profile_flags(profile),
        "--target",
        target,
        "--out",
        str(out_dir),
    ]
    if wheel == "maturin-bin":
        cmd += ["--bindings", "bin"]
    if zig:
        cmd.append("--zig")
    # A musl wheel keeps maturin's musllinux_1_2; a manylinux tag only fits glibc.
    if manylinux and "linux-gnu" in target:
        cmd += ["--compatibility", manylinux]
    feats = split_list(features)
    if feats:
        cmd += ["--features", ",".join(feats)]
    return cmd


@dataclass
class Member:
    src: Path
    arc: str  # path inside the archive's top directory
    mode: int


def write_archive(path: Path, fmt: str, stem: str, members: list[Member]) -> None:
    """tar.gz or zip with one top directory `stem/`. Time, owner and gzip header are fixed, so equal inputs
    give equal bytes."""
    if fmt == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for m in members:
                info = zipfile.ZipInfo(f"{stem}/{m.arc}", (1980, 1, 1, 0, 0, 0))
                info.external_attr = (stat.S_IFREG | m.mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, m.src.read_bytes())
        return
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for m in members:
            info = tarfile.TarInfo(f"{stem}/{m.arc}")
            data = m.src.read_bytes()
            info.size, info.mode, info.mtime, info.uid, info.gid, info.uname, info.gname = len(data), m.mode, 0, 0, 0, "", ""
            t.addfile(info, io.BytesIO(data))
    with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        gz.write(buf.getvalue())


def include_files(include: str, base: Path) -> list[Path]:
    """Include entries that exist (files only); a missing one is skipped."""
    return [base / i for i in split_list(include) if (base / i).is_file()]


def add_rust_target(target: str, base: Path) -> None:
    if shutil.which("rustup"):
        installed = capture(["rustup", "target", "list", "--installed"], base).split()
        if target not in installed:
            must(["rustup", "target", "add", target], base)


def build_binaries(base: Path, target: str, tool: str, profile: str, out_dir: Path) -> list[Path]:
    """cargo (or cross, dist) build of the selected bins, then their archive or bare copies in out_dir."""
    fmt = archive_format(gha.env("CIWF_ARCHIVE", "auto"), target)

    meta = json.loads(capture(["cargo", "metadata", "--format-version", "1", "--no-deps", "--locked"], base))
    bins = select_bins(meta, gha.env("CIWF_PACKAGES", "--workspace"), gha.env("CIWF_BINS"))
    name = gha.env("CIWF_NAME") or bins[0].name
    version = gha.env("CIWF_VERSION") or bins[0].version
    files: list[Path] = []

    if tool != "cross":
        add_rust_target(target, base)
    must(
        cargo_cmd(tool, target, profile, gha.env("CIWF_PACKAGES", "--workspace"), gha.env("CIWF_BINS"), gha.env("CIWF_FEATURES")),
        base,
    )

    target_dir = Path(meta["target_directory"])
    if tool == "dist":
        distrib = target_dir / "distrib"
        for f in sorted(p for p in distrib.iterdir() if p.is_file()):
            shutil.copy2(f, out_dir / f.name)
            files.append(out_dir / f.name)
    else:
        exe = ".exe" if is_windows(target) else ""
        built = [(b, target_dir / target / profile_dir(profile) / f"{b.name}{exe}") for b in bins]
        for b, p in built:
            if not p.is_file():
                raise CiwfError(f"expected binary {p} was not built; check `bins` and `packages`")
        if fmt == "none":
            for b, p in built:
                dest = out_dir / f"{b.name}-{version}-{target}{exe}"
                shutil.copy2(p, dest)
                files.append(dest)
        else:
            stem = archive_stem(name, version, target)
            members = [Member(p, f"{b.name}{exe}", 0o755) for b, p in built]
            members += [Member(f, f.name, 0o644) for f in include_files(gha.env("CIWF_INCLUDE", "LICENSE,README.md"), base)]
            dest = out_dir / f"{stem}.{fmt}"
            write_archive(dest, fmt, stem, members)
            files.append(dest)
    return files


def build_rust() -> int:
    root = Path.cwd()
    base = (root / gha.normalize_root(gha.env("CIWF_WORKDIR", "."))).resolve()
    target = gha.env("CIWF_TARGET")
    tool = gha.env("CIWF_TOOL", "cargo")
    profile = gha.env("CIWF_PROFILE", "release")
    wheel = gha.env("CIWF_WHEEL", "off")
    if not target:
        raise CiwfError("target is required, for example x86_64-unknown-linux-gnu")
    if wheel not in ("off", "maturin-bin", "maturin-abi3"):
        raise CiwfError(f"wheel must be off, maturin-bin or maturin-abi3, not '{wheel}'")
    wheel_only = gha.env_bool("CIWF_WHEEL_ONLY")
    if wheel_only and wheel == "off":
        raise CiwfError("wheel-only needs wheel: maturin-abi3 or maturin-bin")
    # wheel-only runs no binary build, so `tool` does not apply to it.
    if not wheel_only:
        if tool not in ("cargo", "cross", "dist"):
            raise CiwfError(f"tool must be cargo, cross or dist, not '{tool}'")
        if tool == "cross" and gha.env("CIWF_RUNNER_ENVIRONMENT") != "github-hosted":
            raise CiwfError(
                "build-rust tool=cross needs a hosted runner (cross runs its build in Docker, which the pool lacks); route this job to ubuntu-latest"
            )
    if os.environ.get("CARGO_TARGET_DIR") or os.environ.get("CARGO_BUILD_TARGET_DIR"):
        gha.annotate(
            "warning",
            "CARGO_TARGET_DIR is set; build-rust reads the target directory from cargo metadata, but design §20.5 forbids setting it",
        )
    out_dir = out_dir_of(base, gha.env("CIWF_OUT_DIR", "dist"))
    if wheel_only:
        require_empty_out_dir(out_dir, "wheel-only")
        add_rust_target(target, base)
        files: list[Path] = []
    else:
        files = build_binaries(base, target, tool, profile, out_dir)

    if wheel != "off":
        zig = gha.env_bool("CIWF_ZIG") and gha.env("CIWF_RUNNER_OS") == "Linux"
        before = set(out_dir.glob("*.whl"))
        must(maturin_cmd(wheel, target, profile, out_dir, zig, gha.env("CIWF_FEATURES"), gha.env("CIWF_MANYLINUX")), base)
        new = sorted(set(out_dir.glob("*.whl")) - before)
        if not new:
            raise CiwfError("maturin produced no wheel; check [tool.maturin] in pyproject.toml")
        files += new

    finish(out_dir, files, root)
    return 0


# ---------------------------------------------------------------------------------------------
# Python.


def wheel_top_level(wheel: Path) -> list[str]:
    """Importable top-level names of a wheel: top_level.txt when present, else the RECORD paths."""
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        for n in names:
            if n.endswith(".dist-info/top_level.txt"):
                return [x for x in z.read(n).decode().split() if x]
        record = next((n for n in names if n.endswith(".dist-info/RECORD")), None)
        paths = [line.split(",")[0] for line in z.read(record).decode().splitlines()] if record else names
    tops: list[str] = []
    for p in paths:
        head = p.split("/")[0]
        if head.endswith((".dist-info", ".data")) or head == "__pycache__" or "/" not in p and not p.endswith(".py"):
            continue
        mod = head.removesuffix(".py")
        if mod.isidentifier() and mod not in tops:
            tops.append(mod)
    return tops


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def smoke_wheel(wheel: Path, index: int, command: str) -> None:
    tmp = Path(gha.env("RUNNER_TEMP") or os.environ.get("TMPDIR", "/tmp")) / f"ciwf-smoke-{index}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    venv = tmp / "venv"
    must(["uv", "venv", str(venv)])
    py = venv_python(venv)
    must(["uv", "pip", "install", "--python", str(py), str(wheel)])
    env = {
        **os.environ,
        "VIRTUAL_ENV": str(venv),
        "PATH": f"{py.parent}{os.pathsep}{os.environ['PATH']}",
        "CIWF_WHEEL": str(wheel),
    }
    if command:
        must(["bash", "-c", command], cwd=tmp, env=env)
        return
    tops = wheel_top_level(wheel)
    if not tops:
        gha.annotate("notice", f"{wheel.name} has no importable module; set smoke-command to test it")
        return
    must([str(py), "-c", f"import {tops[0]}"], cwd=tmp, env=env)


def build_python() -> int:
    base = Path.cwd()
    wd = Path(gha.env("CIWF_WORKDIR", ".")).resolve()
    out_dir = (wd / gha.normalize_root(gha.env("CIWF_OUT_DIR", "dist"))).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    packages = gha.env("CIWF_PACKAGES", "--all-packages")
    sdist = gha.env_bool("CIWF_SDIST", True)
    sdist_only = gha.env_bool("CIWF_SDIST_ONLY")
    if sdist_only and not sdist:
        raise CiwfError("sdist-only builds the sdist, which sdist: false turns off; remove one of the two")
    if sdist_only:
        require_empty_out_dir(out_dir, "sdist-only")
    extra = ["--sdist"] if sdist_only else [] if sdist else ["--wheel"]
    before = set(out_dir.iterdir())
    if packages == "--all-packages":
        must(["uv", "build", "--all-packages", "--out-dir", str(out_dir), *extra], wd)
    else:
        for pkg in split_list(packages):
            must(["uv", "build", pkg, "--out-dir", str(out_dir), *extra], wd)
    files = sorted(p for p in out_dir.iterdir() if p.is_file() and p.name != SUMS and p.name.endswith((".whl", ".tar.gz")))
    wheels = [f for f in files if f.suffix == ".whl" and f not in before]
    if gha.env_bool("CIWF_SMOKE", True):
        for i, w in enumerate(wheels):
            smoke_wheel(w, i, gha.env("CIWF_SMOKE_COMMAND"))
    finish(out_dir, files, base)
    return 0


# ---------------------------------------------------------------------------------------------
# JS.


def js_manager(wd: Path) -> str:
    return "pnpm" if (wd / "pnpm-lock.yaml").is_file() else "npm"


def build_js() -> int:
    base = Path.cwd()
    wd = Path(gha.env("CIWF_WORKDIR", ".")).resolve()
    out_dir = (wd / gha.normalize_root(gha.env("CIWF_OUT_DIR", "dist"))).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    pm = js_manager(wd)
    script = gha.env("CIWF_BUILD_SCRIPT", "build")
    scripts = json.loads((wd / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    if script and script in scripts:
        must([pm, "run", script], wd)
    else:
        gha.annotate("notice", f"package.json has no '{script}' script; skipping the build step")
    files: list[Path] = []
    if gha.env_bool("CIWF_PACK", True):
        before = set(out_dir.glob("*.tgz"))
        must([pm, "pack", "--pack-destination", str(out_dir)], wd)
        files = sorted(set(out_dir.glob("*.tgz")) - before)
    finish(out_dir, files, base)
    return 0


COMMANDS = {"rust": build_rust, "python": build_python, "js": build_js}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.build {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
