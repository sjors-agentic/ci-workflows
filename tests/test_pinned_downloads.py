"""Pinned tool downloads survive a flaky release host: a 504, a dropped connection, another 504, then the file.

Every workflow and composite-action step that runs `curl` is executed with a `curl` shim on PATH. The shim
points the download at a local server and runs the real curl with the step's own flags, except that it drops
`--proto =https --tlsv1.2` (the local server speaks plain HTTP) and sets `--retry-delay` to 1 (curl backs off
exponentially from 1 s when it is 0). The step then stops, usually at its checksum, because the served
file is not the pinned release; the download is what is under test, not the install after it.
"""

import os
import shutil
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SYSTEM_PATH = "/usr/bin:/bin"
BASH = shutil.which("bash") or "/bin/bash"
REAL_CURL = shutil.which("curl", path=SYSTEM_PATH)

# Values the runner supplies from inputs: cargo-codspeed's pinned version, and a runner without cargo.
SWITCHES = {"VERSION": "6.2.0", "HAS_CARGO": "false"}

# Per request to one path: 504, a connection closed without a reply, 504, then the file.
FLAKY = ("504", "reset", "504", "ok")

CURL_SHIM = """#!/bin/bash
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --proto) shift ;;
    --tlsv1.2) ;;
    --retry-delay) args+=("$1" 1); shift ;;
    https://*) args+=("$FLAKY_BASE/${1##*/}") ;;
    *) args+=("$1") ;;
  esac
  shift
done
"$REAL_CURL" "${args[@]}"
rc=$?
echo "$rc" >> "$CURL_LOG"
exit "$rc"
"""
UNAME_SHIM = '#!/bin/bash\n[ "${1:-}" = -m ] && echo x86_64 || exec /usr/bin/uname "$@"\n'


class FlakyReleaseHost(BaseHTTPRequestHandler):
    hits: dict[str, int]

    def do_GET(self):
        n = self.hits[self.path] = self.hits.get(self.path, 0) + 1
        step = FLAKY[min(n, len(FLAKY)) - 1]
        if step == "reset":
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        body = b"not the pinned release"
        self.send_response(504 if step == "504" else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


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
                if "curl " in str(s.get("run", "")) and s.get("shell", "bash") == "bash":
                    found.append((f"{where}::{s.get('name') or i}", s, [*layers, s.get("env")]))
    return found


DOWNLOADS = _download_steps()


def test_every_pinned_download_step_is_found():
    """The discovery works: the steps the 2026-12-23 outage and its siblings run are in the list."""
    assert len(DOWNLOADS) >= 12


def _run_step(step: dict, layers: list[dict | None], tmp_path: Path) -> tuple[list[str], dict[str, int]]:
    """The step against its own flaky release host: curl's exit statuses, and requests per path."""
    handler = type("Handler", (FlakyReleaseHost,), {"hits": {}})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in {"curl": CURL_SHIM, "uname": UNAME_SHIM}.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    log = tmp_path / "curl.log"
    env = {
        # A runner with no cargo or rustup of its own, so the steps that provide them download rustup-init.
        "PATH": f"{bin_dir}:{SYSTEM_PATH}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(temp),
        "RUNNER_ARCH": "X64",
        "GITHUB_PATH": str(tmp_path / "path"),
        "GITHUB_ENV": str(tmp_path / "env"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": os.devnull,
        **_step_env(*layers),
        **SWITCHES,
        "FLAKY_BASE": f"http://127.0.0.1:{server.server_port}",
        "REAL_CURL": REAL_CURL or "",
        "CURL_LOG": str(log),
    }
    try:
        subprocess.run([BASH, "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
    return (log.read_text().split() if log.exists() else []), handler.hits


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    """Every download step run at once: each waits out curl's retry delays, which add up to seconds."""
    if REAL_CURL is None:
        pytest.skip("curl is not installed")
    with ThreadPoolExecutor(max_workers=len(DOWNLOADS)) as pool:
        futures = {name: pool.submit(_run_step, step, layers, tmp_path_factory.mktemp("dl")) for name, step, layers in DOWNLOADS}
    return {name: f.result() for name, f in futures.items()}


@pytest.mark.parametrize("name", [d[0] for d in DOWNLOADS])
def test_a_pinned_download_retries_through_a_flaky_release_host(name, outcomes):
    statuses, hits = outcomes[name]
    assert statuses, "the step never reached its download"
    assert statuses[0] == "0", f"curl gave up with exit {statuses[0]} after requests {hits}"
    assert max(hits.values()) == len(FLAKY)
