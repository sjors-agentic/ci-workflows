"""select-runner.yml: the fixed pool split, the fallback, and whether the run may use the pool.

One call routes one class of the caller's jobs with no idle check and no GitHub App. `light` maps
to the pool-x86 runners (2 CPU / 4 GB) and `heavy` to pool-x86-large (4 CPU / 6 GB). A non-empty
`fallback` input wins, except that a route that stays off the pool (POOL_OFF, an untrusted run, a
hosted split result) and a merge group ignore one that names a pool runner, because a fallback must
never send a job to the pool. Otherwise the fallback is Blacksmith only when the
caller enabled it, the repository belongs to an organization (Blacksmith works only for
organization-owned repositories) and the run number is odd, so hosted and Blacksmith minutes are
spent about evenly; in every other case it is ubuntu-latest.

The route, first match wins (`route()`):

1. `off`: the caller's POOL_OFF variable is 'true' (the kill switch; no API call). It beats all.
2. `untrusted`: Dependabot, `pull_request_target`, a pull request event whose head is not this
   repository, a push to a merge queue branch, or a workflow_dispatch run off the default branch.
3. `force`: the caller's POOL_FORCE variable is 'true': the class's own pool labels.
4. `personal`: the owner is a user account: hosted.
5. `private-org`: a private repository in an organization: pool-x86-large, for every class.
6. `public-light`: a public organization repository, class `light`: pool-x86 when
   `bucket < share`, else hosted.
7. `public-heavy`: a public organization repository, class `heavy`: pool-x86-large when
   `bucket < share`, else hosted.

`bucket` is `int(sha256(f"{run_id}:{run_attempt}:{job_key}").hexdigest()[:8], 16) % 100`, so it is
the same for every call with the same key in one run attempt, and different keys spread. `share`
is, for class `heavy`, the `pool-share` input, else the POOL_SHARE variable, else 50; for class
`light`, the `pool-share-light` input, else the POOL_SHARE_LIGHT variable, else 100. It is clamped
to 0..100.

A merge group that would take the pool reads the merge queue with the caller's GITHUB_TOKEN. It
keeps the pool only when its own PR and every PR queued ahead of it come from this repository; any
error reading the queue counts as a fork. Routes that take the fallback make no API call at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import API, Api

CLASSES = {"light": "pool-x86", "heavy": "pool-x86-large"}
BLACKSMITH = {"light": "blacksmith-2vcpu-ubuntu-2404", "heavy": "blacksmith-4vcpu-ubuntu-2404"}
HOSTED = "ubuntu-latest"
POOL_BASE = ["self-hosted", "linux", "x64"]
# The labels a fallback that must stay hosted may name: the listed GitHub-hosted images (the same list as
# e2e.yml) and Blacksmith's label shape. A free-form label such as a custom self-hosted `gpu` never passes.
HOSTED_IMAGES = frozenset(
    [
        "ubuntu-latest",
        "ubuntu-24.04",
        "ubuntu-22.04",
        "ubuntu-24.04-arm",
        "ubuntu-22.04-arm",
        "windows-latest",
        "windows-2025",
        "windows-2022",
        "windows-11-arm",
        "macos-latest",
        "macos-26",
        "macos-15",
        "macos-14",
        "macos-15-intel",
    ]
)
BLACKSMITH_LABEL = re.compile(r"^blacksmith-[0-9]+vcpu-ubuntu-(2204|2404)(-arm)?$")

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
DEFAULT_SHARE = 50.0
DEFAULT_SHARE_LIGHT = 100.0
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)


def check_class(cls: str) -> str:
    if cls not in CLASSES:
        raise CiwfError(f"class must be one of {', '.join(CLASSES)}, not '{cls}'")
    return cls


def pool_list(cls: str) -> list[str]:
    return [*POOL_BASE, CLASSES[check_class(cls)]]


def pool_labels(cls: str) -> str:
    return ", ".join(pool_list(cls))


def is_pool_label(label: str) -> bool:
    """Whether a runs-on label names a pool runner: one of the base labels (`self-hosted`, `linux`,
    `x64`) or a `pool-x86*` label. Actions matches labels without case."""
    low = label.strip().lower()
    return low in POOL_BASE or low.startswith("pool-x86")


def is_hosted_label(label: str) -> bool:
    """Whether a runs-on label is a known hosted runner: a listed GitHub-hosted image or a Blacksmith label."""
    low = label.strip().lower()
    return low in HOSTED_IMAGES or bool(BLACKSMITH_LABEL.match(low))


def fallback_label(
    *, cls: str, override: str, blacksmith: bool, owner_type: str, run_number: int, pool_off: bool = False
) -> tuple[str, str]:
    """Return (label, why). With `pool_off`, an override that is not a known hosted label (a pool label,
    or any other self-hosted label) is ignored and the label is computed as if the input were empty; a
    hosted override still wins."""
    check_class(cls)
    text = override.strip()
    skipped = bool(text) and pool_off and not is_hosted_label(text)
    if text and not skipped:
        return text, "fallback input"
    label, why = _computed_fallback(cls=cls, blacksmith=blacksmith, owner_type=owner_type, run_number=run_number)
    if not skipped:
        return label, why
    what = "names a pool runner" if is_pool_label(text) else "is not a hosted runner label"
    return label, f"{why}; the fallback input '{text}' {what}"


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


def num(value: float) -> str:
    """A share for a reason: the shortest form that round-trips ('50', '33.5', '50.00001')."""
    text = repr(value)
    return text.removesuffix(".0")


def bucket(run_id: str, run_attempt: str, job_key: str) -> int:
    """0..99, fixed for one run attempt and job key; different keys spread evenly."""
    digest = hashlib.sha256(f"{run_id}:{run_attempt}:{job_key}".encode()).hexdigest()
    return int(digest[:8], 16) % 100


def _decimal(raw: str) -> Decimal:
    """The exact value of a number that NUMBER matched. An exponent beyond Decimal's limit has no exact
    value, so it stands for the nearest bound: zero for a negative exponent or a zero mantissa, else
    1000 with the sign (far outside 0..100, so the caller clamps it)."""
    try:
        return Decimal(raw)
    except ArithmeticError:
        mantissa = re.split("[eE]", raw)[0]
        if not mantissa.strip("+-.0") or re.search(r"[eE]-", raw):
            return Decimal(0)
        return Decimal(-1000 if raw.startswith("-") else 1000)


def parse_share(
    from_input: str,
    from_var: str,
    *,
    input_name: str = "pool-share input",
    var_name: str = "POOL_SHARE",
    default: float = DEFAULT_SHARE,
) -> tuple[float, str, str | None]:
    """(share, source, warning). The input wins over the variable, which wins over `default` (50 for
    heavy jobs; the light share passes its own names and 100). The value is clamped to 0..100; one
    that is not a number gives `default` and a warning."""
    for raw, source in ((from_input, input_name), (from_var, var_name)):
        raw = raw.strip()
        if not raw:
            continue
        if not NUMBER.fullmatch(raw):
            return default, f"{source} (invalid)", f"{source} '{raw}' is not a number; using {num(default)}"
        # Decimal parses any exponent exactly, so '1e999' clamps to 100 instead of overflowing.
        value = _decimal(raw)
        clamped = min(Decimal(100), max(Decimal(0), value))
        share = float(clamped)
        return share, source, None if clamped == value else f"{source} {raw} is outside 0..100; using {num(share)}"
    return default, "default", None


@dataclass(frozen=True)
class Route:
    mode: str  # "pool" or "fallback"
    name: str  # which rule decided: off, untrusted, force, personal, private-org, public-light, public-heavy
    why: str
    pool_class: str  # the class whose pool labels a pool route uses


def route(
    *, off: str, untrusted_why: str | None, force: str, owner_type: str, private: str, cls: str, bucket: int, share: float
) -> Route:
    """The routing rules, first match wins; see the module docstring. Trust comes before POOL_FORCE,
    so POOL_FORCE never sends an untrusted run to the pool."""
    check_class(cls)
    if is_on(off):
        return Route("fallback", "off", OFF_WHY, cls)
    if untrusted_why:
        return Route("fallback", "untrusted", f"{untrusted_why} never uses the pool", cls)
    if is_on(force):
        return Route("pool", "force", "POOL_FORCE is 'true': the class's pool labels", cls)
    if owner_type != "Organization":
        return Route(
            "fallback", "personal", f"the owner is {'a user account' if owner_type == 'User' else 'not an organization'}", cls
        )
    if is_on(private):
        return Route("pool", "private-org", "a private organization repository always uses the pool", "heavy")
    name = f"public-{cls}"
    if bucket < share:
        return Route("pool", name, f"bucket {bucket} is below share {num(share)}", cls)
    return Route("fallback", name, f"bucket {bucket} is not below share {num(share)}", cls)


@dataclass(frozen=True)
class Context:
    """The run facts every routing decision reads; `from_env` fills it from the CIWF_* variables."""

    run_number: int
    blacksmith: bool
    owner_type: str
    private: str
    event: str
    actor: str
    repository: str
    head_repo: str
    ref: str
    default_branch: str
    off: str
    force: str
    run_id: str
    run_attempt: str
    workflow: str
    fallback: str
    share_input: str
    share_var: str
    share_light_input: str
    share_light_var: str
    mg_base_ref: str
    mg_head_ref: str
    mg_head_sha: str
    token: str

    @classmethod
    def from_env(cls) -> Context:
        try:
            run_number = int(gha.env("CIWF_RUN_NUMBER", "0"))
        except ValueError as exc:
            raise CiwfError("run number is not an integer") from exc
        blacksmith = gha.env("CIWF_BLACKSMITH", "false")
        if blacksmith not in ("true", "false"):
            raise CiwfError(f"blacksmith must be 'true' or 'false', not '{blacksmith}'")
        return cls(
            run_number=run_number,
            blacksmith=blacksmith == "true",
            owner_type=gha.env("CIWF_OWNER_TYPE", ""),
            private=gha.env("CIWF_PRIVATE"),
            event=gha.env("CIWF_EVENT"),
            actor=gha.env("CIWF_ACTOR"),
            repository=gha.env("CIWF_REPOSITORY"),
            head_repo=gha.env("CIWF_HEAD_REPO"),
            # Unstripped: git allows trailing Unicode whitespace in a branch name, so a trimmed ref could
            # match the default branch it is not.
            ref=os.environ.get("CIWF_REF", ""),
            default_branch=os.environ.get("CIWF_DEFAULT_BRANCH", ""),
            off=os.environ.get("CIWF_POOL_OFF", ""),
            force=os.environ.get("CIWF_POOL_FORCE", ""),
            run_id=gha.env("CIWF_RUN_ID"),
            run_attempt=gha.env("CIWF_RUN_ATTEMPT", "1"),
            workflow=gha.env("GITHUB_WORKFLOW"),
            fallback=gha.env("CIWF_FALLBACK", ""),
            share_input=os.environ.get("CIWF_POOL_SHARE_INPUT", ""),
            share_var=os.environ.get("CIWF_POOL_SHARE_VAR", ""),
            share_light_input=os.environ.get("CIWF_POOL_SHARE_LIGHT_INPUT", ""),
            share_light_var=os.environ.get("CIWF_POOL_SHARE_LIGHT_VAR", ""),
            mg_base_ref=gha.env("CIWF_MG_BASE_REF"),
            mg_head_ref=gha.env("CIWF_MG_HEAD_REF"),
            mg_head_sha=gha.env("CIWF_MG_HEAD_SHA"),
            token=gha.env("GH_TOKEN"),
        )

    def untrusted_why(self) -> str | None:
        return untrusted(
            event=self.event,
            actor=self.actor,
            head_repo=self.head_repo,
            repository=self.repository,
            ref=self.ref,
            default_branch=self.default_branch,
        )


@dataclass(frozen=True)
class Decision:
    cls: str
    job_key: str
    route: str  # which rule decided
    pooled: bool
    runs_on: str  # JSON: the pool label list, or the fallback label
    fallback: str
    fallback_why: str
    why: str
    slot: int
    share: float
    share_source: str
    pool_class: str  # the class whose pool labels a pool route uses

    @property
    def pool(self) -> list[str]:
        return pool_list(self.pool_class)

    @property
    def detail(self) -> str:
        return f"bucket {self.slot}, share {num(self.share)} ({self.share_source})"

    @property
    def reason(self) -> str:
        head = f"{self.route}: {self.why}"
        text = head if self.pooled else f"{head}: fallback ({self.fallback_why})"
        return f"{text}; {self.detail}".replace("\n", " ")


def shares(ctx: Context, cls: str) -> tuple[float, str, str | None]:
    """(share, source, warning) of one class. Only that class's value counts, so a bad value for the other class raises no warning."""
    if cls == "light":
        return parse_share(
            ctx.share_light_input,
            ctx.share_light_var,
            input_name="pool-share-light input",
            var_name="POOL_SHARE_LIGHT",
            default=DEFAULT_SHARE_LIGHT,
        )
    return parse_share(ctx.share_input, ctx.share_var)


