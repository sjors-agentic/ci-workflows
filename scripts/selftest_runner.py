"""Self-test of select-runner.yml's routing, end to end through `ciwf.runner`.

`python3 scripts/selftest_runner.py` runs `python -m ciwf.runner` once per case, with the env that
select-runner.yml sets, and checks the step outputs it writes. A merge-group case points
GITHUB_API_URL at a local server that answers the merge queue query with a fixture, an HTTP error
or a body that is not JSON, or at a closed port. The cases:

- the fixed split: a user-owned repository stays hosted, a private organization repository always
  uses the pool, a public one sends light and heavy jobs to the pool when `bucket < share` and
  the rest to the hosted fallback (the bucket is computed here with hashlib, independently of the
  script);
- the heavy share: the input beats POOL_SHARE, which beats the default 50; values clamp to 0..100; a
  value that is not a number gives 50 and a warning;
- the light share: `pool-share-light` beats POOL_SHARE_LIGHT, which beats the default 100, with the
  same clamp; POOL_SHARE does not move light jobs and POOL_SHARE_LIGHT does not move heavy ones;
- a route that takes the fallback makes no merge-queue query, and one that takes the pool reads it;
- POOL_FORCE on a trusted pull request gives the pool labels, with no query;
- POOL_FORCE never reaches a fork pull request, a Dependabot run, a push to a merge queue branch
  or a dispatch off the default branch;
- POOL_FORCE reads its value without case, as Actions compares strings;
- POOL_OFF gives the fallback with no query, on every event and in a merge group, and it beats
  POOL_FORCE and the pool routes;
- POOL_OFF ignores a `fallback` input that names a pool runner and computes the hosted or Blacksmith
  fallback; a hosted `fallback` input still wins, and with POOL_OFF off the pool label stays;
- a merge group whose PRs are all from this repository may use the pool;
- a fork in the group, or an entry ahead of it missing from the answer, gives the fallback;
- a query that fails (HTTP 500, a GraphQL error, a body that is not JSON, no server) gives the
  fallback.
"""

from __future__ import annotations

import hashlib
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
LIGHT = '["self-hosted","linux","x64","pool-x86"]'
RUN_ID = "4242"
JOB_KEY = "job-a"
# The documented bucket, computed here without ciwf: int(sha256(run_id:attempt:job_key)[:8], 16) % 100.
BUCKET = int(hashlib.sha256(f"{RUN_ID}:1:{JOB_KEY}".encode()).hexdigest()[:8], 16) % 100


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
    owner: str = "Organization"  # github.event.repository.owner.type
    private: str = "true"  # github.event.repository.private
    cls: str = "heavy"
    share_input: str = ""  # the pool-share input
    share_var: str = ""  # vars.POOL_SHARE
    light_input: str = ""  # the pool-share-light input
    light_var: str = ""  # vars.POOL_SHARE_LIGHT
    job_key: str = JOB_KEY
    warns: str = ""  # a substring a ::warning:: annotation must hold


