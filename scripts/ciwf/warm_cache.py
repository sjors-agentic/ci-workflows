"""warm-cache.yml (docs/warm-cache.md): the trust check and the marker of a cache warm-up.

`python -m ciwf.warm_cache` runs in both calls of the block. CIWF_MODE picks the call:

- `probe` writes `key`, the marker key of this state of the cache inputs:
  `ciwf-warm-v1-<os>-<arch>-<ISO year>w<ISO week>-<digest>`. The digest covers the block's commit
  (a new ci-workflows release can change the legs' cache keys), the caller's warm workflow file
  (no key when github.workflow_ref does not name it) and every tracked file that a pattern
  matches (DEFAULT_PATTERNS plus `hash-files`). The ISO
  week starts a new marker each week, because a toolchain such as `stable` moves without a file
  change. When the key cannot be computed, `key` is empty with a warning, and the probe reports
  cold: a warm-up that cannot prove the caches warm runs. warm-cache.yml also reports cold when
  the lookup step fails.
- `mark` writes `save` (true when `key` is set) and the marker directory that the save step
  stores under `key`.

Both refuse, with an ::error:: and exit 1, every run but a `push` or `schedule` on the default
branch of a repository that is not a fork. Only those runs may write the caches that pull
requests restore.
"""

from __future__ import annotations

import fnmatch
import hashlib
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from ciwf import gha
from ciwf.setup_ci import MISE_CONFIGS

# Files that change a Rust leg's cache key: Swatinem/rust-cache hashes the lockfiles, the manifests,
# the toolchain file and Cargo's config; mise (every config path setup-ci reads) pins the toolchain
# and the cargo tools.
DEFAULT_PATTERNS = (
    "Cargo.lock",
    "Cargo.toml",
    "rust-toolchain",
    "rust-toolchain.toml",
    ".cargo/config",
    ".cargo/config.toml",
    *MISE_CONFIGS,
    "mise.lock",
    ".tool-versions",
)
MARKER_DIR = ".ciwf-warm-marker"


def refusal(*, event: str, ref: str, default_branch: str, fork: bool) -> str:
    """Why this run may not save, or "" when it may."""
    if fork:
        return "a fork"
    if event not in ("push", "schedule"):
        return f"a {event or 'unknown'} run"
    if not default_branch or ref != f"refs/heads/{default_branch}":
        return f"a {event} run on {ref or 'an unknown ref'}"
    return ""


def matches(path: str, patterns: list[str]) -> bool:
    """A pattern matches at the repository root or under any directory (fnmatch: `*` crosses `/`)."""
    return any(fnmatch.fnmatchcase(path, p) or fnmatch.fnmatchcase(path, f"*/{p}") for p in patterns)


def workflow_path(workflow_ref: str, repository: str) -> str:
    """`owner/repo/.github/workflows/warm.yml@refs/heads/main` -> `.github/workflows/warm.yml`."""
    path = workflow_ref.rsplit("@", 1)[0]
    prefix = f"{repository}/"
    return path[len(prefix) :] if repository and path.startswith(prefix) else ""


def digest(files: list[str], block_sha: str, read=lambda p: Path(p).read_bytes()) -> str:
    h = hashlib.sha256(f"block {block_sha}\n".encode())
    for path in sorted(set(files)):
        h.update(f"{path}\0{hashlib.sha256(read(path)).hexdigest()}\n".encode())
    return h.hexdigest()[:16]


def week(now: datetime) -> str:
    year, number, _ = now.isocalendar()
    return f"{year}w{number:02d}"


def marker_key(
    *, tracked: list[str], patterns: list[str], workflow: str, block_sha: str, os_name: str, arch: str, now: datetime
) -> str:
    if not block_sha:
        raise ValueError("job.workflow_sha is empty")
    if not workflow:
        raise ValueError("the caller's workflow path is not in github.workflow_ref")
    files = [p for p in tracked if matches(p, patterns)] + [workflow]
    return f"ciwf-warm-v1-{os_name}-{arch}-{week(now)}-{digest(files, block_sha)}"


def probe() -> dict[str, str]:
    patterns = list(DEFAULT_PATTERNS) + [p.strip() for p in gha.env("CIWF_HASH_FILES").splitlines() if p.strip()]
    try:
        key = marker_key(
            tracked=gha.tracked_files("."),
            patterns=patterns,
            workflow=workflow_path(gha.env("CIWF_WORKFLOW_REF"), gha.env("CIWF_REPOSITORY")),
            block_sha=gha.env("CIWF_BLOCK_SHA"),
            os_name=gha.env("RUNNER_OS", "Linux"),
            arch=gha.env("RUNNER_ARCH", "X64"),
            now=datetime.now(UTC),
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        gha.annotate("warning", f"warm-cache: no marker key ({exc}); the warm legs run")
        key = ""
    print(f"warm-cache: marker key {key or '(none)'}")
    return {"key": key}


def mark() -> dict[str, str]:
    key = gha.env("CIWF_KEY")
    if not key:
        gha.annotate("notice", "warm-cache: the probe had no marker key, so nothing is marked and the next run warms again")
        return {"save": "false"}
    marker = Path(MARKER_DIR)
    marker.mkdir(exist_ok=True)
    (marker / "warmed").write_text(f"{key}\n{datetime.now(UTC).isoformat()}\n", encoding="utf-8")
    return {"save": "true"}


def main() -> int:
    mode = gha.env("CIWF_MODE")
    if mode not in ("probe", "mark"):
        raise gha.CiwfError(f"CIWF_MODE must be probe or mark, not '{mode}'")
    why = refusal(
        event=gha.env("CIWF_EVENT"),
        ref=gha.env("CIWF_REF"),
        default_branch=gha.env("CIWF_DEFAULT_BRANCH"),
        fork=gha.env("CIWF_FORK") == "true",
    )
    if why:
        raise gha.CiwfError(
            f"warm-cache saves only from a push or schedule on the default branch, never from {why}; "
            "call it from a workflow triggered by `push` to the default branch (docs/warm-cache.md)"
        )
    gha.write_outputs(probe() if mode == "probe" else mark())
    return 0


if __name__ == "__main__":
    gha.run_main(main)
