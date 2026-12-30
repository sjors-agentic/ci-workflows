"""Release preflight: run the workflows a release tag starts, in their dry-run mode, on the release PR's
head, and fail unless every run succeeds (docs/release-preflight.md).

Each workflow is dispatched on the head branch with `return_run_details`, so the run is the one the
dispatch returns, never one found by a search. A run on another commit than the expected head fails:
the branch moved, and the newer head's own preflight checks it.

    python -m ciwf.preflight
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

WORKFLOW_FILE = re.compile(r"[A-Za-z0-9._-]+\.ya?ml")
MANIFEST = ".release-please-manifest.json"


@dataclass
class Run:
    workflow: str
    run_id: int = 0
    url: str = ""
    conclusion: str = ""  # success, failure, startup_failure, cancelled, timed_out, ... ; "" while not done
    problem: str = ""  # why the run failed before it could conclude


def parse_workflows(text: str) -> list[tuple[str, dict[str, str]]]:
    """`[{"workflow": "publish.yml", "inputs": {"dry-run": true}}]` -> [(file, {name: string value})]."""
    try:
        data = json.loads(text or "")
    except ValueError as exc:
        raise CiwfError(f"workflows is not JSON: {exc}") from None
    if not isinstance(data, list) or not data:
        raise CiwfError("workflows must be a non-empty JSON array")
    out = []
    for item in data:
        if not isinstance(item, dict) or set(item) - {"workflow", "inputs"}:
            raise CiwfError(f"each workflows entry is an object with `workflow` and `inputs`, not {json.dumps(item)}")
        name = item.get("workflow")
        if not isinstance(name, str) or not WORKFLOW_FILE.fullmatch(name):
            raise CiwfError(f"workflow must be a file name in .github/workflows, not {json.dumps(name)}")
        inputs = item.get("inputs") or {}
        if not isinstance(inputs, dict):
            raise CiwfError(f"{name}: inputs must be an object")
        values = {}
        for key, value in inputs.items():
            if isinstance(value, bool):
                values[key] = "true" if value else "false"
            elif isinstance(value, (str, int, float)):
                values[key] = str(value)
            else:
                raise CiwfError(f"{name}: input {key} must be a string, number or boolean")
        out.append((name, values))
    return out


def release_tag(api: Api, sha: str, tag: str, tag_format: str, package: str) -> str:
    """The tag the release PR creates: `tag`, else `tag_format` with the version of `package` in the
    release-please manifest at `sha`."""
    if tag:
        return tag
    if "{version}" not in tag_format:
        raise CiwfError(f"tag-format must contain {{version}}, not '{tag_format}'")
    try:
        manifest = json.loads(api.raw(f"/repos/{{repo}}/contents/{MANIFEST}", {"ref": sha}))
    except ApiError as exc:
        raise CiwfError(f"cannot read {MANIFEST} at {sha}: {exc}; pass tag instead") from None
    except ValueError as exc:
        raise CiwfError(f"{MANIFEST} at {sha} is not JSON: {exc}") from None
    version = manifest.get(package) if isinstance(manifest, dict) else None
    if not isinstance(version, str) or not version:
        raise CiwfError(f"{MANIFEST} at {sha} has no version for package '{package}'")
    return tag_format.replace("{version}", version)


def start(api: Api, workflow: str, ref: str, sha: str, inputs: dict[str, str]) -> Run:
    """Dispatch one workflow on `ref` and check that its run tests `sha`."""
    run = Run(workflow)
    body = {"ref": ref, "inputs": inputs, "return_run_details": True}
    try:
        out = api.send("POST", f"/repos/{{repo}}/actions/workflows/{workflow}/dispatches", body)
    except ApiError as exc:
        run.problem = f"the dispatch failed: {exc}"
        return run
    run_id = (out or {}).get("workflow_run_id") if isinstance(out, dict) else None
    if not isinstance(run_id, int):
        run.problem = "the dispatch returned no workflow_run_id"
        return run
    run.run_id = run_id
    run.url = str(out.get("html_url") or "")
    head = api.get(f"/repos/{{repo}}/actions/runs/{run_id}").get("head_sha", "")
    if head != sha:
        run.problem = f"the run tests {head}, not the head {sha}: the branch moved, so the newer head's preflight checks it"
        try:
            api.send("POST", f"/repos/{{repo}}/actions/runs/{run_id}/cancel")
        except ApiError as exc:
            gha.annotate("warning", f"{workflow}: cannot cancel run {run_id}: {exc}")
    return run


def wait(
    api: Api, runs: list[Run], deadline: float, poll: float, sleep: Callable[[float], None], clock: Callable[[], float]
) -> None:
    """Poll each started run until it completes or the deadline passes; set its conclusion."""
    pending = [r for r in runs if r.run_id and not r.problem]
    while pending:
        for run in list(pending):
            data = api.get(f"/repos/{{repo}}/actions/runs/{run.run_id}")
            run.url = data.get("html_url") or run.url
            if data.get("status") == "completed":
                run.conclusion = data.get("conclusion") or "unknown"
                pending.remove(run)
        if not pending:
            return
        if clock() >= deadline:
            for run in pending:
                run.problem = "the run did not finish before the preflight's timeout"
            return
        sleep(poll)


def summary(runs: list[Run], ref: str, sha: str, tag: str) -> str:
    lines = [
        f"### Release preflight: {tag} on {ref} ({sha[:12]})",
        "",
        "| Workflow | Run | Result |",
        "|---|---|---|",
    ]
    for run in runs:
        link = f"[{run.run_id}]({run.url})" if run.url else (str(run.run_id) if run.run_id else "none")
        lines.append(f"| `{run.workflow}` | {link} | {run.problem or run.conclusion} |")
    return "\n".join(lines)


def main(
    *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic, api: Api | None = None
) -> int:
    ref, sha = gha.env("CIWF_REF"), gha.env("CIWF_SHA")
    repo = gha.env("GITHUB_REPOSITORY")
    if gha.env("CIWF_REF_TYPE") != "branch" or not ref:
        raise CiwfError(f"the preflight runs on a branch, not the {gha.env('CIWF_REF_TYPE') or 'unknown'} ref '{ref}'")
    head_repo = gha.env("CIWF_HEAD_REPO")
    if head_repo and head_repo != repo:
        raise CiwfError(f"the head is in {head_repo}, not {repo}: a fork's branch cannot be dispatched")
    workflows = parse_workflows(gha.env_raw("CIWF_WORKFLOWS"))
    try:
        timeout = float(gha.env("CIWF_TIMEOUT_MINUTES", "180"))
    except ValueError as exc:
        raise CiwfError("timeout-minutes must be a number") from exc
    api = api or Api(gha.env("GH_TOKEN"), repo)
    # Five minutes of the job's timeout are left to report the result.
    deadline = clock() + max(timeout - 5, 1) * 60
    tag = release_tag(api, sha, gha.env("CIWF_TAG"), gha.env("CIWF_TAG_FORMAT") or "v{version}", gha.env("CIWF_PACKAGE") or ".")
    print(f"preflight: {tag} on {ref} at {sha}")
    runs = []
    for workflow, inputs in workflows:
        values = {k: v.replace("{tag}", tag) for k, v in inputs.items()}
        run = start(api, workflow, ref, sha, values)
        print(f"{workflow} {json.dumps(values)}: {run.url or run.problem}", flush=True)
        runs.append(run)
    wait(api, runs, deadline, float(gha.env("CIWF_POLL_SECONDS", "30")), sleep, clock)
    gha.write_summary(summary(runs, ref, sha, tag))
    failed = [r for r in runs if r.problem or r.conclusion != "success"]
    for run in runs:
        level = "error" if run in failed else "notice"
        gha.annotate(level, f"{run.workflow}: {run.problem or run.conclusion} {run.url}".rstrip())
    gha.write_outputs({"verdict": "fail" if failed else "pass", "tag": tag})
    return 1 if failed else 0


if __name__ == "__main__":
    gha.run_main(main)
