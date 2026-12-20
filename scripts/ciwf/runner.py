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
- `force`: the caller's POOL_FORCE variable is 'true', or it is 'overflow' and the pool is not
  full. The output is the pool labels, with no API call and no idle check.
- `select`: ask the pinned selector for an idle runner.

POOL_STATE is the capacity the pool hosts publish (docs/select-runner.md, "POOL_STATE"). A trusted
run that is not forced and not switched off reads it: a full class takes the fallback with no idle
check and no queue read. A missing, unparseable, stale or unknown-version value is ignored, and
the idle check decides as before. POOL_FORCE=true ignores the state, and POOL_OFF beats everything.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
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
STATE_VERSION = 1
STATE_MAX_AGE = 600  # seconds: a `ts` older than 10 minutes is stale
STATE_FUTURE = 60  # seconds of clock skew tolerated between the publisher and this runner


def check_class(cls: str) -> str:
    if cls not in CLASSES:
        raise CiwfError(f"class must be one of {', '.join(CLASSES)}, not '{cls}'")
    return cls


def pool_list(cls: str) -> list[str]:
    return [*POOL_BASE, CLASSES[check_class(cls)]]


def pool_labels(cls: str) -> str:
    return ", ".join(pool_list(cls))


def is_pool_label(label: str) -> bool:
    """Whether a runs-on label names a pool runner: `self-hosted`, the pool's `linux` and `x64`
    labels, or a `pool-x86*` label. Each of them matches a pool runner, and Actions matches labels
    without case."""
    low = label.strip().lower()
    return low in ("self-hosted", "linux", "x64") or low.startswith("pool-x86")


def fallback_label(
    *, cls: str, override: str, blacksmith: bool, owner_type: str, run_number: int, pool_off: bool = False
) -> tuple[str, str]:
    """Return (label, why). With `pool_off` (a run that takes the fallback), an override that names a pool runner is ignored and the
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


def decide(
    *,
    untrusted_why: str | None,
    group: tuple[bool, str] | None,
    force: str,
    off: str = "",
    state: tuple[str, str] = ("ignored", ""),
) -> tuple[str, str]:
    """(mode, why): fallback, force or select. POOL_OFF comes first and beats POOL_FORCE. Then trust
    comes, so POOL_FORCE never sends an untrusted run or merge group to the pool. Then POOL_FORCE=true
    ignores `state`. POOL_FORCE=overflow sends the run to the pool unless `state` is full. Otherwise a
    full `state` takes the fallback, and anything else is left to the idle check."""
    if is_on(off):
        return "fallback", OFF_WHY
    if untrusted_why:
        return "fallback", f"{untrusted_why} never uses the pool"
    if group is not None and not group[0]:
        return "fallback", f"merge group: {group[1]}"
    if is_on(force):
        return "force", "POOL_FORCE is 'true': the pool labels, with no idle check"
    if state[0] == "full":
        return "fallback", state[1]
    if is_overflow(force):
        return "force", f"POOL_FORCE is 'overflow': the pool labels, with no idle check{state_note(state, idle_check=False)}"
    return "select", (group[1] if group else "trusted run") + state_note(state)


def is_overflow(value: str) -> bool:
    return value.lower() == "overflow"


def _number(value: Any) -> float | None:
    """A finite JSON number, else None. A bool is not a number here, and NaN never compares fresh."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _reject_constant(name: str) -> Any:
    raise ValueError(f"nonstandard JSON constant {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number out of range: {text[:20]}")
    return value


def pool_state(raw: str, cls: str, now: float) -> tuple[str, str]:
    """Read the published POOL_STATE (see `_pool_state`). Any input that makes the parser raise,
    such as a huge number or deep nesting, is an ignored value: it never fails the step."""
    try:
        return _pool_state(raw, cls, now)
    except (ValueError, OverflowError, RecursionError, TypeError):
        return "ignored", "POOL_STATE could not be read"


