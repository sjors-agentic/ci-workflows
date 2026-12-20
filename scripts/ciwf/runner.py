"""select-runner.yml: the pool labels for a job class, the fallback, and whether the run may use the pool.

One call selects one class. `light` maps to the pool-x86 runners (2 CPU / 4 GB) and `heavy` to
pool-x86-large (4 CPU / 6 GB). A non-empty `fallback` input wins, except that POOL_OFF ignores one
that names a pool runner, because the kill switch must never send a job to the pool. Otherwise the
fallback is Blacksmith only when the caller enabled it, the repository belongs to an organization (Blacksmith
works only for org-owned repositories) and the run number is odd, so hosted and Blacksmith minutes
are spent about evenly; in every other case it is ubuntu-latest.

The mode says what the workflow does next:

- `fallback`: the run may not use the pool. The caller's POOL_OFF variable is 'true' (the kill
  switch: no API call, no queue read and no idle check; it wins over POOL_FORCE). Dependabot,
  `pull_request_target` and a pull request event whose head is not this repository never use the
  pool. A merge group may use the pool only when its own PR and every PR queued ahead of it come
  from this repository; any error reading the queue counts as a fork.
- `force`: the caller's POOL_FORCE variable is 'true'. The output is the pool labels, with no API
  call and no idle check.
- `select`: ask the pinned selector for an idle runner.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import API, Api

CLASSES = {"light": "pool-x86", "heavy": "pool-x86-large"}
BLACKSMITH = {"light": "blacksmith-2vcpu-ubuntu-2404", "heavy": "blacksmith-4vcpu-ubuntu-2404"}
HOSTED = "ubuntu-latest"
POOL_BASE = ["self-hosted", "linux", "x64"]

QUEUE_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) {
      entries(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          position
          headCommit { oid }
          pullRequest { number isCrossRepository }
        }
      }
    }
  }
}
"""
QUEUE_REF = re.compile(r"gh-readonly-queue/(?P<base>.+)/pr-(?P<number>\d+)-[0-9a-f]{40}")
SHA = re.compile(r"[0-9a-f]{40}")
OFF_WHY = "pool off (POOL_OFF)"


def check_class(cls: str) -> str:
    if cls not in CLASSES:
        raise CiwfError(f"class must be one of {', '.join(CLASSES)}, not '{cls}'")
    return cls


def pool_list(cls: str) -> list[str]:
    return [*POOL_BASE, CLASSES[check_class(cls)]]


def pool_labels(cls: str) -> str:
    return ", ".join(pool_list(cls))


def is_pool_label(label: str) -> bool:
    """Whether a runs-on label names a pool runner: `self-hosted` or a `pool-x86*` label. Actions
    matches labels without case."""
    low = label.strip().lower()
    return low == "self-hosted" or low.startswith("pool-x86")


def fallback_label(
    *, cls: str, override: str, blacksmith: bool, owner_type: str, run_number: int, pool_off: bool = False
) -> tuple[str, str]:
    """Return (label, why). With `pool_off`, an override that names a pool runner is ignored and the
    label is computed as if the input were empty; a hosted override still wins."""
    check_class(cls)
    skipped = bool(override.strip()) and pool_off and is_pool_label(override)
    if override.strip() and not skipped:
        return override.strip(), "fallback input"
    label, why = _computed_fallback(cls=cls, blacksmith=blacksmith, owner_type=owner_type, run_number=run_number)
    return label, f"{why}; the fallback input '{override.strip()}' names a pool runner" if skipped else why


def _computed_fallback(*, cls: str, blacksmith: bool, owner_type: str, run_number: int) -> tuple[str, str]:
    if not blacksmith:
        return HOSTED, "blacksmith disabled"
    if owner_type != "Organization":
        return HOSTED, f"blacksmith needs an organization owner, not '{owner_type or 'unknown'}'"
    if run_number % 2 == 0:
        return HOSTED, "even run number"
    return BLACKSMITH[cls], "odd run number"


