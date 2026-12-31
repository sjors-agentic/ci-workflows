"""Pinned tool downloads survive a flaky release host: a 504, a dropped connection, another 504, then the file.

Every workflow and composite-action step that runs `curl`, or scripts/fetch-pinned.sh, is executed with a
`curl` shim on PATH (release_host.py). The shim points the download at a local server and runs the real curl
with the download's own flags, except that it drops `--proto =https --tlsv1.2` (the local server speaks plain
HTTP) and sets `--retry-delay` to 1. The step then stops, usually at its checksum, because the served file is
not the pinned release; the download is what is under test, not the install after it.

Why real curl and a real server: `--retry`, `--retry-all-errors` and `--retry-delay` are curl's own semantics
(which statuses and dropped connections retry, how long it waits), so only a real curl against a server that
answers 504 twice and drops a connection once shows the flags do what the PR needs. About 8 s in all: curl's
retry delays, with every step running in parallel.

The steps run with a PATH of the shims and symlinks to the utilities they need, and nothing else, so a host
`cargo` or `rustup` can neither short-circuit a step nor reach the network.
"""

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from release_host import FLAKY, ReleaseHost, write_shims

REPO = Path(__file__).resolve().parent.parent
REAL_CURL = shutil.which("curl")

# The utilities the download steps run, besides the shims: nothing else is on their PATH.
UTILITIES = (
    "bash",
    "tar",
    "sha256sum",
    "shasum",
    "mkdir",
    "chmod",
    "cp",
    "mv",
    "rm",
    "mktemp",
    "install",
    "cut",
    "find",
    "wc",
    "tr",
)

# Values the runner supplies from inputs: cargo-codspeed's pinned version, a runner without cargo, and
# dist-plan's dist-version and dist-sha256, which fetch-pinned.sh checks before it downloads.
SWITCHES = {
    "VERSION": "6.2.0",
    "HAS_CARGO": "false",
    "CIWF_DIST_VERSION": "0.34.0",
    "CIWF_DIST_SHA256": "7fee44ff3ff71ed0064b32d4ec62fee6b58bd37c5887b12a86aedddc5af0c7b5",
}


def _step_env(*layers: dict | None) -> dict[str, str]:
    """env: blocks from workflow to step. An expression has no value off the runner, so it reads `true`: a
    switch such as DOCKER turns on and a version reads as text."""
    env: dict[str, str] = {}
    for layer in layers:
        for k, v in (layer or {}).items():
            env[k] = "true" if "${{" in str(v) else str(v)
    return env


def _download_steps() -> list[tuple[str, dict, list[dict | None]]]:
    found = []
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")) + sorted((REPO / "actions").glob("*/action.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        rel = str(path.relative_to(REPO))
        if "runs" in doc:
            # A composite action's pins sit in a step of their own and reach the others through GITHUB_ENV.
            scopes = [(rel, doc["runs"]["steps"], [st.get("env") for st in doc["runs"]["steps"]])]
        else:
            scopes = [(f"{rel}::{j}", job.get("steps") or [], [doc.get("env"), job.get("env")]) for j, job in doc["jobs"].items()]
        for where, steps, layers in scopes:
            for i, s in enumerate(steps):
                run = str(s.get("run", ""))
                if ("curl " in run or "fetch-pinned.sh" in run) and s.get("shell", "bash") == "bash":
                    found.append((f"{where}::{s.get('name') or i}", s, [*layers, s.get("env")]))
    return found


DOWNLOADS = _download_steps()


def test_the_download_steps_are_found():
    """A discoverer that finds nothing would let every case below pass by not existing."""
    assert DOWNLOADS


def _toolbox(root: Path) -> Path:
    """The PATH of a step: the shims, and a symlink to each utility found on the host."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    write_shims(bin_dir)
    for name in UTILITIES:
        found = shutil.which(name)
        if found:
            (bin_dir / name).symlink_to(found)
    return bin_dir


def _run_step(step: dict, layers: list[dict | None], root: Path) -> tuple[list[str], dict[str, int]]:
    """The step against its own flaky release host: curl's exit statuses, and requests per path."""
    bin_dir = _toolbox(root)
    workspace = root / "workspace"
    workspace.mkdir()
    # The ci-workflows checkout of a workflow, and this repository as self-test.yml's own checkout.
    (workspace / ".ci-workflows").symlink_to(REPO)
    (workspace / "scripts").symlink_to(REPO / "scripts")
    temp = root / "runner-temp"
    temp.mkdir()
    log = root / "curl.log"
    with ReleaseHost() as host:
        env = {
            "PATH": str(bin_dir),
            "HOME": str(root),
            "GITHUB_WORKSPACE": str(workspace),
            "RUNNER_TEMP": str(temp),
            "RUNNER_ARCH": "X64",
            "GITHUB_PATH": str(root / "path"),
            "GITHUB_ENV": str(root / "env"),
            "GITHUB_OUTPUT": str(root / "out"),
            "GITHUB_STEP_SUMMARY": os.devnull,
            **_step_env(*layers),
            **SWITCHES,
            "CIWF_SCRIPTS": str(REPO / "scripts"),  # a composite action's github.action_path/../../scripts
            "FLAKY_BASE": host.base,
            "REAL_CURL": REAL_CURL or "",
            "CURL_LOG": str(log),
        }
        subprocess.run(["bash", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True, check=False, timeout=60)
    return (log.read_text().split() if log.exists() else []), host.hits


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    """Every download step run at once: each waits out curl's retry delays, which add up to seconds. A fake
    `cargo` and `rustup` sit on the host PATH; a step that reaches either has left its marker."""
    if REAL_CURL is None:
        pytest.skip("curl is not installed")
    fakes = tmp_path_factory.mktemp("fakes")
    marker = fakes / "ran"
    for name in ("cargo", "rustup"):
        (fakes / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 0\n')
        (fakes / name).chmod(0o755)
    with pytest.MonkeyPatch.context() as mp, ThreadPoolExecutor(max_workers=len(DOWNLOADS)) as pool:
        mp.setenv("PATH", f"{fakes}{os.pathsep}{os.environ['PATH']}")
        futures = {name: pool.submit(_run_step, step, layers, tmp_path_factory.mktemp("dl")) for name, step, layers in DOWNLOADS}
        results = {name: f.result() for name, f in futures.items()}
    results["fake cargo or rustup ran"] = (marker.read_text().split("\n") if marker.exists() else [], {})
    return results


@pytest.mark.parametrize("name", [d[0] for d in DOWNLOADS])
def test_a_pinned_download_retries_through_a_flaky_release_host(name, outcomes):
    statuses, hits = outcomes[name]
    assert statuses, "the step never reached its download"
    assert statuses[0] == "0", f"curl gave up with exit {statuses[0]} after requests {hits}"
    assert max(hits.values()) == len(FLAKY)


def test_no_step_reached_a_host_cargo_or_rustup(outcomes):
    """The steps ran with a PATH of their own: the cargo and rustup on the host's PATH stayed out of reach."""
    assert outcomes["fake cargo or rustup ran"][0] == []
