"""Assert what self-test-build.yml built (docs/build.md).

    python3 scripts/selftest_build.py <dir>

<dir> holds one directory per downloaded artifact: build-<kind>-<target>, final-<component>-<target>
and checksums-<component>. Every check runs; the script lists each failure and exits 1 when any
failed. The version below is the one the workflow stamps.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

VERSION = "0.3.0-rc.2"
PEP440 = "0.3.0rc2"
LINUX = "x86_64-unknown-linux-gnu"
WINDOWS = "x86_64-pc-windows-msvc"
COMPONENTS = {"rust-demo": "rust", "py-demo": "python", "js-demo": "js"}
SUMS = "BUILD-SHA256SUMS"

failures: list[str] = []


def check(ok: bool, message: str) -> None:
    if not ok:
        failures.append(message)
        print(f"::error::{message}")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def names(directory: Path) -> list[str]:
    if not directory.is_dir():
        check(False, f"artifact {directory.name} is missing")
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def check_sums(directory: Path) -> None:
    """BUILD-SHA256SUMS lists exactly the other files of the directory, with their digests."""
    sums = directory / SUMS
    check(sums.is_file(), f"{directory.name} has no {SUMS}")
    if not sums.is_file():
        return
    listed = {}
    for line in sums.read_text().splitlines():
        h, _, name = line.partition("  ")
        listed[name] = h
    others = [n for n in names(directory) if n != SUMS]
    check(sorted(listed) == others, f"{directory.name}/{SUMS} lists {sorted(listed)}, the directory holds {others}")
    for name, h in listed.items():
        check((directory / name).is_file() and digest(directory / name) == h, f"{directory.name}/{name} does not match {SUMS}")


def only(directory: Path, pattern: str) -> Path | None:
    found = sorted(directory.glob(pattern)) if directory.is_dir() else []
    check(len(found) == 1, f"{directory.name} should hold exactly one {pattern}, found {[p.name for p in found]}")
    return found[0] if len(found) == 1 else None


def wheel_version(wheel: Path) -> str:
    with zipfile.ZipFile(wheel) as z:
        meta = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        return next(line.split(": ", 1)[1] for line in z.read(meta).decode().splitlines() if line.startswith("Version: "))


def check_rust(art: Path) -> None:
    linux = art / f"build-rust-{LINUX}"
    stem = f"hello-bin-{VERSION}-{LINUX}"
    check(
        names(linux) == sorted([SUMS, f"{stem}.tar.gz", *[p.name for p in linux.glob("*.whl")]]),
        f"{linux.name} holds {names(linux)}",
    )
    archive = linux / f"{stem}.tar.gz"
    if archive.is_file():
        with tarfile.open(archive) as t:
            check(
                sorted(t.getnames()) == [f"{stem}/LICENSE", f"{stem}/README.md", f"{stem}/hello-bin"],
                f"{archive.name} holds {t.getnames()}",
            )
            member = t.extractfile(f"{stem}/hello-bin")
            if member is not None:
                binary = linux / "hello-bin.extracted"
                binary.write_bytes(member.read())
                binary.chmod(0o755)
                out = subprocess.run([str(binary)], capture_output=True, text=True, check=False).stdout.strip()
                check(out == f"hello {VERSION}", f"the Linux binary printed '{out}', expected 'hello {VERSION}'")
                binary.unlink()
    wheel = only(linux, "hello_bin-*-x86_64.whl")
    if wheel:
        check(wheel.name.startswith(f"hello_bin-{PEP440}-"), f"wheel name {wheel.name} should carry {PEP440}")
        check(wheel_version(wheel) == PEP440, f"wheel METADATA Version is {wheel_version(wheel)}, expected {PEP440}")
    win = art / f"build-rust-{WINDOWS}"
    wstem = f"hello-bin-{VERSION}-{WINDOWS}"
    zpath = win / f"{wstem}.zip"
    check(zpath.is_file(), f"{win.name} has no {zpath.name}; it holds {names(win) if win.is_dir() else 'nothing'}")
    if zpath.is_file():
        with zipfile.ZipFile(zpath) as z:
            check(
                sorted(z.namelist()) == [f"{wstem}/LICENSE", f"{wstem}/README.md", f"{wstem}/hello-bin.exe"],
                f"{zpath.name} holds {z.namelist()}",
            )
            check(VERSION.encode() in z.read(f"{wstem}/hello-bin.exe"), "the Windows binary does not contain the stamped version")
    wwheel = only(win, "hello_bin-*.whl")
    if wwheel:
        check(wheel_version(wwheel) == PEP440, f"Windows wheel METADATA Version is {wheel_version(wwheel)}, expected {PEP440}")
    for leg in (linux, win):
        check_sums(leg)


def check_python(art: Path) -> None:
    leg = art / "build-python-any"
    check(
        names(leg) == sorted([SUMS, f"demo_pkg-{PEP440}-py3-none-any.whl", f"demo_pkg-{PEP440}.tar.gz"]),
        f"{leg.name} holds {names(leg)}",
    )
    wheel = leg / f"demo_pkg-{PEP440}-py3-none-any.whl"
    if wheel.is_file():
        check(wheel_version(wheel) == PEP440, f"wheel METADATA Version is {wheel_version(wheel)}, expected {PEP440}")
    check_sums(leg)


def check_js(art: Path) -> None:
    leg = art / "build-js-any"
    tgz = leg / f"ciwf-demo-js-{VERSION}.tgz"
    check(names(leg) == sorted([SUMS, tgz.name]), f"{leg.name} holds {names(leg)}")
    if tgz.is_file():
        with tarfile.open(tgz) as t:
            pkg = t.extractfile("package/package.json")
            check(
                pkg is not None and f'"version": "{VERSION}"' in pkg.read().decode(),
                "package.json in the tarball does not hold the stamped version",
            )
            built = t.extractfile("package/lib/index.js")
            check(built is not None and VERSION in built.read().decode(), "lib/index.js was built before the stamp")
    check_sums(leg)


def check_final(art: Path) -> None:
    """finalize: true copies each rust leg byte for byte, minus BUILD-SHA256SUMS; the other components have no final-* artifact."""
    finals = sorted(p.name for p in art.glob("final-*"))
    expected = sorted(f"final-rust-demo-{t}" for t in (LINUX, WINDOWS))
    check(finals == expected, f"final-* artifacts are {finals}, expected {expected}")
    for target in (LINUX, WINDOWS):
        final, build = art / f"final-rust-demo-{target}", art / f"build-rust-{target}"
        if final.is_dir() and build.is_dir():
            want = [n for n in names(build) if n != "BUILD-SHA256SUMS"]
            check(names(final) == want, f"{final.name} holds {names(final)}, expected {want} (the leg minus BUILD-SHA256SUMS)")
            for n in names(final):
                check(
                    n in names(build) and digest(final / n) == digest(build / n),
                    f"{final.name}/{n} differs from {build.name}/{n}",
                )


def check_checksums(art: Path) -> None:
    for component, kind in COMPONENTS.items():
        sums = art / f"checksums-{component}" / "SHA256SUMS"
        check(sums.is_file(), f"checksums-{component} has no SHA256SUMS")
        if not sums.is_file():
            continue
        files = {p.name: p for leg in art.glob(f"build-{kind}-*") for p in leg.iterdir() if p.is_file() and p.name != SUMS}
        listed = {}
        for line in sums.read_text().splitlines():
            m = re.fullmatch(r"([0-9a-f]{64})  (\S.*)", line)
            check(m is not None, f"checksums-{component}: malformed line '{line}'")
            if m:
                listed[m.group(2)] = m.group(1)
        check(sorted(listed) == sorted(files), f"checksums-{component} lists {sorted(listed)}, the legs hold {sorted(files)}")
        for name, h in listed.items():
            check(name in files and digest(files[name]) == h, f"checksums-{component}: {name} does not match its digest")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    art = Path(argv[0])
    present = sorted(p.name for p in art.iterdir() if p.is_dir())
    print("artifacts:", ", ".join(present))
    check_rust(art)
    check_python(art)
    check_js(art)
    check_final(art)
    check_checksums(art)
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("every build artifact is as expected")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
