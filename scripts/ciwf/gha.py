"""GitHub Actions I/O shared by the ciwf scripts: annotations, step outputs, the summary, git paths and tool runs."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys


class CiwfError(Exception):
    """An input or environment problem the caller must fix; printed as ::error:: and exit 1."""


def escape(msg: str) -> str:
    return msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(level: str, msg: str, file: str | None = None, line: int | None = None) -> None:
    props = ""
    if file:
        props = f" file={file}" + (f",line={line}" if line else "")
    print(f"::{level}{props}::{escape(msg)}", flush=True)


def write_outputs(values: dict[str, str]) -> None:
    """Append to $GITHUB_OUTPUT (multi-line values use a delimiter); print when unset (local runs)."""
    path = os.environ.get("GITHUB_OUTPUT")
    lines = []
    for key, value in values.items():
        if "\n" in value:
            lines.append(f"{key}<<CIWF_EOF\n{value}\nCIWF_EOF")
        else:
            lines.append(f"{key}={value}")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))


def write_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(markdown.rstrip("\n") + "\n")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_raw(name: str, default: str = "") -> str:
    """The value as set, without `env`'s trimming, for a name that must match exactly (a label)."""
    return os.environ.get(name, default)


def env_bool(name: str, default: bool = False) -> bool:
    value = env(name, "true" if default else "false").lower()
    if value not in ("true", "false"):
        raise CiwfError(f"{name.lower().removeprefix('ciwf_').replace('_', '-')} must be true or false, not '{value}'")
    return value == "true"


def git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, cwd=cwd).stdout


def normalize_root(root: str) -> str:
    root = os.path.normpath(root or ".").replace(os.sep, "/")
    if os.path.isabs(root) or root == ".." or root.startswith("../"):
        raise CiwfError(f"root must be a directory inside the repository, not '{root}'")
    return root


def to_root(path: str, root: str) -> str | None:
    """Repository-relative path -> root-relative path, or None when it lies outside the root."""
    if root == ".":
        return path
    prefix = root + "/"
    return path[len(prefix) :] if path.startswith(prefix) else None


def from_root(path: str, root: str) -> str:
    return path if root == "." else f"{root}/{path}"


def tracked_files(root: str, cwd: str | None = None) -> list[str]:
    """Repository-relative paths git tracks under root, read NUL-delimited so no name is split."""
    out = git("ls-files", "-z", "--", root, cwd=cwd)
    return [p for p in out.split("\0") if p]


def run_main(main) -> None:
    try:
        code = main()
    except CiwfError as exc:
        annotate("error", str(exc))
        sys.exit(1)
    sys.exit(code or 0)


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-") or "root"


def run(cmd: list[str], *, cwd: str | None = None, stdout: str | None = None, stderr: str | None = None, env=None) -> int:
    print(f"::group::{' '.join(cmd)}" + (f" (in {cwd})" if cwd else ""), flush=True)
    with contextlib.ExitStack() as stack:
        out = stack.enter_context(open(stdout, "w", encoding="utf-8")) if stdout else None
        err = stack.enter_context(open(stderr, "w", encoding="utf-8")) if stderr else None
        try:
            rc = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=err, env=env, check=False).returncode
        except FileNotFoundError:
            rc = 127
    print("::endgroup::", flush=True)
    print(f"exit {rc}", flush=True)
    return rc