def untrusted(*, event: str, actor: str, head_repo: str, repository: str, ref: str = "", default_branch: str = "") -> str | None:
    """Why this run may never use the pool, or None. Every pull_request* event needs a head in this
    repository; a missing head (an empty payload or a deleted fork) counts as another repository.
    A merge queue branch can hold fork code, so only a merge_group run there gets the queue check;
    any other event on it (a push) is untrusted. A maintainer can dispatch a run on any branch, and
    that branch can hold changes staged from a fork, so a workflow_dispatch run may use the pool only
    on the default branch; an unknown default branch counts as another branch."""
    if actor == "dependabot[bot]":
        return "a Dependabot run"
    if event == "pull_request_target":
        return "a pull_request_target run"
    if event != "merge_group" and ref.removeprefix("refs/heads/").startswith("gh-readonly-queue/"):
        return f"a {event or 'unknown'} run on a merge queue branch"
    if event.startswith("pull_request") and (not head_repo or head_repo != repository):
        return "a pull request from another repository"
    if event == "workflow_dispatch" and (not default_branch or ref != f"refs/heads/{default_branch}"):
        return "a workflow_dispatch run on a branch other than the default branch"
    return None


def group_trust(entries: Any, *, number: int, head_sha: str) -> tuple[bool, str]:
    """Whether the merge group of PR `number` at `head_sha` holds only PRs from this repository.

    `entries` is the mergeQueue.entries object of QUEUE_QUERY. The group is this PR's entry and
    every entry ahead of it. A second page, a missing or duplicate entry, an entry without a
    position, a gap in positions 1 to this entry's, or a cross-repository PR answers False."""
    if not isinstance(entries, dict) or entries.get("pageInfo", {}).get("hasNextPage") is not False:
        return False, "the merge queue has more entries than one page"
    nodes = entries.get("nodes")
    if not isinstance(nodes, list):
        return False, "the merge queue answer has no entries"
    mine = [n for n in nodes if n["pullRequest"]["number"] == number and n["headCommit"]["oid"] == head_sha]
    if len(mine) != 1:
        return False, f"found {len(mine)} queue entries for PR #{number} at {head_sha}"
    if any(type(n["position"]) is not int for n in nodes):
        return False, "a queue entry has no position"
    group = sorted((n for n in nodes if n["position"] <= mine[0]["position"]), key=lambda n: n["position"])
    if [n["position"] for n in group] != list(range(1, mine[0]["position"] + 1)):
        return False, f"the queue entries ahead of PR #{number} are not positions 1 to {mine[0]['position']}"
    for node in group:
        pull = node["pullRequest"]
        if pull["isCrossRepository"] is not False:
            return False, f"PR #{pull['number']} in the group is not from this repository"
    numbers = ", ".join(f"#{n['pullRequest']['number']}" for n in group)
    return True, f"every PR in the merge group is from this repository: {numbers}"


def merge_group_trust(
    graphql: Callable[[str, dict[str, Any]], Any], *, repository: str, base_ref: str, head_ref: str, head_sha: str
) -> tuple[bool, str]:
    """Read the queue and judge the group. Fails closed: any error answers False."""
    base = base_ref.removeprefix("refs/heads/")
    found = QUEUE_REF.fullmatch(head_ref.removeprefix("refs/heads/"))
    if not found or found["base"] != base or not SHA.fullmatch(head_sha):
        return False, f"unexpected merge queue ref '{head_ref}'"
    owner, _, name = repository.partition("/")
    try:
        data = graphql(QUEUE_QUERY, {"owner": owner, "name": name, "branch": base})
        entries = data["repository"]["mergeQueue"]["entries"]
        return group_trust(entries, number=int(found["number"]), head_sha=head_sha)
    except Exception as exc:  # noqa: BLE001 - fail closed: any surprise keeps the fallback
        return False, f"the merge queue check failed ({type(exc).__name__})"


