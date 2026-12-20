"""Self-test of select-runner.yml's trust, POOL_FORCE and POOL_OFF decision, end to end through `ciwf.runner`.

`python3 scripts/selftest_runner.py` runs `python -m ciwf.runner` once per case, with the env that
select-runner.yml sets, and checks the step outputs it writes. A merge-group case points
GITHUB_API_URL at a local server that answers the merge queue query with a fixture, an HTTP error
or a body that is not JSON, or at a closed port. The cases:

- POOL_FORCE on a trusted pull request gives the pool labels, with no query;
- POOL_FORCE never reaches a fork pull request, a Dependabot run, a push to a merge queue branch
  or a dispatch off the default branch;
- POOL_FORCE reads its value without case, as Actions compares strings;
- POOL_OFF gives the fallback with no query, on every event and in a merge group, and it beats
  POOL_FORCE;
- POOL_OFF ignores a `fallback` input that names a pool runner and computes the hosted or Blacksmith
  fallback; a hosted `fallback` input still wins, and with POOL_OFF off the pool label stays;
- a merge group whose PRs are all from this repository may use the pool, in both modes;
- a fork in the group, or an entry ahead of it missing from the answer, gives the fallback, in
  both modes;
- a query that fails (HTTP 500, a GraphQL error, a body that is not JSON, no server) gives the
  fallback, in both modes.
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OWNER_REPO = "ciwf/fixture"
SHA = "d" * 40
HEAD_REF = f"refs/heads/gh-readonly-queue/main/pr-7-{'e' * 40}"
HEAVY = '["self-hosted","linux","x64","pool-x86-large"]'


def entry(number: int, position: int, fork: bool, oid: str = "f" * 40) -> dict:
    return {"position": position, "headCommit": {"oid": oid}, "pullRequest": {"number": number, "isCrossRepository": fork}}


def queue(*nodes: dict) -> tuple[int, bytes]:
    data = {"data": {"repository": {"mergeQueue": {"entries": {"pageInfo": {"hasNextPage": False}, "nodes": list(nodes)}}}}}
    return 200, json.dumps(data).encode()


# Positions are 1-based, as the live API answers.
SAME_REPO = queue(entry(5, 1, False), entry(7, 2, False, SHA))
FORK_AHEAD = queue(entry(5, 1, True), entry(7, 2, False, SHA))
FORK_BEHIND = queue(entry(7, 1, False, SHA), entry(9, 2, True))
GAP_AHEAD = queue(entry(7, 2, False, SHA))
GRAPHQL_ERROR = (200, json.dumps({"errors": [{"message": "Resource not accessible by integration"}]}).encode())


@dataclass
class Case:
    name: str
    event: str
    expect: dict[str, str]
    force: str = ""
    off: str = ""
    actor: str = "octocat"
    head_repo: str = ""
    answer: tuple[int, bytes] | None = None  # the merge queue server's reply; None: no server
    reason: str = ""  # a substring of mode-reason
    summary: str = ""  # a substring the step summary must hold
    ref: str = ""  # github.ref; empty: refs/heads/main, or the queue ref for merge_group
    queries: int | None = None  # queries the server must have seen; a failed one is tried twice
    env: dict[str, str] = field(default_factory=dict)
    fallback: str = ""  # the caller's `fallback` input
    want_fallback: str = "ubuntu-latest"  # the fallback-json the step must write


CASES = [
    Case("force-pr", "pull_request", {"mode": "force", "pool-json": HEAVY}, force="true", head_repo=OWNER_REPO),
    Case("force-push", "push", {"mode": "force", "pool-json": HEAVY}, force="true"),
    Case("auto-pr", "pull_request", {"mode": "select"}, head_repo=OWNER_REPO),
    Case("force-off-value", "pull_request", {"mode": "select"}, force="yes", head_repo=OWNER_REPO),
    Case(
        "force-fork-pr",
        "pull_request",
        {"mode": "fallback"},
        force="true",
        head_repo="someone/fixture",
        reason="another repository",
    ),
    Case("force-empty-head", "pull_request", {"mode": "fallback"}, force="true", reason="another repository"),
    Case("force-dependabot", "pull_request", {"mode": "fallback"}, force="true", actor="dependabot[bot]", head_repo=OWNER_REPO),
    Case("force-pr-target", "pull_request_target", {"mode": "fallback"}, force="true", head_repo=OWNER_REPO),
    Case("force-mixed-case", "push", {"mode": "force", "pool-json": HEAVY}, force="True"),
    Case("force-padded", "push", {"mode": "select"}, force=" true"),
    Case("force-dispatch-main", "workflow_dispatch", {"mode": "force", "pool-json": HEAVY}, force="true"),
    # Git allows trailing Unicode whitespace in a branch name; it must not read as the default branch.
    Case(
        "force-dispatch-padded-ref",
        "workflow_dispatch",
        {"mode": "fallback"},
        force="true",
        ref="refs/heads/main\u00a0",
        reason="other than the default branch",
    ),
    Case(
        "force-dispatch-branch",
        "workflow_dispatch",
        {"mode": "fallback"},
        force="true",
        ref="refs/heads/staging",
        reason="other than the default branch",
    ),
    Case("force-queue-branch-push", "push", {"mode": "fallback"}, force="true", ref=HEAD_REF, reason="merge queue branch"),
    Case(
        "off-pr",
        "pull_request",
        {"mode": "fallback"},
        off="true",
        head_repo=OWNER_REPO,
        reason="pool off (POOL_OFF)",
        summary="pool off (POOL_OFF)",
    ),
    Case("off-push", "push", {"mode": "fallback"}, off="true", reason="pool off (POOL_OFF)", summary="pool off (POOL_OFF)"),
    Case("off-mixed-case", "push", {"mode": "fallback"}, off="True", reason="pool off (POOL_OFF)"),
    Case("off-padded", "push", {"mode": "select"}, off=" true"),
    Case("off-false", "push", {"mode": "select"}, off="false"),
    Case("off-beats-force", "push", {"mode": "fallback"}, force="true", off="true", reason="pool off (POOL_OFF)"),
    Case("off-dispatch-main", "workflow_dispatch", {"mode": "fallback"}, off="true", reason="pool off (POOL_OFF)"),
    # A server answers, and it must see no query: POOL_OFF never reads the merge queue.
    Case(
        "off-group",
        "merge_group",
        {"mode": "fallback"},
        off="true",
        answer=SAME_REPO,
        reason="pool off (POOL_OFF)",
        summary="pool off (POOL_OFF)",
        queries=0,
    ),
    Case(
        "off-group-beats-force",
        "merge_group",
        {"mode": "fallback"},
        force="true",
        off="true",
        answer=SAME_REPO,
        reason="pool off (POOL_OFF)",
        queries=0,
    ),
    # A caller whose `fallback:` is a pool label: the kill switch must still leave the pool.
    Case(
        "off-pool-fallback",
        "push",
        {"mode": "fallback"},
        off="true",
        fallback="pool-x86",
        reason="pool off (POOL_OFF)",
        env={"CIWF_BLACKSMITH": "true", "CIWF_OWNER_TYPE": "Organization", "CIWF_RUN_NUMBER": "3"},
        want_fallback="blacksmith-4vcpu-ubuntu-2404",
    ),
    Case("off-pool-fallback-hosted", "push", {"mode": "fallback"}, off="true", fallback="pool-x86-large"),
    Case("off-self-hosted-fallback", "push", {"mode": "fallback"}, off="true", fallback="Self-Hosted"),
    Case(
        "off-hosted-fallback-wins",
        "push",
        {"mode": "fallback"},
        off="true",
        fallback="ubuntu-24.04",
        want_fallback="ubuntu-24.04",
    ),
    Case("pool-fallback-kept", "push", {"mode": "select"}, fallback="pool-x86", want_fallback="pool-x86"),
    Case(
        "off-group-pool-fallback",
        "merge_group",
        {"mode": "fallback"},
        off="true",
        fallback="pool-x86-large",
        answer=SAME_REPO,
        queries=0,
    ),
    Case("group-trusted-auto", "merge_group", {"mode": "select"}, answer=SAME_REPO, reason="#5, #7", queries=1),
    Case("group-trusted-force", "merge_group", {"mode": "force", "pool-json": HEAVY}, force="true", answer=SAME_REPO, queries=1),
    Case("group-fork-behind", "merge_group", {"mode": "force"}, force="true", answer=FORK_BEHIND, queries=1),
    Case("group-fork-auto", "merge_group", {"mode": "fallback"}, answer=FORK_AHEAD, reason="PR #5 in the group"),
    Case("group-fork-force", "merge_group", {"mode": "fallback"}, force="true", answer=FORK_AHEAD, reason="PR #5 in the group"),
    Case(
        "group-missing-entry",
        "merge_group",
        {"mode": "fallback"},
        force="true",
        answer=queue(entry(5, 1, False)),
        reason="found 0",
    ),
    Case("group-gap-auto", "merge_group", {"mode": "fallback"}, answer=GAP_AHEAD, reason="not positions 1 to 2"),
    Case("group-gap-force", "merge_group", {"mode": "fallback"}, force="true", answer=GAP_AHEAD, reason="not positions 1 to 2"),
    Case("group-api-500", "merge_group", {"mode": "fallback"}, force="true", answer=(500, b"{}"), reason="(ApiError)", queries=2),
    Case("group-api-error", "merge_group", {"mode": "fallback"}, answer=GRAPHQL_ERROR, reason="(ApiError)", queries=2),
    Case(
        "group-api-not-json",
        "merge_group",
        {"mode": "fallback"},
        force="true",
        answer=(200, b"<html>"),
        reason="(ApiError)",
        queries=2,
    ),
    Case("group-api-down", "merge_group", {"mode": "fallback"}, force="true", reason="(ApiError)"),
]


class Server:
    """A one-route GraphQL stand-in that replies with a fixed (status, body) and counts queries."""

    def __init__(self, answer: tuple[int, bytes]) -> None:
        status, body = answer
        self.queries = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                outer.queries += 1
                try:
                    sent = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                    ok = self.path == "/graphql" and sent["variables"] == {"owner": "ciwf", "name": "fixture", "branch": "main"}
                except (ValueError, KeyError, TypeError):
                    ok = False
                self.send_response(status if ok else 400)
                self.end_headers()
                self.wfile.write(body if ok else b"{}")

            def log_message(self, format, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def run(case: Case, tmp: Path) -> list[str]:
    server = Server(case.answer) if case.answer else None
    out = tmp / f"{case.name}.out"
    summary_file = tmp / f"{case.name}.summary"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(REPO / "scripts"),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "GITHUB_API_URL": server.url if server else closed_port(),
        "GH_TOKEN": "selftest-token",
        "CIWF_CLASS": "heavy",
        "CIWF_BLACKSMITH": "false",
        "CIWF_FALLBACK": case.fallback,
        "CIWF_RUN_NUMBER": "3",
        "CIWF_POOL_FORCE": case.force,
        "CIWF_POOL_OFF": case.off,
        "CIWF_EVENT": case.event,
        "CIWF_ACTOR": case.actor,
        "CIWF_REPOSITORY": OWNER_REPO,
        "CIWF_REF": case.ref or (HEAD_REF if case.event == "merge_group" else "refs/heads/main"),
        "CIWF_DEFAULT_BRANCH": "main",
        "CIWF_HEAD_REPO": case.head_repo,
        "CIWF_MG_BASE_REF": "main" if case.event == "merge_group" else "",
        "CIWF_MG_HEAD_REF": HEAD_REF if case.event == "merge_group" else "",
        "CIWF_MG_HEAD_SHA": SHA if case.event == "merge_group" else "",
        **case.env,
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "ciwf.runner"], check=False, env=env, capture_output=True, text=True, timeout=120
        )
    finally:
        if server:
            server.close()
    if proc.returncode != 0:
        return [f"exit {proc.returncode}: {proc.stdout}{proc.stderr}"]
    got = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines() if "=" in line)
    errs = [f"{k} {got.get(k)!r}, expected {v!r}" for k, v in case.expect.items() if got.get(k) != v]
    if got.get("fallback-json") != json.dumps(case.want_fallback):
        errs.append(f"fallback-json {got.get('fallback-json')!r}")
    if case.reason and case.reason not in got.get("mode-reason", ""):
        errs.append(f"mode-reason {got.get('mode-reason')!r} lacks {case.reason!r}")
    if case.summary:
        text = summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        if case.summary not in text:
            errs.append(f"step summary {text!r} lacks {case.summary!r}")
    seen = server.queries if server else 0
    want = case.queries if case.queries is not None else (1 if server else 0)
    if seen != want:
        errs.append(f"{seen} merge queue queries, expected {want}")
    return errs


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        for case in CASES:
            errs = run(case, Path(tmp))
            print(f"{'ok  ' if not errs else 'FAIL'} {case.name}")
            for e in errs:
                print(f"::error title=select-runner {case.name}::{e}")
            failures += bool(errs)
    print(f"{len(CASES) - failures}/{len(CASES)} select-runner cases passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
