"""Self-test of select-runner.yml's trust, POOL_STATE, POOL_FORCE and POOL_OFF decision, end to end through `ciwf.runner`.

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
  fallback, in both modes;
- a fresh POOL_STATE that says the class is full gives the fallback with no idle check and no
  queue read, and the step summary says `pool full since <since>, flaps <n>`. A missing, invalid,
  stale, unknown-version or open state leaves the idle check to decide. Light is full only when
  every host key is full. POOL_FORCE=true ignores the state, POOL_FORCE=overflow gives the pool
  unless the state is full, and POOL_OFF and trust beat both.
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
import time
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


def ps(age: int = 0, **classes: str) -> str:
    """A POOL_STATE value with `ts` at `age` seconds before the case runs: `ps(heavy="full")`."""
    body: dict = {"v": 1, "ts": "@ts@"}
    for key, status in classes.items():
        body[key] = {"state": status, "free": 0 if status == "full" else 2, "since": 1797749800, "flaps": 3}
    return json.dumps(body).replace('"@ts@"', "@ts@") + f"@{age}"


FULL_WHY = "pool full since 1797749800, flaps 3"


def state_value(spec: str) -> str:
    """Resolve ps()'s `@ts@` against the clock; any other value passes through as it is."""
    body, sep, age = spec.rpartition("@")
    if not sep or "@ts@" not in body or not age.lstrip("-").isdigit():
        return spec
    return body.replace("@ts@", str(int(time.time()) - int(age)))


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
    state: str = ""  # the POOL_STATE value: ps(...), or a raw string
    cls: str = "heavy"  # the job class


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
    # POOL_STATE. A full class goes to the fallback with no idle check and no queue read.
    Case(
        "state-full-heavy",
        "push",
        {"mode": "fallback"},
        state=ps(heavy="full"),
        reason=FULL_WHY,
        summary=FULL_WHY,
    ),
    Case("state-full-pr", "pull_request", {"mode": "fallback"}, state=ps(heavy="full"), head_repo=OWNER_REPO, reason=FULL_WHY),
    Case("state-full-near-stale", "push", {"mode": "fallback"}, state=ps(590, heavy="full"), reason=FULL_WHY),
    Case("state-full-slight-future", "push", {"mode": "fallback"}, state=ps(-30, heavy="full"), reason=FULL_WHY),
    Case("state-full-light", "push", {"mode": "fallback"}, state=ps(light="full"), cls="light", reason=FULL_WHY),
    Case(
        "state-full-light-hosts",
        "push",
        {"mode": "fallback"},
        state=ps(light_desktop="full", light_ci="full"),
        cls="light",
        reason=FULL_WHY,
    ),
    Case("state-mixed-light-hosts", "push", {"mode": "select"}, state=ps(light_desktop="full", light_ci="open"), cls="light"),
    Case("state-open-light-host-only", "push", {"mode": "select"}, state=ps(light_ci="open"), cls="light"),
    Case("state-light-full-heavy-open", "push", {"mode": "select"}, state=ps(heavy="open", light="full")),
    Case("state-heavy-full-light-job", "push", {"mode": "select"}, state=ps(heavy="full"), cls="light"),
    Case("state-open", "push", {"mode": "select"}, state=ps(heavy="open"), reason="pool open (POOL_STATE)"),
    # Ignored: today's behaviour, the idle check.
    Case("state-stale", "push", {"mode": "select"}, state=ps(601, heavy="full"), reason="POOL_STATE is stale"),
    Case("state-future", "push", {"mode": "select"}, state=ps(-120, heavy="full"), reason="in the future"),
    Case("state-bad-json", "push", {"mode": "select"}, state="{", reason="not valid JSON"),
    Case("state-not-an-object", "push", {"mode": "select"}, state="[]", reason="not a JSON object"),
    Case(
        "state-unknown-version",
        "push",
        {"mode": "select"},
        state=ps(heavy="full").replace('"v": 1', '"v": 2'),
        reason="unknown version",
    ),
    Case("state-bad-entry", "push", {"mode": "select"}, state=ps(heavy="shut"), reason="malformed heavy entry"),
    Case("state-unset", "push", {"mode": "select"}),
    # A hostile value is ignored, never fatal, and never reaches POOL_OFF or POOL_FORCE=true.
    Case(
        "state-nan",
        "push",
        {"mode": "select"},
        state=f'{{"v":1,"ts":{int(time.time())},"heavy":{{"state":"full","free":NaN}}}}',
        reason="not valid JSON",
    ),
    Case(
        "state-huge-ts",
        "push",
        {"mode": "select"},
        state='{"v":1,"ts":' + "9" * 400 + ',"heavy":{"state":"full"}}',
        reason="could not be read",
    ),
    Case("state-deep", "push", {"mode": "select"}, state="[" * 100_000, reason="not valid JSON"),
    Case("state-huge-off", "push", {"mode": "fallback"}, off="true", state="[" * 100_000, reason="pool off (POOL_OFF)"),
    Case("state-huge-force", "push", {"mode": "force", "pool-json": HEAVY}, force="true", state='{"v":1,"ts":' + "9" * 400 + "}"),
    Case(
        "state-huge-overflow",
        "push",
        {"mode": "force", "pool-json": HEAVY},
        force="overflow",
        state='{"v":1,"ts":' + "9" * 400 + "}",
    ),
    # A run that takes the fallback never keeps a pool label from the `fallback` input.
    Case("state-full-linux-fallback", "push", {"mode": "fallback"}, fallback="linux", state=ps(heavy="full")),
    Case(
        "state-full-group-x64-fallback",
        "merge_group",
        {"mode": "fallback"},
        fallback="x64",
        state=ps(heavy="full"),
        answer=SAME_REPO,
        queries=0,
    ),
    Case("fork-pool-fallback", "pull_request", {"mode": "fallback"}, fallback="pool-x86", head_repo="someone/fixture"),
    Case(
        "fork-overflow-self-hosted",
        "pull_request",
        {"mode": "fallback"},
        force="overflow",
        fallback="self-hosted",
        head_repo="someone/fixture",
    ),
    Case(
        "dependabot-linux-fallback",
        "pull_request",
        {"mode": "fallback"},
        actor="dependabot[bot]",
        fallback="linux",
        head_repo=OWNER_REPO,
    ),
    Case("group-fork-pool-fallback", "merge_group", {"mode": "fallback"}, fallback="pool-x86-large", answer=FORK_AHEAD),
    # POOL_FORCE: true ignores the state; overflow is the pool unless full.
    Case("state-full-force-true", "push", {"mode": "force", "pool-json": HEAVY}, force="true", state=ps(heavy="full")),
    Case("state-overflow-open", "push", {"mode": "force", "pool-json": HEAVY}, force="overflow", state=ps(heavy="open")),
    Case("state-overflow-unset", "push", {"mode": "force", "pool-json": HEAVY}, force="overflow"),
    Case("state-overflow-stale", "push", {"mode": "force", "pool-json": HEAVY}, force="overflow", state=ps(900, heavy="full")),
    Case("state-overflow-mixed-case", "push", {"mode": "force", "pool-json": HEAVY}, force="OverFlow", state=ps(heavy="open")),
    Case(
        "state-overflow-full",
        "push",
        {"mode": "fallback"},
        force="overflow",
        state=ps(heavy="full"),
        reason=FULL_WHY,
        summary=FULL_WHY,
    ),
    # POOL_OFF beats the state, with or without a force.
    Case(
        "state-off-beats-open",
        "push",
        {"mode": "fallback"},
        off="true",
        force="overflow",
        state=ps(heavy="open"),
        reason="pool off (POOL_OFF)",
    ),
    Case(
        "state-off-beats-force",
        "push",
        {"mode": "fallback"},
        off="true",
        force="true",
        state=ps(heavy="full"),
        reason="pool off (POOL_OFF)",
    ),
    # Trust comes before the state: an untrusted run says why, whatever the state is.
    Case(
        "state-full-dependabot",
        "pull_request",
        {"mode": "fallback"},
        actor="dependabot[bot]",
        head_repo=OWNER_REPO,
        state=ps(heavy="full"),
        reason="Dependabot",
    ),
    Case(
        "state-open-fork-overflow",
        "pull_request",
        {"mode": "fallback"},
        force="overflow",
        state=ps(heavy="open"),
        reason="another repository",
    ),
    # A pool label as the `fallback` input must not send a full pool's job to the pool.
    Case("state-full-pool-fallback", "push", {"mode": "fallback"}, fallback="pool-x86", state=ps(heavy="full"), reason=FULL_WHY),
    Case(
        "state-full-pool-fallback-blacksmith",
        "push",
        {"mode": "fallback"},
        fallback="pool-x86-large",
        state=ps(heavy="full"),
        env={"CIWF_BLACKSMITH": "true", "CIWF_OWNER_TYPE": "Organization", "CIWF_RUN_NUMBER": "3"},
        want_fallback="blacksmith-4vcpu-ubuntu-2404",
    ),
    Case(
        "state-open-pool-fallback-kept",
        "push",
        {"mode": "select"},
        fallback="pool-x86",
        state=ps(heavy="open"),
        want_fallback="pool-x86",
    ),
    Case(
        "state-full-hosted-fallback-wins",
        "push",
        {"mode": "fallback"},
        fallback="ubuntu-24.04",
        state=ps(heavy="full"),
        want_fallback="ubuntu-24.04",
    ),
    # A full pool makes no merge queue query; an open one reads the queue as before.
    Case(
        "state-full-group",
        "merge_group",
        {"mode": "fallback"},
        state=ps(heavy="full"),
        answer=SAME_REPO,
        reason=FULL_WHY,
        queries=0,
    ),
    Case(
        "state-full-group-overflow",
        "merge_group",
        {"mode": "fallback"},
        force="overflow",
        state=ps(heavy="full"),
        answer=SAME_REPO,
        reason=FULL_WHY,
        queries=0,
    ),
    Case(
        "state-full-group-force",
        "merge_group",
        {"mode": "force", "pool-json": HEAVY},
        force="true",
        state=ps(heavy="full"),
        answer=SAME_REPO,
        queries=1,
    ),
    Case(
        "state-open-group",
        "merge_group",
        {"mode": "select"},
        state=ps(heavy="open"),
        answer=SAME_REPO,
        reason="#5, #7",
        queries=1,
    ),
    Case(
        "state-open-group-overflow",
        "merge_group",
        {"mode": "force", "pool-json": HEAVY},
        force="overflow",
        state=ps(heavy="open"),
        answer=SAME_REPO,
        queries=1,
    ),
    Case(
        "state-open-group-fork-overflow",
        "merge_group",
        {"mode": "fallback"},
        force="overflow",
        state=ps(heavy="open"),
        answer=FORK_AHEAD,
        reason="PR #5 in the group",
    ),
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
        "CIWF_BLACKSMITH": "false",
        "CIWF_FALLBACK": case.fallback,
        "CIWF_RUN_NUMBER": "3",
        "CIWF_POOL_FORCE": case.force,
        "CIWF_POOL_OFF": case.off,
        "CIWF_POOL_STATE": state_value(case.state),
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