CASES = [
    Case("force-pr", "pull_request", {"mode": "pool", "route": "force", "pool-json": HEAVY}, force="true", head_repo=OWNER_REPO),
    Case("force-push", "push", {"mode": "pool", "route": "force", "pool-json": HEAVY}, force="true"),
    Case("auto-pr", "pull_request", {"mode": "pool", "route": "private-org"}, head_repo=OWNER_REPO),
    Case("force-off-value", "pull_request", {"mode": "pool", "route": "private-org"}, force="yes", head_repo=OWNER_REPO),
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
    Case("force-mixed-case", "push", {"mode": "pool", "route": "force", "pool-json": HEAVY}, force="True"),
    Case("force-padded", "push", {"mode": "pool", "route": "private-org"}, force=" true"),
    Case("force-dispatch-main", "workflow_dispatch", {"mode": "pool", "route": "force", "pool-json": HEAVY}, force="true"),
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
    Case("off-padded", "push", {"mode": "pool", "route": "private-org"}, off=" true"),
    Case("off-false", "push", {"mode": "pool", "route": "private-org"}, off="false"),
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
    Case("pool-fallback-kept", "push", {"mode": "pool", "route": "private-org"}, fallback="pool-x86", want_fallback="pool-x86"),
    Case(
        "off-group-pool-fallback",
        "merge_group",
        {"mode": "fallback"},
        off="true",
        fallback="pool-x86-large",
        answer=SAME_REPO,
        queries=0,
    ),
    Case(
        "group-trusted-auto",
        "merge_group",
        {"mode": "pool", "route": "private-org"},
        answer=SAME_REPO,
        reason="#5, #7",
        queries=1,
    ),
    Case(
        "group-trusted-force",
        "merge_group",
        {"mode": "pool", "route": "force", "pool-json": HEAVY},
        force="true",
        answer=SAME_REPO,
        queries=1,
    ),
    Case("group-fork-behind", "merge_group", {"mode": "pool", "route": "force"}, force="true", answer=FORK_BEHIND, queries=1),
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
    # The fixed split. A route that takes the fallback makes no merge-queue query.
    Case("personal-pr", "pull_request", {"mode": "fallback", "route": "personal"}, owner="User", head_repo=OWNER_REPO),
    Case("personal-private", "push", {"mode": "fallback", "route": "personal"}, owner="User", private="true"),
    Case("personal-group", "merge_group", {"mode": "fallback", "route": "personal"}, owner="User", answer=SAME_REPO, queries=0),
    Case("personal-force", "push", {"mode": "pool", "route": "force", "pool-json": HEAVY}, owner="User", force="true"),
    Case("private-light", "push", {"mode": "pool", "route": "private-org", "pool-json": HEAVY}, cls="light"),
    Case(
        "private-ignores-share",
        "push",
        {"mode": "pool", "route": "private-org", "share": "0"},
        share_input="0",
        summary="a private organization repository always uses the pool",
    ),
    # Light jobs of a public repository: the default share is 100, so they use the pool until lowered.
    Case(
        "public-light-default",
        "push",
        {"mode": "pool", "route": "public-light", "pool-json": LIGHT, "share": "100"},
        private="false",
        cls="light",
        summary="(default)",
    ),
    Case(
        "public-light-none",
        "push",
        {"mode": "fallback", "route": "public-light", "share": "0"},
        private="false",
        cls="light",
        light_input="0",
        reason="is not below share 0",
    ),
    Case(
        "public-light-below",
        "push",
        {"mode": "pool", "route": "public-light", "pool-json": LIGHT, "bucket": str(BUCKET), "share": str(BUCKET + 1)},
        private="false",
        cls="light",
        light_input=str(BUCKET + 1),
        summary=f"Bucket {BUCKET}, share {BUCKET + 1} (pool-share-light input)",
    ),
    Case(
        "public-light-at",
        "push",
        {"mode": "fallback", "route": "public-light", "bucket": str(BUCKET), "share": str(BUCKET)},
        private="false",
        cls="light",
        light_input=str(BUCKET),
    ),
    Case(
        "public-light-var",
        "push",
        {"mode": "fallback", "route": "public-light", "share": "0"},
        private="false",
        cls="light",
        light_var="0",
        summary="(POOL_SHARE_LIGHT)",
    ),
    Case(
        "public-light-input-beats-var",
        "push",
        {"mode": "pool", "route": "public-light", "share": "100"},
        private="false",
        cls="light",
        light_input="100",
        light_var="0",
    ),
    # POOL_SHARE moves heavy jobs only; POOL_SHARE_LIGHT moves light jobs only.
    Case(
        "public-light-ignores-heavy-share",
        "push",
        {"mode": "pool", "route": "public-light", "share": "100"},
        private="false",
        cls="light",
        share_input="0",
        share_var="0",
    ),
    Case(
        "public-heavy-ignores-light-share",
        "push",
        {"mode": "pool" if BUCKET < 50 else "fallback", "route": "public-heavy", "share": "50"},
        private="false",
        light_input="0",
        light_var="0",
    ),
    Case(
        "public-light-clamp-high",
        "push",
        {"mode": "pool", "share": "100"},
        private="false",
        cls="light",
        light_input="250",
        warns="outside 0..100",
    ),
    Case(
        "public-light-clamp-low",
        "push",
        {"mode": "fallback", "share": "0"},
        private="false",
        cls="light",
        light_input="-3",
        warns="outside 0..100",
    ),
    Case(
        "public-light-not-a-number",
        "push",
        {"mode": "pool", "share": "100"},
        private="false",
        cls="light",
        light_input="lots",
        warns="not a number; using 100",
    ),
    # A bad value for the other class raises no warning.
    Case(
        "public-light-ignores-bad-heavy-share",
        "push",
        {"mode": "pool", "share": "100"},
        private="false",
        cls="light",
        share_input="lots",
    ),
    Case(
        "public-light-group",
        "merge_group",
        {"mode": "pool", "route": "public-light", "pool-json": LIGHT},
        private="false",
        cls="light",
        answer=SAME_REPO,
        queries=1,
    ),
    Case(
        "public-light-group-fork",
        "merge_group",
        {"mode": "fallback", "route": "untrusted"},
        private="false",
        cls="light",
        answer=FORK_AHEAD,
        reason="PR #5 in the group",
        queries=1,
    ),
    Case(
        "public-light-group-hosted",
        "merge_group",
        {"mode": "fallback", "route": "public-light"},
        private="false",
        cls="light",
        light_input="0",
        answer=SAME_REPO,
        queries=0,
    ),
    Case(
        "public-light-pr-fork",
        "pull_request",
        {"mode": "fallback", "route": "untrusted"},
        private="false",
        cls="light",
        head_repo="someone/fixture",
    ),
    Case("public-light-off", "push", {"mode": "fallback", "route": "off"}, private="false", cls="light", off="true"),
    Case("public-light-personal", "push", {"mode": "fallback", "route": "personal"}, owner="User", private="false", cls="light"),
    Case(
        "public-unknown-visibility",
        "push",
        {"mode": "pool", "route": "public-light", "pool-json": LIGHT},
        private="",
        cls="light",
    ),
    Case(
        "public-heavy-all",
        "push",
        {"mode": "pool", "route": "public-heavy", "pool-json": HEAVY, "share": "100"},
        private="false",
        share_input="100",
        reason="is below share 100",
    ),
    Case(
        "public-heavy-none",
        "push",
        {"mode": "fallback", "route": "public-heavy", "share": "0"},
        private="false",
        share_input="0",
        reason="is not below share 0",
    ),
    Case(
        "public-heavy-below",
        "push",
        {"mode": "pool", "route": "public-heavy", "bucket": str(BUCKET), "share": str(BUCKET + 1)},
        private="false",
        share_input=str(BUCKET + 1),
        summary=f"Bucket {BUCKET}, share {BUCKET + 1}",
    ),
    Case(
        "public-heavy-at",
        "push",
        {"mode": "fallback", "route": "public-heavy", "bucket": str(BUCKET), "share": str(BUCKET)},
        private="false",
        share_input=str(BUCKET),
    ),
    Case(
        "public-heavy-var",
        "push",
        {"mode": "pool", "route": "public-heavy", "share": "100"},
        private="false",
        share_var="100",
        summary="(POOL_SHARE)",
    ),
    Case(
        "public-heavy-input-beats-var",
        "push",
        {"mode": "fallback", "share": "0"},
        private="false",
        share_input="0",
        share_var="100",
    ),
    Case(
        "public-heavy-clamp-high",
        "push",
        {"mode": "pool", "share": "100"},
        private="false",
        share_input="250",
        warns="outside 0..100",
    ),
    Case(
        "public-heavy-clamp-low",
        "push",
        {"mode": "fallback", "share": "0"},
        private="false",
        share_input="-3",
        warns="outside 0..100",
    ),
    Case(
        "public-heavy-not-a-number",
        "push",
        {"mode": "pool" if BUCKET < 50 else "fallback", "share": "50"},
        private="false",
        share_input="lots",
        warns="not a number",
    ),
    Case(
        "public-heavy-default-share",
        "push",
        {"mode": "pool" if BUCKET < 50 else "fallback", "share": "50"},
        private="false",
        summary="(default)",
    ),
    # A merge group on a pool route reads the queue; a fork keeps the fallback.
    Case(
        "public-heavy-group",
        "merge_group",
        {"mode": "pool", "route": "public-heavy"},
        private="false",
        share_input="100",
        answer=SAME_REPO,
        queries=1,
    ),
    Case(
        "public-heavy-group-fork",
        "merge_group",
        {"mode": "fallback", "route": "untrusted"},
        private="false",
        share_input="100",
        answer=FORK_AHEAD,
        reason="PR #5 in the group",
        queries=1,
    ),
    Case(
        "public-heavy-group-hosted",
        "merge_group",
        {"mode": "fallback", "route": "public-heavy"},
        private="false",
        share_input="0",
        answer=SAME_REPO,
        queries=0,
    ),
    # A fallback input that names a pool runner never applies in a merge group or to an untrusted run.
    Case(
        "public-light-group-pool-fallback",
        "merge_group",
        {"mode": "fallback", "route": "public-light"},
        private="false",
        cls="light",
        light_input="0",
        fallback="pool-x86",
        answer=FORK_AHEAD,
        queries=0,
    ),
    Case(
        "untrusted-pool-fallback",
        "pull_request",
        {"mode": "fallback", "route": "untrusted"},
        head_repo="someone/fixture",
        fallback="pool-x86-large",
    ),
    Case(
        "public-light-push-pool-fallback-ignored",
        "push",
        {"mode": "fallback", "route": "public-light", "self-hosted": "false", "runs-on": '"ubuntu-latest"'},
        private="false",
        cls="light",
        light_input="0",
        fallback="pool-x86",
    ),
    Case(
        "public-light-push-base-label-fallback-ignored",
        "push",
        {"mode": "fallback", "route": "public-light", "self-hosted": "false", "runs-on": '"ubuntu-latest"'},
        private="false",
        cls="light",
        light_input="0",
        fallback="Linux",
    ),
    Case(
        "public-light-group-x64-fallback",
        "merge_group",
        {"mode": "fallback", "route": "public-light", "self-hosted": "false", "runs-on": '"ubuntu-latest"'},
        private="false",
        cls="light",
        light_input="0",
        fallback="x64",
        answer=SAME_REPO,
        queries=0,
    ),
    # A share beyond Decimal's exponent limit clamps, and it never stops POOL_OFF from giving the fallback.
    Case(
        "off-share-huge-exponent",
        "push",
        {"mode": "fallback", "route": "off"},
        off="true",
        share_input="1e10000000000000000000",
        warns="outside 0..100",
    ),
    Case(
        "public-heavy-unicode-digit",
        "push",
        {"mode": "pool" if BUCKET < 50 else "fallback", "route": "public-heavy", "share": "50"},
        private="false",
        share_input="\uff10e10000000000000000000",
        warns="not a number",
    ),
    Case(
        "public-heavy-huge-exponent",
        "push",
        {"mode": "pool", "route": "public-heavy", "share": "100"},
        private="false",
        share_input="1e10000000000000000000",
        warns="outside 0..100",
    ),
    Case(
        "share-decimal",
        "push",
        {"mode": "fallback", "route": "public-heavy", "share": "0.5"},
        private="false",
        share_input=".5",
    ),
    Case(
        "force-light", "push", {"mode": "pool", "route": "force", "pool-json": LIGHT}, private="false", cls="light", force="true"
    ),
    Case("off-beats-private", "push", {"mode": "fallback", "route": "off"}, off="true", private="true", share_input="100"),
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
        "CIWF_CLASS": case.cls,
        "CIWF_OWNER_TYPE": case.owner,
        "CIWF_PRIVATE": case.private,
        "CIWF_RUN_ID": RUN_ID,
        "CIWF_RUN_ATTEMPT": "1",
        "CIWF_JOB_KEY": case.job_key,
        "CIWF_POOL_SHARE_INPUT": case.share_input,
        "CIWF_POOL_SHARE_VAR": case.share_var,
        "CIWF_POOL_SHARE_LIGHT_INPUT": case.light_input,
        "CIWF_POOL_SHARE_LIGHT_VAR": case.light_var,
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
    warnings = [line for line in proc.stdout.splitlines() if line.startswith("::warning::")]
    if bool(case.warns) != bool(warnings) or any(case.warns not in w for w in warnings):
        errs.append(f"warnings {warnings!r}, expected one with {case.warns!r}")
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