def default_job_key(ctx: Context, cls: str) -> str:
    return f"{ctx.workflow}:{cls}"


def decide(
    ctx: Context, cls: str, job_key: str = "", *, trust: Callable[[], tuple[bool, str]] | None = None
) -> tuple[Decision, str | None]:
    """Route one class for one job key. Returns the decision and a share warning, if any.

    `trust` answers the merge-queue check; it is called at most once per call, and only for a merge group
    that would take the pool, so a caller routing many keys passes a memoized one."""
    check_class(cls)
    share, share_source, warning = shares(ctx, cls)
    job_key = job_key or default_job_key(ctx, cls)
    slot = bucket(ctx.run_id, ctx.run_attempt, job_key)
    chosen = route(
        off=ctx.off,
        untrusted_why=ctx.untrusted_why(),
        force=ctx.force,
        owner_type=ctx.owner_type,
        private=ctx.private,
        cls=cls,
        bucket=slot,
        share=share,
    )
    # Only a merge group that would take the pool reads the queue; every other route makes no API call.
    if chosen.mode == "pool" and ctx.event == "merge_group":
        trusted, group_why = (trust or (lambda: queue_trust(ctx)))()
        chosen = (
            Route("pool", chosen.name, f"{chosen.why}; {group_why}", chosen.pool_class)
            if trusted
            else Route("fallback", "untrusted", f"merge group: {group_why}", cls)
        )
    # A fallback input that names a pool runner never applies to a route that stays off the pool, nor in
    # a merge group (a hosted route there makes no queue read): the computed label takes its place.
    label, why = fallback_label(
        cls=cls,
        override=ctx.fallback,
        blacksmith=ctx.blacksmith,
        owner_type=ctx.owner_type,
        run_number=ctx.run_number,
        pool_off=chosen.mode == "fallback" or ctx.event == "merge_group",
    )
    pooled = chosen.mode == "pool"
    runs_on = json.dumps(pool_list(chosen.pool_class) if pooled else label, separators=(",", ":"))
    decision = Decision(
        cls=cls,
        job_key=job_key,
        route=chosen.name,
        pooled=pooled,
        runs_on=runs_on,
        fallback=label,
        fallback_why=why,
        why=chosen.why,
        slot=slot,
        share=share,
        share_source=share_source,
        pool_class=chosen.pool_class,
    )
    return decision, warning


