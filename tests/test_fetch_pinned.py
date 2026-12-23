"""scripts/fetch-pinned.sh <url> <sha256> <dest>: a pinned download served from the tool cache when it can be,
and never trusted without its checksum (docs/caching.md, "Tool downloads").

The helper runs against a local host through the `curl` shim of release_host.py.
"""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from release_host import ReleaseHost, write_shims

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "scripts" / "fetch-pinned.sh"
REAL_CURL = shutil.which("curl")
BODY = b"the pinned release"
SHA = hashlib.sha256(BODY).hexdigest()

pytestmark = pytest.mark.skipif(REAL_CURL is None, reason="curl is not installed")


def fetch(tmp_path: Path, host: ReleaseHost, cache: Path | None, sha: str = SHA, **env: str):
    """One run of the helper: (completed process, the destination file, the requests curl made)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    write_shims(bin_dir)
    log = tmp_path / "curl.log"
    full = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FLAKY_BASE": host.base,
        "REAL_CURL": REAL_CURL or "",
        "CURL_LOG": str(log),
        **env,
    }
    if cache is not None:
        full["CIWF_TOOL_CACHE"] = str(cache)
    dest = tmp_path / "tool.tar.gz"
    p = subprocess.run(
        ["bash", str(HELPER), "https://example.invalid/releases/tool.tar.gz", sha, str(dest)],
        cwd=tmp_path,
        env=full,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return p, dest, (log.read_text().split() if log.exists() else [])


def entry(cache: Path, sha: str = SHA) -> Path:
    return cache / "sha256" / sha


def seed(cache: Path, data: bytes, sha: str = SHA) -> None:
    entry(cache, sha).parent.mkdir(parents=True, exist_ok=True)
    entry(cache, sha).write_bytes(data)


def test_a_cache_hit_makes_no_request(tmp_path):
    cache = tmp_path / "cache"
    seed(cache, BODY)
    with ReleaseHost(BODY, ("ok",)) as host:
        p, dest, curls = fetch(tmp_path, host, cache)
    assert p.returncode == 0, p.stderr
    assert dest.read_bytes() == BODY
    assert host.hits == {} and curls == []


def test_a_miss_downloads_then_fills_the_cache(tmp_path):
    cache = tmp_path / "cache"
    with ReleaseHost(BODY, ("ok",)) as host:
        p, dest, _ = fetch(tmp_path, host, cache)
        assert p.returncode == 0, p.stderr
        assert dest.read_bytes() == BODY and host.hits == {"/tool.tar.gz": 1}
        assert entry(cache).read_bytes() == BODY
        assert [f.name for f in entry(cache).parent.iterdir()] == [SHA], "no temp file is left behind"
        dest.unlink()
        p, dest, _ = fetch(tmp_path, host, cache)
    assert p.returncode == 0 and dest.read_bytes() == BODY
    assert host.hits == {"/tool.tar.gz": 1}, "the second run came from the cache"


def test_a_corrupt_cached_file_is_replaced_by_a_correct_download(tmp_path):
    cache = tmp_path / "cache"
    seed(cache, b"poisoned")
    with ReleaseHost(BODY, ("ok",)) as host:
        p, dest, _ = fetch(tmp_path, host, cache)
    assert p.returncode == 0, p.stderr
    assert dest.read_bytes() == BODY and host.hits == {"/tool.tar.gz": 1}
    assert entry(cache).read_bytes() == BODY
    assert "failed its checksum" in p.stdout + p.stderr


def test_a_wrong_checksum_from_the_server_fails_and_caches_nothing(tmp_path):
    cache = tmp_path / "cache"
    with ReleaseHost(b"not what was pinned", ("ok",)) as host:
        p, dest, _ = fetch(tmp_path, host, cache)
    assert p.returncode != 0
    assert not dest.exists(), "an unverified file is not left to be used"
    assert not list(cache.rglob("*")) or all(f.is_dir() for f in cache.rglob("*")), "nothing was cached"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only directory")
def test_a_read_only_cache_still_succeeds_with_a_warning(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.chmod(0o500)
    try:
        with ReleaseHost(BODY, ("ok",)) as host:
            p, dest, _ = fetch(tmp_path, host, cache)
    finally:
        cache.chmod(0o700)
    assert p.returncode == 0, p.stderr
    assert dest.read_bytes() == BODY
    assert "::warning::" in p.stdout + p.stderr and not list(cache.iterdir())


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only directory")
def test_a_corrupt_entry_in_a_read_only_cache_still_ends_with_a_verified_download(tmp_path):
    """The bad entry cannot be deleted and the store is skipped: the step still gets the right bytes."""
    cache = tmp_path / "cache"
    seed(cache, b"poisoned")
    entry(cache).parent.chmod(0o500)
    try:
        with ReleaseHost(BODY, ("ok",)) as host:
            p, dest, _ = fetch(tmp_path, host, cache)
    finally:
        entry(cache).parent.chmod(0o700)
    assert p.returncode == 0, p.stderr
    assert dest.read_bytes() == BODY and host.hits == {"/tool.tar.gz": 1}
    assert entry(cache).read_bytes() == b"poisoned", "the entry is still there and never used"
    assert p.stdout.count("::warning::") >= 2, "one warning for the entry, one for the store"


@pytest.mark.parametrize("cache", [None, "missing/ciwf-tools"], ids=["unset", "missing-dir"])
def test_an_unset_or_missing_cache_dir_works(tmp_path, cache):
    path = None if cache is None else tmp_path / cache
    with ReleaseHost(BODY, ("ok",)) as host:
        p, dest, _ = fetch(tmp_path, host, path)
    assert p.returncode == 0, p.stderr
    assert dest.read_bytes() == BODY
    if path is not None:
        assert entry(path).read_bytes() == BODY, "a missing directory is created"


@pytest.mark.parametrize("sha", ["../../etc/passwd", SHA.upper(), SHA[:-1], ""])
def test_a_checksum_that_is_not_64_lowercase_hex_is_refused_before_any_request(tmp_path, sha):
    with ReleaseHost(BODY, ("ok",)) as host:
        p, dest, curls = fetch(tmp_path, host, tmp_path / "cache", sha=sha)
    assert p.returncode == 2
    assert host.hits == {} and curls == [] and not dest.exists()
