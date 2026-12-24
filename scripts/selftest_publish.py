"""Helpers of self-test-publish.yml: the negative dist directories and the output assertions.

python3 scripts/selftest_publish.py bad-dists <dist> <out>
    Copy the good wheel and sdist twice into <out>/extra (plus a stray wheel) and
    <out>/misnamed (the wheel renamed to another platform tag). verify-metadata must refuse both.
    <out>/leak holds the wheel and the sdist plus a .claude/settings.json member: verify-metadata
    accepts it, and package-contents reports that one path.
python3 scripts/selftest_publish.py outcome <label> <actual> <expected>
    Fail unless a step's outcome is the expected one (`failure` for a negative case).
python3 scripts/selftest_publish.py npm-published <json> <name> <version> <dist-tag>
    Fail unless the publish-npm planned output lists exactly that package.
python3 scripts/selftest_publish.py crates-published <json> <name>...
    Fail unless the publish-crates planned output is exactly these crates in this order.
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tarfile
from pathlib import Path


def fail(message: str) -> None:
    print(f"::error::{message}")
    sys.exit(1)


def bad_dists(dist: str, out: str) -> None:
    src = Path(dist)
    wheels = sorted(src.glob("*.whl"))
    sdists = sorted(src.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        fail(f"{dist} should hold one wheel and one sdist, found {[p.name for p in src.iterdir()]}")
    misnamed = wheels[0].name.replace("py3-none-any", "py3-none-manylinux_2_17_x86_64")
    try:
        for case in ("extra", "misnamed"):
            target = Path(out, case)
            target.mkdir(parents=True)
            shutil.copy(sdists[0], target / sdists[0].name)
            shutil.copy(wheels[0], target / (misnamed if case == "misnamed" else wheels[0].name))
        shutil.copy(wheels[0], Path(out, "extra", "stray-1.0-py3-none-any.whl"))
        leak = Path(out, "leak")
        leak.mkdir(parents=True)
        shutil.copy(wheels[0], leak / wheels[0].name)
        with tarfile.open(sdists[0]) as src, tarfile.open(leak / sdists[0].name, "w:gz") as dst:
            top = src.getmembers()[0].name.split("/")[0]
            for member in src.getmembers():
                dst.addfile(member, src.extractfile(member) if member.isfile() else None)
            info = tarfile.TarInfo(f"{top}/.claude/settings.json")
            info.size = 3
            dst.addfile(info, io.BytesIO(b"{}\n"))
    except (OSError, tarfile.TarError) as exc:
        fail(f"cannot write the bad dist directories under {out}: {exc}")


def outcome(label: str, actual: str, expected: str) -> None:
    if actual != expected:
        fail(f"{label}: the step outcome was '{actual}', expected '{expected}'")
    print(f"{label}: {actual}, as expected")


def parse_json(raw: str) -> list:
    try:
        return json.loads(raw or "null")
    except ValueError:
        fail(f"the step output is not JSON: {raw!r}")
        return []


def npm_published(raw: str, name: str, version: str, tag: str) -> None:
    got = parse_json(raw)
    want = [{"name": name, "version": version, "dist-tag": tag}]
    slim = [{k: p.get(k) for k in ("name", "version", "dist-tag")} for p in got or []]
    if slim != want:
        fail(f"publish-npm output is {slim}, expected {want}")
    print(f"publish-npm: {name}@{version} with dist-tag {tag}")


def crates_published(raw: str, names: list[str]) -> None:
    got = parse_json(raw)
    if got != names:
        fail(f"publish-crates output is {got}, expected {names}")
    print(f"publish-crates: {' then '.join(got)}")


def main(argv: list[str]) -> None:
    commands = {"bad-dists": (2, bad_dists), "outcome": (3, outcome), "npm-published": (4, npm_published)}
    try:
        if argv and argv[0] == "crates-published" and len(argv) >= 3:
            crates_published(argv[1], argv[2:])
        elif argv and argv[0] in commands and len(argv) == commands[argv[0]][0] + 1:
            commands[argv[0]][1](*argv[1:])
        else:
            fail(__doc__ or "usage")
    except (OSError, ValueError) as exc:
        fail(f"{argv[0] if argv else 'selftest_publish'}: {exc}")


if __name__ == "__main__":
    main(sys.argv[1:])