def hosted(ctx: Context, cls: str, job_key: str, why: str = "kept hosted by the caller") -> Decision:
    """A key the caller keeps off the pool: the fallback label, with no split and no API call."""
    label, fb_why = fallback_label(
        cls=cls,
        override=ctx.fallback,
        blacksmith=ctx.blacksmith,
        owner_type=ctx.owner_type,
        run_number=ctx.run_number,
        pool_off=True,
    )
    return Decision(
        cls=cls, job_key=job_key, route="hosted", pooled=False, runs_on=json.dumps(label), fallback=label,
        fallback_why=fb_why, why=why, slot=0, share=0.0, share_source="n/a", pool_class=cls,
    )  # fmt: skip


def queue_trust(ctx: Context) -> tuple[bool, str]:
    api = Api(ctx.token, ctx.repository, base=gha.env("GITHUB_API_URL") or API, tries=2, delay=5.0)
    return merge_group_trust(
        api.graphql,
        repository=ctx.repository,
        base_ref=ctx.mg_base_ref,
        head_ref=ctx.mg_head_ref,
        head_sha=ctx.mg_head_sha,
    )


def main() -> int:
    ctx = Context.from_env()
    cls = gha.env("CIWF_CLASS", "light") or "light"
    d, warning = decide(ctx, cls, os.environ.get("CIWF_JOB_KEY", ""))
    if warning:
        gha.annotate("warning", f"select-runner: {warning}")
    gha.write_outputs(
        {
            "labels": ", ".join(d.pool),
            "pool-json": json.dumps(d.pool, separators=(",", ":")),
            "fallback": d.fallback,
            "fallback-json": json.dumps(d.fallback),
            "fallback-reason": d.fallback_why,
            "mode": "pool" if d.pooled else "fallback",
            "mode-reason": d.why,
            "route": d.route,
            "bucket": str(d.slot),
            "share": f"{num(d.share)}",
            "runs-on": d.runs_on,
            "self-hosted": "true" if d.pooled else "false",
            "reason": d.reason,
        }
    )
    print(f"class {cls}: route {d.route}, runs-on {d.runs_on}: {d.why}; {d.detail}")
    gha.write_summary(
        f"select-runner: route `{d.route}` gives `{d.runs_on}` for class {cls}. {d.why}. "
        f"Bucket {d.slot}, share {num(d.share)} ({d.share_source}), job key `{d.job_key}`. "
        f"Fallback: {d.fallback} ({d.fallback_why}). Routing is best-effort."
    )
    if not d.pooled:
        gha.annotate("notice", f"select-runner: the fallback, because {d.why}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