def _pool_state(raw: str, cls: str, now: float) -> tuple[str, str]:
    """Read the published POOL_STATE for one class: (status, why).

    `status` is `full` when the class is full, `open` when it is not, and `ignored` when the
    variable cannot be used. `why` is the step-summary text: `pool full since <since>, flaps <n>`
    for full, and the reason for ignored (empty when the variable is not set).

    Ignored: not set, not JSON, not an object, a `v` other than 1, a missing or non-numeric `ts`,
    a `ts` more than STATE_MAX_AGE seconds old or more than STATE_FUTURE seconds ahead of `now`
    (a clock that far off cannot be trusted), no entry for the class, or an entry that is malformed
    (its `state` is neither `open` nor `full`). A malformed entry ignores the whole variable, so a
    bad write never turns into a full pool.

    Heavy reads the `heavy` key. Light reads `light` and every `light_<host>` key; it is full only
    when every present key is full, since a free host can still take the job."""
    text = raw.strip()
    if not text or text == "none":  # `none` is the self-test's way to ignore the caller's variable
        return "ignored", ""
    try:
        # NaN, Infinity and -Infinity are not JSON; the standard parser accepts them unless told not to.
        data = json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return "ignored", "POOL_STATE is not valid JSON"
    if not isinstance(data, dict):
        return "ignored", "POOL_STATE is not a JSON object"
    version = data.get("v")
    if type(version) is not int or version != STATE_VERSION:
        return "ignored", f"POOL_STATE has an unknown version ({json.dumps(version)[:20]})"
    ts = _number(data.get("ts"))
    if ts is None:
        return "ignored", "POOL_STATE has no numeric ts"
    age = now - ts
    if age > STATE_MAX_AGE:
        return "ignored", f"POOL_STATE is stale ({int(age)} s old)"
    if age < -STATE_FUTURE:
        return "ignored", f"POOL_STATE ts is {int(-age)} s in the future"
    names = ["heavy"] if cls == "heavy" else sorted(k for k in data if k == "light" or k.startswith("light_"))
    present = [data[name] for name in names if name in data]
    if not present:
        return "ignored", f"POOL_STATE has no {cls} entry"
    entries = [e for e in present if isinstance(e, dict) and e.get("state") in ("open", "full")]
    if len(entries) != len(present):
        return "ignored", f"POOL_STATE has a malformed {cls} entry"
    if any(e["state"] == "open" for e in entries):
        return "open", ""
    since = [n for e in entries if (n := _number(e.get("since"))) is not None]
    flaps = [n for e in entries if (n := _number(e.get("flaps"))) is not None]
    return "full", f"pool full since {int(max(since)) if since else 'unknown'}, flaps {int(max(flaps)) if flaps else 'unknown'}"


def state_note(state: tuple[str, str], *, idle_check: bool = True) -> str:
    """What the reason says about a state that did not decide: nothing when the variable is unset.
    `idle_check` adds that the idle check decides, which holds in `select` mode only."""
    status, why = state
    if status == "open":
        return "; pool open (POOL_STATE)"
    if status == "ignored" and why:
        return f"; {why}" + (", so the idle check decides" if idle_check else "")
    return ""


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
    force = os.environ.get("CIWF_POOL_FORCE", "")
    check_class(cls)
    # POOL_OFF and POOL_FORCE=true make the state irrelevant, so a hostile value cannot break them.
    state: tuple[str, str] = ("ignored", "")
    if not is_on(off) and not is_on(force):
        state = pool_state(os.environ.get("CIWF_POOL_STATE", ""), cls, time.time())
    pool_full = state[0] == "full"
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
    # POOL_OFF and a full pool skip the queue read: the fallback is certain, so it needs no API call.
    if event == "merge_group" and not untrusted_why and not is_on(off) and not pool_full:
        api = Api(gha.env("GH_TOKEN"), repository, base=gha.env("GITHUB_API_URL") or API, tries=2, delay=5.0)
        group = merge_group_trust(
            api.graphql,
            repository=repository,
            base_ref=gha.env("CIWF_MG_BASE_REF"),
            head_ref=gha.env("CIWF_MG_HEAD_REF"),
            head_sha=gha.env("CIWF_MG_HEAD_SHA"),
        )
    mode, mode_why = decide(untrusted_why=untrusted_why, group=group, force=force, off=off, state=state)
    # A run that takes the fallback never takes a pool runner: a `fallback` input that names one is ignored.
    label, why = fallback_label(
        cls=cls,
        override=gha.env("CIWF_FALLBACK", ""),
        blacksmith=blacksmith == "true",
        owner_type=gha.env("CIWF_OWNER_TYPE", ""),
        run_number=run_number,
        pool_off=mode == "fallback",
    )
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
    if mode == "fallback" and pool_full and mode_why == state[1]:
        gha.write_summary(f"select-runner: {mode_why}: the fallback {label} ({why}); routing is best-effort.")
    if mode == "fallback":
        gha.annotate("notice", f"select-runner: the fallback, because {mode_why}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
