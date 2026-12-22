"""homebrew-tap-test.yml: choose the tap files to check.

    python -m ciwf.homebrew_tap select   # CIWF_* -> outputs names (JSON list) and count

A tap file is a `.rb` file under tap-dir that one of `paths` (globs relative to tap-dir, `**`
crosses `/`) matches. With changed-only and a base commit, only the files the change touched are
chosen. The name of a file is its stem; `brew tap` gives it the name `<tap>/<stem>`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import PurePosixPath

from ciwf import gha
from ciwf.gha import CiwfError

DEFAULT_PATHS = {"formula": "Formula/**", "cask": "Casks/**"}


def glob_regex(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if pattern[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern[i : i + 2] == "**":
            out.append(".*")
            i += 2
            continue
        out.append("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
        i += 1
    return re.compile("".join(out))


def matches(path: str, patterns: list[str]) -> bool:
    return any(glob_regex(p).fullmatch(path) for p in patterns)


def all_files(tap_dir: str) -> list[str]:
    found = []
    for root, dirs, files in os.walk(tap_dir):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            if f.endswith(".rb"):
                found.append(os.path.relpath(os.path.join(root, f), tap_dir).replace(os.sep, "/"))
    return sorted(found)


def changed_files(tap_dir: str, base: str) -> list[str]:
    """Paths relative to tap-dir that changed from the merge base of `base` and HEAD to HEAD and still exist.
    Three dots: on an exact-head checkout HEAD is the PR head, and a base that moved on would list its own
    changes."""
    try:
        out = gha.git("diff", "--name-only", "-z", "--relative", "--diff-filter=ACMR", f"{base}...HEAD", "--", ".", cwd=tap_dir)
    except (subprocess.CalledProcessError, OSError) as exc:
        raise CiwfError(f"cannot diff {base}...HEAD ({exc}); check out with fetch-depth: 0") from None
    return sorted(p for p in out.split("\0") if p.endswith(".rb"))


def select(kind: str, tap_dir: str, patterns: str, changed_only: bool, base: str) -> list[str]:
    if kind not in DEFAULT_PATHS:
        raise CiwfError(f"kind must be formula or cask, not '{kind}'")
    tap_dir = gha.normalize_root(tap_dir)
    if not os.path.isdir(tap_dir):
        raise CiwfError(f"tap-dir {tap_dir} is not a directory")
    globs = patterns.split() or [DEFAULT_PATHS[kind]]
    files = changed_files(tap_dir, base) if changed_only and base else all_files(tap_dir)
    names = []
    for f in files:
        if matches(f, globs):
            names.append(PurePosixPath(f).stem)
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise CiwfError(f"several files are named {', '.join(dupes)}; a tap needs unique names")
    return names


def cmd_select() -> int:
    kind = gha.env("CIWF_KIND")
    base = gha.env("CIWF_BASE_SHA")
    changed_only = gha.env_bool("CIWF_CHANGED_ONLY", True)
    tap_dir = gha.normalize_root(gha.env("CIWF_TAP_DIR", "."))
    names = select(kind, tap_dir, gha.env("CIWF_PATHS"), changed_only, base)
    scope = "changed" if changed_only and base else "all"
    print(f"{len(names)} {kind} file(s) to check ({scope}): {', '.join(names) or 'none'}")
    if not names:
        gha.annotate("notice", f"no {kind} files to check ({scope}); nothing to audit")
    gha.write_outputs({"names": json.dumps(names), "count": str(len(names)), "tap-dir": tap_dir})
    return 0


COMMANDS = {"select": cmd_select}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.homebrew_tap {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