def is_on(value: str) -> bool:
    """Actions compares strings without case but with whitespace, so a caller-side
    `vars.POOL_FORCE == 'true'` agrees."""
    return value.lower() == "true"


def decide(*, untrusted_why: str | None, group: tuple[bool, str] | None, force: str, off: str = "") -> tuple[str, str]:
    """(mode, why): fallback, force or select. POOL_OFF comes first and beats POOL_FORCE. Then trust
    comes, so POOL_FORCE never sends an untrusted run or merge group to the pool."""
    if is_on(off):
        return "fallback", OFF_WHY
    if untrusted_why:
        return "fallback", f"{untrusted_why} never uses the pool"
    if group is not None and not group[0]:
        return "fallback", f"merge group: {group[1]}"
    if is_on(force):
        return "force", "POOL_FORCE is 'true': the pool labels, with no idle check"
    return "select", group[1] if group else "trusted run"


def main() -> int:
    try:
        run_number = int(gha.env("CIWF_RUN_NUMBER", "0"))
    except ValueError as exc:
        raise CiwfError("run number is not an integer") from exc
    blacksmith = gha.env("CIWF_BLACKSMITH", "false")
    if blacksmith not in ("true", "false"):
        raise CiwfError(f"blacksmith must be 'true' or 'false', not '{blacksmith}'")
    cls = gha.env("CIWF_CLASS", "light") or "light"
    off = os.environ.get("CIWF_POOL_OFF", "")
    label, why = fallback_label(
        cls=cls,
        override=gha.env("CIWF_FALLBACK", ""),
        blacksmith=blacksmith == "true",
        owner_type=gha.env("CIWF_OWNER_TYPE", ""),
        run_number=run_number,
        pool_off=is_on(off),
    )
    event = gha.env("CIWF_EVENT")
    repository = gha.env("CIWF_REPOSITORY")
    untrusted_why = untrusted(
        event=event,
        actor=gha.env("CIWF_ACTOR"),
        head_repo=gha.env("CIWF_HEAD_REPO"),
        repository=repository,
        # Unstripped: git allows trailing Unicode whitespace in a branch name, so a trimmed ref could
        # match the default branch it is not.
        ref=os.environ.get("CIWF_REF", ""),
        default_branch=os.environ.get("CIWF_DEFAULT_BRANCH", ""),
    )
    group = None
    # POOL_OFF skips the queue read: the fallback is certain, so it needs no API call.
    if event == "merge_group" and not untrusted_why and not is_on(off):
        api = Api(gha.env("GH_TOKEN"), repository, base=gha.env("GITHUB_API_URL") or API, tries=2, delay=5.0)
        group = merge_group_trust(
            api.graphql,
            repository=repository,
            base_ref=gha.env("CIWF_MG_BASE_REF"),
            head_ref=gha.env("CIWF_MG_HEAD_REF"),
            head_sha=gha.env("CIWF_MG_HEAD_SHA"),
        )
    mode, mode_why = decide(untrusted_why=untrusted_why, group=group, force=os.environ.get("CIWF_POOL_FORCE", ""), off=off)
    gha.write_outputs(
        {
            "labels": pool_labels(cls),
            "pool-json": json.dumps(pool_list(cls), separators=(",", ":")),
            "fallback": label,
            "fallback-json": json.dumps(label),
            "fallback-reason": why,
            "mode": mode,
            "mode-reason": mode_why,
        }
    )
    print(f"class {cls}: pool '{pool_labels(cls)}', fallback {label} ({why}); mode {mode}: {mode_why}")
    if is_on(off):
        gha.write_summary(f"select-runner: {OFF_WHY}: the fallback {label} ({why}); routing is best-effort.")
    if mode == "fallback":
        gha.annotate("notice", f"select-runner: the fallback, because {mode_why}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
