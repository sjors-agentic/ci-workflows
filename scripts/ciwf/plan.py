"""plan.yml: lanes, routing inputs and the contracts plan for one run (docs/plan.md, design §2.2, §15.3, §17).

`python -m ciwf.plan` reads the lane file (`.github/ci-lanes.yml`, converted to JSON by yq) at the
head and, when the event has one, at the base commit, diffs the two, and writes:

- `lanes`: one boolean per lane (the `plan` input of ci-gate.yml);
- `lane-class`, `n-light`, `n-heavy`: the class of each lane and the pool jobs per class this run;
- `stages`, `staged`: the stage of each lane (fast or slow) and whether any lane is slow
  (docs/test-tiers.md#stages);
- `route-light`, `route-heavy`: `pool` when 0 < n <= cap (table T7), the run is trusted and it is
  not on a merge queue branch, else `hosted`; the selector job of a `hosted` class is skipped;
- `min-idle-light`, `min-idle-heavy`: the selector's min-idle, 1 unless the caller overrides it;
- `fallback-light`, `fallback-heavy`: the JSON fallback label (§17.1: Blacksmith on odd runs of a
  private org repo with BLACKSMITH_ENABLED, else ubuntu-latest);
- `profile`, `capabilities`, `heavy`, `release-pr`, `base-sha`, `head-sha` and the contracts outputs.

Every function below `main` is pure, so tests/test_plan.py drives it with event payloads.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field

from ciwf import gha, runner
from ciwf.gha import CiwfError
from ciwf.globs import glob_match

CLASSES = ("light", "heavy", "hosted")
LANE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ZERO_SHA = "0" * 40
DEFAULT_FORCE = {"push": "all", "schedule": "all", "workflow_dispatch": "all"}
# T3 runs on these events (docs/test-tiers.md). The merge queue runs T2 only, so merge_group is not
# listed; a caller that lists it restores heavy lanes in the queue.
DEFAULT_HEAVY_EVENTS = ["schedule", "workflow_dispatch"]
DEFAULT_HEAVY_LABEL = "ci:heavy"
# Tag pushes that run the heavy tier: release candidates. A stable tag never does (one heavy run
# per release, on the RC or on the release PR).
DEFAULT_HEAVY_TAGS = ["**-rc.*"]
TIERS = ("pr", "queue", "heavy")
# Fast jobs run first and a fast gate judges them; slow jobs need that gate (docs/test-tiers.md#stages).
STAGES = ("fast", "slow")
DEFAULT_TIERS = ("pr", "queue")
DEFAULT_RELEASE_FILES = ["CHANGELOG.md", "**/CHANGELOG.md", ".release-please-manifest.json"]
# Reasons a lane must stay hosted (design §17.5): no Docker daemon, no secret and no write grant on the pool.
HOSTED_ONLY = ("docker", "sudo", "secrets", "id-token", "attestations", "packages", "contents-write", "signing", "publishing")
BLACKSMITH = {"light": "blacksmith-2vcpu-ubuntu-2404", "heavy": "blacksmith-4vcpu-ubuntu-2404"}
HOSTED = "ubuntu-latest"
# The only labels a fallback may name: GitHub-hosted images and Blacksmith (never a pool label such as x64).
# runner.py owns the list, so the planner and the selector agree.
HOSTED_IMAGES = runner.HOSTED_IMAGES
BLACKSMITH_LABEL = runner.BLACKSMITH_LABEL
DEFAULT_CAPS = {"light": 6, "heavy": 6}
CONTRACT_EXCLUDE = ["specs/**", ".specify/**", "research/**", "archive/**", "**/fixtures/**", "**/node_modules/**"]
# Detection without a contracts manifest (contracts: auto and no `contracts` section). The globs match
# ciwf.contracts_plan.DEFAULTS (design §15.2, rev 3; tests/test_contracts_plan.py checks the parity).
CONTRACT_DEFAULTS = {
    "typespec": {"paths": ["**/*.tsp", "**/tspconfig.yaml"]},
    "jsonschema": {"paths": ["**/*.schema.json"]},
    "openapi": {"paths": ["**/openapi*.{json,yaml,yml}", "**/*.openapi.{json,yaml,yml}"]},
    "proto": {"paths": ["**/*.proto", "**/buf.yaml", "**/buf.gen.yaml"]},
}
CONTRACT_KINDS = ("typespec", "jsonschema", "openapi", "proto", "jsonrpc", "cel")


# --- globs ----------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=4096)
def glob_regex(glob: str) -> re.Pattern[str]:
    """Git-style glob: `**/` spans directories, `*` and `?` stay inside one, `{a,b}` alternates.
    A glob without a slash matches at the repository root only, as in GitHub's `paths` filters."""
    i, out = 0, ["^"]
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            end = glob.find("}", i)
            if end == -1:
                raise CiwfError(f"glob '{glob}' has an unclosed {{")
            out.append("(?:" + "|".join(re.escape(p) for p in glob[i + 1 : end].split(",")) + ")")
            i = end + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def matches(path: str, globs: list[str]) -> bool:
    """True when path matches a glob and no later `!glob` excludes it."""
    hit = False
    for g in globs:
        if g.startswith("!"):
            if hit and glob_regex(g[1:]).match(path):
                hit = False
        elif not hit and glob_regex(g).match(path):
            hit = True
    return hit


# --- the lane file --------------------------------------------------------------------------------


@dataclass
class Lane:
    name: str
    paths: list[str] | None  # None: no path filter
    cls: str
    jobs: int | dict[str, int]
    events: list[str] | None
    tiers: tuple[str, ...]
    requires: list[str]
    stage: str = "fast"
    legacy: bool = False  # `heavy: true` without `tier`: the selection rules from before tiers

    @property
    def heavy(self) -> bool:
        return "heavy" in self.tiers

    def job_count(self, event: str) -> int:
        if isinstance(self.jobs, int):
            return self.jobs
        return self.jobs.get(event, self.jobs.get("default", 1))


def str_list(value, where: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise CiwfError(f"{where} must be a string or a list of strings")
    return value


def parse_jobs(value, where: str) -> int | dict[str, int]:
    def ok(n) -> bool:
        return isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 64

    if value is None:
        return 1
    if ok(value):
        return value
    if isinstance(value, dict) and value and all(isinstance(k, str) and ok(v) for k, v in value.items()):
        return value
    raise CiwfError(f"{where}.jobs must be a number 0-64 or a map of event to number (key default for the rest)")


def parse_tiers(value, heavy: bool, where: str) -> tuple[str, ...]:
    """`tier: pr|queue|heavy`, or a list of them (docs/test-tiers.md). No tier means [pr, queue];
    `heavy: true` is the older spelling of `tier: heavy`."""
    if value is None:
        return ("heavy",) if heavy else DEFAULT_TIERS
    tiers = str_list(value, f"{where}.tier")
    bad = [t for t in tiers if t not in TIERS]
    if bad:
        raise CiwfError(f"{where}.tier: {', '.join(bad)} unknown; use pr, queue or heavy")
    if heavy and tiers != ["heavy"]:
        raise CiwfError(f"{where}: heavy: true conflicts with tier {', '.join(tiers)}; keep only tier: heavy")
    return tuple(dict.fromkeys(tiers))


def parse_lanes(doc) -> dict[str, Lane]:
    if not isinstance(doc, dict) or not isinstance(doc.get("lanes"), dict) or not doc["lanes"]:
        raise CiwfError("the lane file needs a non-empty `lanes` map (lane name: {paths, class, jobs})")
    known = {"paths", "class", "jobs", "events", "heavy", "tier", "requires", "stage"}
    lanes: dict[str, Lane] = {}
    for name, spec in doc["lanes"].items():
        where = f"lanes.{name}"
        if not isinstance(name, str) or not LANE.match(name):
            raise CiwfError(f"lane name '{name}' must match {LANE.pattern} (it is also the caller's job id)")
        spec = spec or {}
        if not isinstance(spec, dict):
            raise CiwfError(f"{where} must be a map")
        unknown = sorted(set(spec) - known)
        if unknown:
            raise CiwfError(f"{where}: unknown keys {', '.join(unknown)}; known: {', '.join(sorted(known))}")
        requires = str_list(spec.get("requires", []), f"{where}.requires") if spec.get("requires") else []
        bad = [r for r in requires if r not in HOSTED_ONLY]
        if bad:
            raise CiwfError(f"{where}.requires: {', '.join(bad)} unknown; known: {', '.join(HOSTED_ONLY)}")
        cls = spec.get("class", "hosted" if requires else "light")
        if cls not in CLASSES:
            raise CiwfError(f"{where}.class must be one of {', '.join(CLASSES)}, not '{cls}'")
        if requires and cls != "hosted":
            # Hosted-only exclusions apply after overrides (design §17.5).
            raise CiwfError(f"lane {name} needs a hosted runner ({', '.join(requires)}); remove the pool override")
        heavy = spec.get("heavy", False)
        if not isinstance(heavy, bool):
            raise CiwfError(f"{where}.heavy must be true or false")
        tiers = parse_tiers(spec.get("tier"), heavy, where)
        stage = spec.get("stage", "fast")
        if stage not in STAGES:
            raise CiwfError(f"{where}.stage must be fast or slow, not '{stage}'")
        if "tier" in spec and "heavy" in tiers and "paths" in spec:
            # T3 is a full run (docs/test-tiers.md): a path filter would skip it on the release PR.
            # The older `heavy: true` keeps its paths, as before tiers existed.
            raise CiwfError(f"{where}: a heavy-tier lane takes no paths; the heavy tier always runs in full")
        lanes[name] = Lane(
            name=name,
            paths=str_list(spec["paths"], f"{where}.paths") if "paths" in spec else None,
            cls=cls,
            jobs=parse_jobs(spec.get("jobs"), where),
            events=str_list(spec["events"], f"{where}.events") if "events" in spec else None,
            tiers=tiers,
            legacy=heavy and "tier" not in spec,
            requires=requires,
            stage=stage,
        )
    return lanes


def parse_force(doc, lanes: dict[str, Lane]) -> dict[str, list[str]]:
    raw = doc.get("force", DEFAULT_FORCE) if isinstance(doc, dict) else DEFAULT_FORCE
    if not isinstance(raw, dict):
        raise CiwfError("force must map an event to 'all' or a list of lanes")
    out: dict[str, list[str]] = {}
    for event, value in raw.items():
        names = list(lanes) if value == "all" else str_list(value, f"force.{event}")
        unknown = [n for n in names if n not in lanes]
        if unknown:
            raise CiwfError(f"force.{event}: unknown lanes {', '.join(unknown)}")
        out[event] = names
    return out


# --- events ----------------------------------------------------------------------------------------


@dataclass
class Event:
    name: str
    payload: dict
    repository: str = ""
    run_number: int = 0
    actor: str = ""
    sha: str = ""
    ref: str = ""

    @property
    def queue_branch(self) -> bool:
        """The run is on a merge queue branch, whose commits can hold fork PRs."""
        return self.name == "merge_group" or self.ref.removeprefix("refs/heads/").startswith("gh-readonly-queue/")

    @property
    def pr(self) -> dict:
        return self.payload.get("pull_request") or {}

    @property
    def repo(self) -> dict:
        return self.payload.get("repository") or {}


def trusted(ev: Event) -> tuple[bool, str]:
    """Trusted runs may use the pool (T6 step 4): not pull_request_target, not a fork PR, not Dependabot, not a
    workflow_dispatch off the default branch."""
    if ev.name == "pull_request_target":
        return False, "pull_request_target"
    head_repo = ((ev.pr.get("head") or {}).get("repo") or {}).get("full_name", "")
    if ev.pr and head_repo and head_repo != ev.repository:
        return False, f"fork PR from {head_repo}"
    if ev.pr and not head_repo:
        return False, "PR head repository unknown (deleted fork)"
    author = (ev.pr.get("user") or {}).get("login", "")
    if "dependabot[bot]" in (ev.actor, author):
        return False, "Dependabot"
    # A maintainer can dispatch a run on any branch, and that branch can hold changes staged from a fork.
    default = ev.repo.get("default_branch") or ""
    if ev.name == "workflow_dispatch" and (not default or ev.ref != f"refs/heads/{default}"):
        return False, "workflow_dispatch off the default branch"
    return True, "trusted"


DEFAULT_RELEASE_HEAD_REF = "release-please--*"


def release_pr(ev: Event, bot_login: str, head_ref: str = DEFAULT_RELEASE_HEAD_REF) -> bool:
    """A release-please PR: its branch matches head_ref (the families file's release-pr.head-ref),
    and its author is the release App when bot-login is set (design §17.2: the author is more
    exact than the branch name)."""
    if not ev.pr:
        return False
    if not glob_match(head_ref, (ev.pr.get("head") or {}).get("ref", "")):
        return False
    author = (ev.pr.get("user") or {}).get("login", "")
    if not bot_login:
        gha.annotate("notice", "plan: release-please branch, but bot-login is empty; running the full lanes")
        return False
    return author == bot_login


# --- capabilities and fallbacks (§17.1, §17.4) ------------------------------------------------------


def capabilities(*, private: bool, org: bool, github_plan: str, merge_queue: str) -> dict[str, bool]:
    free_private = private and github_plan == "free"
    public_like = not free_private
    mq = {"true": True, "false": False}.get(merge_queue)
    if mq is None:
        mq = org and not private  # auto: public org repos; personal repos and private Free repos have none
    return {
        "merge_queue": mq,
        "rulesets": public_like,
        "environments": public_like,
        "required_reviewers": public_like and not (private and github_plan == "team"),
        "pages": public_like,
        "attestations": not private,
        "code_scanning": public_like,
        "dependency_review": public_like,
        "org_secrets": org and public_like,
        "org_variables": org and public_like,
        "npm_trusted_publishing": True,
        "npm_provenance": not private,
    }


def blacksmith_rule(*, owner_type: str, enabled: str, private: bool, public_ok: bool) -> bool:
    return owner_type == "Organization" and enabled == "true" and (private or public_ok)


def fallbacks(*, blacksmith: bool, run_number: int, override: str) -> dict[str, str]:
    """class -> fallback label (not JSON). The fallback is always a hosted label: a selector may be
    skipped (an untrusted run), so the fallback must never reach the pool. An override must be one
    hosted label; a Blacksmith override follows the odd-run rule like the computed one, and
    check_blacksmith_labels refuses it when the rule is false."""
    if override and override not in HOSTED_IMAGES and not BLACKSMITH_LABEL.match(override):
        raise CiwfError(
            f"fallback {override} is not one hosted runner label (ubuntu-*, windows-*, macos-* or blacksmith-*); "
            "the fallback must never reach the pool"
        )
    odd = blacksmith and run_number % 2 == 1
    out = {}
    for cls in ("light", "heavy"):
        if override and (odd or not override.startswith("blacksmith-")):
            label = override
        elif not override and odd:
            label = BLACKSMITH[cls]
        else:
            label = HOSTED
        out[cls] = label
    return out


def check_blacksmith_labels(labels: list[str], *, blacksmith: bool, owner_type: str, enabled: str) -> None:
    for label in labels:
        if "blacksmith-" in label and not blacksmith:
            raise CiwfError(
                f"blacksmith label {label} not allowed (owner type {owner_type or 'unknown'}, BLACKSMITH_ENABLED={enabled or 'empty'})"
            )


# --- contracts (§15.3) ----------------------------------------------------------------------------


def contract_manifest(doc, mode: str) -> dict[str, dict]:
    """kind -> {paths, inputs, emits}. mode auto: the lane file's `contracts.kinds`, else the defaults;
    none: no contracts."""
    if mode == "none":
        return {}
    section = doc.get("contracts") if isinstance(doc, dict) else None
    kinds = (section or {}).get("kinds") if isinstance(section, dict) else None
    if kinds is None:
        kinds = CONTRACT_DEFAULTS
    if not isinstance(kinds, dict):
        raise CiwfError("contracts.kinds must map a kind to {paths, inputs}")
    out = {}
    for kind, spec in kinds.items():
        if kind not in CONTRACT_KINDS:
            raise CiwfError(f"contracts.kinds: unknown kind {kind}; known: {', '.join(CONTRACT_KINDS)}")
        spec = spec or {}
        out[kind] = {
            "paths": str_list(spec.get("paths", []), f"contracts.kinds.{kind}.paths") if spec.get("paths") else [],
            "inputs": str_list(spec.get("inputs", []), f"contracts.kinds.{kind}.inputs") if spec.get("inputs") else [],
            "emits": str_list(spec.get("emits", []), f"contracts.kinds.{kind}.emits") if spec.get("emits") else [],
        }
    return out


def contract_exclude(doc) -> list[str]:
    section = doc.get("contracts") if isinstance(doc, dict) else None
    if isinstance(section, dict) and "exclude" in section:
        return str_list(section["exclude"], "contracts.exclude")
    return CONTRACT_EXCLUDE


def union_manifests(base: dict[str, dict], head: dict[str, dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for m in (base, head):
        for kind, spec in m.items():
            cur = out.setdefault(kind, {"paths": [], "inputs": [], "emits": []})
            for key in ("paths", "inputs", "emits"):
                cur[key] += [g for g in spec[key] if g not in cur[key]]
    return out


@dataclass
class Change:
    status: str  # A, M, D or R (C and T are read as M)
    old: str
    new: str

    def paths(self) -> list[str]:
        return [p for p in {self.old, self.new} if p]


def contracts_plan(
    manifest: dict[str, dict],
    exclude: list[str],
    base_files: list[str],
    head_files: list[str],
    changes: list[Change],
    fires_always: bool,
) -> dict:
    def keep(p: str) -> bool:
        return not matches(p, exclude)

    present = sorted(
        k for k, spec in manifest.items() if any(keep(p) and matches(p, spec["paths"]) for p in [*base_files, *head_files])
    )
    changed = [p for c in changes for p in c.paths() if keep(p)]
    fires = fires_always or any(matches(p, spec["paths"] + spec["inputs"]) for spec in manifest.values() for p in changed)
    required: set[str] = set()
    if "typespec" in present:
        # TypeSpec gates run on every PR, merge group and release PR (toolchain-api), with the kinds it emits.
        required |= {"typespec"} | ({*manifest["typespec"]["emits"], "jsonschema", "openapi"} & set(present))
    if fires:
        required |= set(present)
    pairs = []
    for c in changes:
        for kind, spec in manifest.items():
            if any(keep(p) and matches(p, spec["paths"]) for p in c.paths()):
                pairs.append({"kind": kind, "status": c.status, "base_path": c.old, "head_path": c.new})
    canonical = json.dumps(sorted(pairs, key=lambda d: json.dumps(d, sort_keys=True)), sort_keys=True, separators=(",", ":"))
    req = sorted(required)
    return {
        "present": present,
        "required": req,
        "skippable": not req,
        "digest": hashlib.sha256(canonical.encode()).hexdigest(),
        "pairs": len(pairs),
    }


# --- selection ------------------------------------------------------------------------------------


@dataclass
class Selection:
    lanes: dict[str, bool]
    why: dict[str, str] = field(default_factory=dict)


def select(
    lanes: dict[str, Lane],
    force: dict[str, list[str]],
    *,
    event: str,
    tiers: set[str],
    changed: list[str] | None,
    release_lanes: list[str] | None,
    event_heavy: bool = False,
    nightly_skip: bool = False,
) -> Selection:
    """changed None means no diff (schedule, dispatch, a new branch): every eligible lane runs.
    tiers is the set of active tiers (active_tiers). release_lanes is set on a release-please PR
    that changed only release files; a heavy-tier lane still joins it when the heavy tier is on.
    `force` overrides paths, never tiers. A legacy `heavy: true` lane keeps the rules from before
    tiers: release lanes, then force, then event_heavy (the event is a heavy event), then paths."""
    sel = Selection({})
    forced = set(force.get(event, []))
    for name, lane in lanes.items():
        if lane.events is not None and event not in lane.events:
            sel.lanes[name], sel.why[name] = False, f"not on {event}"
        elif lane.legacy:
            on, why = legacy_heavy(
                lane,
                forced,
                event=event,
                event_heavy=event_heavy,
                changed=changed,
                release_lanes=release_lanes,
                nightly_skip=nightly_skip,
            )
            sel.lanes[name], sel.why[name] = on, why
        elif not tiers.intersection(lane.tiers):
            sel.lanes[name], sel.why[name] = False, f"tier {','.join(lane.tiers)} is off on this run"
        elif lane.heavy and "heavy" in tiers:
            sel.lanes[name], sel.why[name] = True, "heavy tier"
        elif release_lanes is not None:
            on = name in release_lanes
            sel.lanes[name], sel.why[name] = on, "release PR lane" if on else "release PR: not a release-pr lane"
        elif name in forced:
            sel.lanes[name], sel.why[name] = True, f"forced on {event}"
        elif lane.paths is None:
            sel.lanes[name], sel.why[name] = True, "no path filter"
        elif changed is None:
            sel.lanes[name], sel.why[name] = True, "no diff on this event"
        else:
            hit = next((p for p in changed if matches(p, lane.paths)), None)
            sel.lanes[name], sel.why[name] = bool(hit), f"changed {hit}" if hit else "no matching change"
    return sel


def legacy_heavy(
    lane: Lane,
    forced: set[str],
    *,
    event: str,
    event_heavy: bool,
    changed: list[str] | None,
    release_lanes: list[str] | None,
    nightly_skip: bool = False,
) -> tuple[bool, str]:
    """A `heavy: true` lane, selected as before tiers existed, so its callers keep their results.
    The one new rule: an unchanged nightly (nightly-changed: false) skips it, even when forced."""
    if release_lanes is not None:
        on = lane.name in release_lanes
        return on, "release PR lane" if on else "release PR: not a release-pr lane"
    if nightly_skip:
        return False, "schedule: no commit since the last successful nightly"
    if lane.name in forced:
        return True, f"forced on {event}"
    if not event_heavy:
        return False, f"heavy lane; {event} is not a heavy event"
    if lane.paths is None:
        return True, "no path filter"
    if changed is None:
        return True, "no diff on this event"
    hit = next((p for p in changed if matches(p, lane.paths)), None)
    return bool(hit), f"changed {hit}" if hit else "no matching change"


def active_tiers(event: str, *, heavy: bool, merge_queue: bool) -> set[str]:
    """The tiers a run covers (docs/test-tiers.md): a PR runs T1, a merge group T2, and any other
    event both. A PR in a repository without a merge queue also runs T2. T3 joins when heavy."""
    if event == "merge_group":
        tiers = {"queue"}
    elif event == "pull_request":
        tiers = {"pr"} if merge_queue else {"pr", "queue"}
    else:
        tiers = {"pr", "queue"}
    if heavy:
        tiers.add("heavy")
    return tiers


@dataclass
class HeavyInputs:
    events: list[str]
    label: str
    tags: list[str]
    release_pr: bool  # the run is a release-please PR (identity, not release-only)
    release_pr_heavy: bool
    nightly_changed: str  # "", "true" or "false"


def heavy_run(ev: Event, h: HeavyInputs) -> tuple[bool, str]:
    """(heavy, why). T3 runs on a heavy event (dispatch, and a schedule with a commit since the
    last successful nightly), a PR with the heavy label, a release-please PR, and an RC tag push."""
    if ev.name == "schedule" and "schedule" in h.events:
        if h.nightly_changed == "false":
            return False, "schedule: no commit since the last successful nightly"
        if h.nightly_changed == "true":
            return True, "schedule: new commits since the last successful nightly"
        return True, "schedule: nightly-changed unknown, so the heavy tier runs"
    if ev.name in h.events:
        return True, f"{ev.name} is a heavy event"
    if ev.pr:
        # GitHub label names are unique without regard to case.
        labels = [str((lb or {}).get("name", "")).casefold() for lb in ev.pr.get("labels") or []]
        if h.label and h.label.casefold() in labels:
            return True, f"label {h.label}"
        if h.release_pr and h.release_pr_heavy:
            return True, "release PR"
    ref = str(ev.payload.get("ref", ""))
    if ev.name == "push" and ref.startswith("refs/tags/") and matches(ref.removeprefix("refs/tags/"), h.tags):
        return True, f"release-candidate tag {ref.removeprefix('refs/tags/')}"
    return False, f"{ev.name} runs no heavy tier"


def counts(lanes: dict[str, Lane], sel: Selection, event: str) -> dict[str, int]:
    n = {"light": 0, "heavy": 0}
    for name, lane in lanes.items():
        if sel.lanes.get(name) and lane.cls in n:
            n[lane.cls] += lane.job_count(event)
    return n


def routes(
    n: dict[str, int],
    caps: dict[str, int],
    is_trusted: bool,
    min_idle: dict[str, int] | None = None,
    queue_branch: bool = False,
    shared_heavy: bool = False,
) -> tuple[dict, list[str]]:
    """(route per class, notices). A class routes to the pool when it has jobs, the run is trusted
    and its job count fits the cap of registered runners per org. A merge group, or any run on a
    merge queue branch, always routes hosted: its commit can hold a fork PR, and plan does not read
    the queue (select-runner.yml does).
    With `shared_heavy` (inline routing in a private organization repository without POOL_FORCE,
    whose light jobs also take pool-x86-large), light jobs count against the heavy cap, alone and
    together with the heavy jobs: when both do not fit, light runs hosted and heavy keeps the pool if
    it fits alone.
    A nonzero min-idle override must stay within the cap; the selector's min-idle is
    min_idle_for()."""
    route, notes = {}, []
    for cls in ("light", "heavy"):
        want = (min_idle or {}).get(cls, 0)
        if want > caps[cls]:
            raise CiwfError(
                f"min-idle {want} exceeds the {caps[cls]} registered {cls} runners per org (presets/pool/capacity.yml)"
            )
        cap = caps["heavy"] if shared_heavy else caps[cls]
        if n[cls] == 0 or not is_trusted:
            route[cls] = "hosted"
        elif queue_branch:
            route[cls] = "hosted"
            notes.append(f"merge-queue: {cls} runs hosted; plan checks no queue trust")
        elif n[cls] > cap:
            route[cls] = "hosted"
            where = " pool-x86-large" if shared_heavy and cls == "light" else ""
            notes.append(f"pool-cap: {cls} needs {n[cls]}, {cap}{where} registered per org")
        else:
            route[cls] = "pool"
    if shared_heavy and route["light"] == route["heavy"] == "pool" and n["light"] + n["heavy"] > caps["heavy"]:
        route["light"] = "hosted"
        notes.append(
            f"pool-cap: light and heavy share the {caps['heavy']} pool-x86-large runners of a private organization "
            f"and need {n['light']} + {n['heavy']}; light runs hosted"
        )
    return route, notes


def pool_context(ev: Event, *, owner_type: str, private: bool, blacksmith: bool, override: str) -> runner.Context:
    """The run facts select-runner.yml would read, for inline routing (CIWF_ROUTING inline)."""
    head_repo = ((ev.pr.get("head") or {}).get("repo") or {}).get("full_name", "")
    return runner.Context(
        run_number=ev.run_number,
        blacksmith=blacksmith,
        owner_type=owner_type,
        private=str(private).lower(),
        event=ev.name,
        actor=ev.actor,
        repository=ev.repository,
        head_repo=head_repo,
        ref=ev.ref,
        default_branch=ev.repo.get("default_branch") or "",
        off=os.environ.get("CIWF_POOL_OFF", ""),
        force=os.environ.get("CIWF_POOL_FORCE", ""),
        run_id=gha.env("GITHUB_RUN_ID"),
        run_attempt=gha.env("GITHUB_RUN_ATTEMPT", "1"),
        workflow=gha.env("GITHUB_WORKFLOW"),
        fallback=override,
        share_input="",
        share_var=os.environ.get("CIWF_POOL_SHARE_VAR", ""),
        share_light_input="",
        share_light_var=os.environ.get("CIWF_POOL_SHARE_LIGHT_VAR", ""),
        mg_base_ref="",
        mg_head_ref="",
        mg_head_sha="",
        token="",
    )


def inline_runs_on(route: dict, fb: dict, ctx: runner.Context) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """(runs-on JSON, reason, effective route) per class, decided here instead of by a select-runner job.

    A class that `routes` kept hosted keeps plan's fallback label. A class that routes to the pool
    gets the select-runner decision (the fixed split, POOL_OFF and POOL_FORCE), with the pool labels
    when it takes the pool and plan's fallback label when it does not. The effective route is `pool`
    only for a class that took the pool. A run on a merge queue branch is always hosted in `routes`,
    so this makes no queue read."""
    out, why, effective = {}, {}, {}
    for cls in ("light", "heavy"):
        if route[cls] != "pool":
            out[cls], why[cls], effective[cls] = json.dumps(fb[cls]), "hosted", "hosted"
            continue
        decision, warning = runner.decide(ctx, cls, trust=lambda: (False, "plan makes no queue read"))
        if warning:
            gha.annotate("warning", f"plan: {warning}")
        out[cls] = decision.runs_on if decision.pooled else json.dumps(fb[cls])
        why[cls] = decision.reason
        effective[cls] = "pool" if decision.pooled else "hosted"
    return out, why, effective


def min_idle_for(override: int) -> int:
    """The selector's min-idle: 1 (one idle runner sends the class to the pool), or a nonzero
    override."""
    return override or 1


# --- git -----------------------------------------------------------------------------------------


def git_out(*args: str, cwd: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def resolve_base(ev: Event, cwd: str, base_dir: str) -> tuple[str, str]:
    """(base_sha, head_sha); base is "" when the event has no diff."""
    head = git_out("rev-parse", "HEAD", cwd=cwd).strip()
    if ev.name in ("pull_request", "pull_request_target"):
        # The merge ref, fetched at depth 2: HEAD^1 is the base the PR merges into.
        try:
            return git_out("rev-parse", "HEAD^1", cwd=cwd).strip(), head
        except subprocess.CalledProcessError as exc:
            raise CiwfError("plan needs the PR merge commit and its first parent (fetch-depth 2)") from exc
    if ev.name == "merge_group":
        want = (ev.payload.get("merge_group") or {}).get("base_sha", "")
    elif ev.name == "push":
        want = ev.payload.get("before", "")
        if not want or want == ZERO_SHA or ev.payload.get("forced"):
            return "", head
    else:
        return "", head
    if not want:
        return "", head
    if os.path.isdir(os.path.join(base_dir, ".git")):
        url = "file://" + os.path.abspath(base_dir)
        subprocess.run(["git", "fetch", "-q", "--no-tags", "--depth=1", url, "HEAD"], cwd=cwd, check=True)
    try:
        got = git_out("rev-parse", "--verify", f"{want}^{{commit}}", cwd=cwd).strip()
    except subprocess.CalledProcessError as exc:
        raise CiwfError(f"base commit {want} is not available; plan.yml checks it out into .ciwf-base") from exc
    return got, head


def tree_files(sha: str, cwd: str) -> list[str]:
    out = git_out("ls-tree", "-r", "-z", "--name-only", sha, cwd=cwd)
    return [p for p in out.split("\0") if p]


def diff_changes(base: str, head: str, cwd: str) -> list[Change]:
    out = git_out("diff", "--name-status", "-z", "--find-renames", base, head, cwd=cwd)
    parts = [p for p in out.split("\0")]
    changes, i = [], 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            old, new = parts[i + 1], parts[i + 2]
            changes.append(Change("R" if status == "R" else "A", old if status == "R" else "", new))
            i += 3
        else:
            path = parts[i + 1]
            changes.append(
                Change(status if status in "AD" else "M", "" if status == "A" else path, "" if status == "D" else path)
            )
            i += 2
    return changes


def show_file(sha: str, path: str, cwd: str) -> str | None:
    proc = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=cwd, capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else None


def to_json(text: str, where: str) -> dict:
    """Lane files are YAML; yq (preinstalled on ubuntu-latest) converts them. JSON needs no yq."""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise CiwfError(f"{where} is not valid JSON: {exc}") from exc
    try:
        proc = subprocess.run(["yq", "-o=json", "."], input=text, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise CiwfError("plan needs yq to read a YAML lane file (preinstalled on ubuntu-latest)") from exc
    if proc.returncode:
        raise CiwfError(f"{where} is not valid YAML: {proc.stderr.strip()[-300:]}")
    return json.loads(proc.stdout or "null") or {}


def load_caps(path: str) -> dict[str, int]:
    if not path or not os.path.isfile(path):
        return dict(DEFAULT_CAPS)
    with open(path, encoding="utf-8") as f:
        doc = to_json(f.read(), path)
    caps = {cls: (doc.get(cls) or {}).get("registered-per-org") for cls in ("light", "heavy")}
    if not all(isinstance(v, int) and v >= 0 for v in caps.values()):
        raise CiwfError(f"{path}: light and heavy need registered-per-org numbers")
    return caps  # type: ignore[return-value]


# --- main ----------------------------------------------------------------------------------------


def json_list(raw: str, name: str, default: list[str]) -> list[str]:
    if not raw.strip():
        return list(default)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"{name} must be a JSON list of strings, not {raw}") from exc
    return str_list(value, name) if value else []


def int_input(name: str) -> int:
    raw = gha.env("CIWF_" + name.upper().replace("-", "_"), "0") or "0"
    if not raw.isdigit():
        raise CiwfError(f"{name} must be a whole number, not '{raw}'")
    return int(raw)


def read_event() -> Event:
    path = gha.env("GITHUB_EVENT_PATH")
    payload = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    try:
        run_number = int(gha.env("GITHUB_RUN_NUMBER", "0") or "0")
    except ValueError:
        run_number = 0
    return Event(
        name=gha.env("GITHUB_EVENT_NAME"),
        payload=payload,
        repository=gha.env("GITHUB_REPOSITORY"),
        run_number=run_number,
        actor=gha.env("GITHUB_ACTOR"),
        sha=gha.env("GITHUB_SHA"),
        # Unstripped: git allows trailing Unicode whitespace in a branch name, so a trimmed ref could
        # match the default branch it is not.
        ref=os.environ.get("GITHUB_REF") or str(payload.get("ref") or ""),
    )


def main() -> int:
    cwd = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    ev = read_event()
    lanes_file = gha.env("CIWF_LANES_FILE", ".github/ci-lanes.yml")
    inline = gha.env("CIWF_LANES")
    merge_queue = gha.env("CIWF_MERGE_QUEUE", "auto")
    if merge_queue not in ("auto", "true", "false"):
        raise CiwfError(f"merge-queue must be auto, true or false, not '{merge_queue}'")
    github_plan = gha.env("CIWF_GITHUB_PLAN", "free")
    if github_plan not in ("free", "team", "enterprise"):
        raise CiwfError(f"github-plan must be free, team or enterprise, not '{github_plan}'")
    contracts_mode = gha.env("CIWF_CONTRACTS", "auto")
    if contracts_mode not in ("auto", "none"):
        raise CiwfError(f"contracts must be auto or none, not '{contracts_mode}'")

    if ev.name == "pull_request_target":
        # Its checkout is the base branch, not the PR, so a diff would plan the wrong commit.
        raise CiwfError("plan.yml does not plan pull_request_target runs; call it from a pull_request workflow")
    base, head = resolve_base(ev, cwd, os.path.join(cwd, ".ciwf-base"))
    if inline:
        head_doc = to_json(inline, "the lanes input")
        base_doc = head_doc
    else:
        head_text = show_file(head, lanes_file, cwd)
        if head_text is None:
            raise CiwfError(f"{lanes_file} not found at {head[:12]}; add it, or pass the lanes input")
        head_doc = to_json(head_text, lanes_file)
        base_text = show_file(base, lanes_file, cwd) if base else None
        base_doc = to_json(base_text, f"{lanes_file} at the base") if base_text else {}
    lanes = parse_lanes(head_doc)
    force = parse_force(head_doc, lanes)

    repo = ev.repo
    private = bool(repo.get("private")) if repo else gha.env("CIWF_REPO_PRIVATE") == "true"
    owner_type = ((repo.get("owner") or {}).get("type") if repo else "") or gha.env("CIWF_OWNER_TYPE")
    org = owner_type == "Organization"
    caps_out = capabilities(private=private, org=org, github_plan=github_plan, merge_queue=merge_queue)
    profile = "private-free" if private and github_plan == "free" else "public"

    heavy_events = json_list(gha.env("CIWF_HEAVY_EVENTS"), "heavy-events", DEFAULT_HEAVY_EVENTS)
    if not caps_out["merge_queue"] and "merge_group" in heavy_events:
        heavy_events = [("pull_request" if e == "merge_group" else e) for e in heavy_events]
    is_release = release_pr(ev, gha.env("CIWF_BOT_LOGIN"), gha.env("CIWF_RELEASE_PR_HEAD_REF") or DEFAULT_RELEASE_HEAD_REF)
    nightly_changed = gha.env("CIWF_NIGHTLY_CHANGED").strip().lower()
    if nightly_changed not in ("", "true", "false"):
        raise CiwfError(f"nightly-changed must be true, false or empty, not '{nightly_changed}'")
    heavy, heavy_why = heavy_run(
        ev,
        HeavyInputs(
            events=heavy_events,
            label=gha.env("CIWF_HEAVY_LABEL", DEFAULT_HEAVY_LABEL),
            tags=json_list(gha.env("CIWF_HEAVY_TAGS"), "heavy-tags", DEFAULT_HEAVY_TAGS),
            release_pr=is_release,
            release_pr_heavy=gha.env("CIWF_RELEASE_PR_HEAVY", "true") != "false",
            nightly_changed=nightly_changed,
        ),
    )
    tiers = active_tiers(ev.name, heavy=heavy, merge_queue=caps_out["merge_queue"])

    changes = diff_changes(base, head, cwd) if base else []
    changed = [p for c in changes for p in c.paths()] if base else None
    release_files = json_list(gha.env("CIWF_RELEASE_PR_FILES"), "release-pr-files", DEFAULT_RELEASE_FILES)
    release_only = is_release and changed is not None and all(matches(p, release_files) for p in changed)
    release_lanes = json_list(gha.env("CIWF_RELEASE_PR_LANES"), "release-pr-lanes", ["lint"]) if release_only else None
    unknown = [n for n in release_lanes or [] if n not in lanes]
    if unknown:
        raise CiwfError(f"release-pr-lanes: unknown lanes {', '.join(unknown)}")
    # A legacy heavy lane follows the event alone, as before; nightly-changed: false still skips it.
    nightly_skip = ev.name == "schedule" and nightly_changed == "false"
    event_heavy = ev.name in heavy_events and not nightly_skip
    sel = select(
        lanes,
        force,
        event=ev.name,
        tiers=tiers,
        changed=changed,
        release_lanes=release_lanes,
        event_heavy=event_heavy,
        nightly_skip=nightly_skip,
    )

    base_manifest = contract_manifest(base_doc, contracts_mode) if base_doc else {}
    manifest = union_manifests(base_manifest, contract_manifest(head_doc, contracts_mode))
    contracts = contracts_plan(
        manifest,
        contract_exclude(head_doc),
        tree_files(base, cwd) if base else [],
        tree_files(head, cwd),
        changes,
        fires_always=changed is None or ev.name == "merge_group" or is_release,
    )
    if "contracts" in lanes:
        lane = lanes["contracts"]
        legacy_on = lane.legacy and not nightly_skip
        if (lane.events is None or ev.name in lane.events) and (legacy_on or tiers.intersection(lane.tiers)):
            sel.lanes["contracts"] = bool(contracts["required"])
            sel.why["contracts"] = f"required {','.join(contracts['required']) or 'none'}"

    is_trusted, trust_why = trusted(ev)
    n = counts(lanes, sel, ev.name)
    caps = load_caps(gha.env("CIWF_CAPACITY_FILE"))
    min_idle = {"light": int_input("min-idle-light"), "heavy": int_input("min-idle-heavy")}
    routing = gha.env("CIWF_ROUTING", "selectors")
    if routing not in ("selectors", "inline"):
        raise CiwfError(f"routing must be selectors or inline, not '{routing}'")
    route, notes = routes(
        n,
        caps,
        is_trusted,
        min_idle,
        ev.queue_branch,
        shared_heavy=routing == "inline" and org and private and not runner.is_on(os.environ.get("CIWF_POOL_FORCE", "")),
    )
    for note in notes:
        gha.annotate("notice", note)

    enabled = gha.env("CIWF_BLACKSMITH_ENABLED")
    if not enabled:
        gha.annotate("notice", "plan: blacksmith-enabled is empty; read as false")
    bs = blacksmith_rule(
        owner_type=owner_type, enabled=enabled, private=private, public_ok=gha.env_bool("CIWF_BLACKSMITH_PUBLIC")
    )
    override = gha.env("CIWF_FALLBACK")
    fb = fallbacks(blacksmith=bs, run_number=ev.run_number, override=override)
    check_blacksmith_labels([*fb.values(), override], blacksmith=bs, owner_type=owner_type, enabled=enabled)

    runs_on = {cls: json.dumps(fb[cls]) for cls in fb}
    inline_why = {}
    # Selectors mode: `pool` means the class's selector job runs (and may still choose the fallback).
    # Inline mode: no selector runs, so `pool` means the class took the pool.
    route_out = dict(route)
    if routing == "inline":
        ctx = pool_context(ev, owner_type=owner_type, private=private, blacksmith=bs, override=override)
        runs_on, inline_why, route_out = inline_runs_on(route, fb, ctx)

    lane_class = {name: lane.cls for name, lane in lanes.items()}
    stages = {name: lane.stage for name, lane in lanes.items()}
    reason = (
        f"event {ev.name}; {trust_why}; light {n['light']} -> {route_out['light']}, heavy {n['heavy']} -> {route_out['heavy']}"
        + ("; release PR" if release_only else "")
        + (f"; {'; '.join(notes)}" if notes else "")
        + ("; inline: " + "; ".join(f"{c}: {w}" for c, w in inline_why.items()) if inline_why else "")
    )
    outputs = {
        "lanes": json.dumps(sel.lanes, separators=(",", ":")),
        "lane-class": json.dumps(lane_class, separators=(",", ":")),
        "stages": json.dumps(stages, separators=(",", ":")),
        "staged": str("slow" in stages.values()).lower(),
        "heavy": str(heavy).lower(),
        "heavy-reason": heavy_why,
        "tiers": json.dumps([t for t in TIERS if t in tiers]),
        "release-pr": str(release_only).lower(),
        "n-light": str(n["light"]),
        "n-heavy": str(n["heavy"]),
        "min-idle-light": str(min_idle_for(min_idle["light"])),
        "min-idle-heavy": str(min_idle_for(min_idle["heavy"])),
        "route-light": route_out["light"],
        "route-heavy": route_out["heavy"],
        # The selector job runs only in selectors mode; inline mode answers in runs-on-* below.
        "selector-light": route["light"] if routing == "selectors" else "inline",
        "selector-heavy": route["heavy"] if routing == "selectors" else "inline",
        "runs-on-light": runs_on["light"],
        "runs-on-heavy": runs_on["heavy"],
        "fallback-light": json.dumps(fb["light"]),
        "fallback-heavy": json.dumps(fb["heavy"]),
        "trusted": str(is_trusted).lower(),
        "route-reason": reason,
        "profile": profile,
        "capabilities": json.dumps(caps_out, separators=(",", ":")),
        "blacksmith": str(bs).lower(),
        "base-sha": base,
        "head-sha": head,
        "contracts-present": json.dumps(contracts["present"]),
        "contracts-required": json.dumps(contracts["required"]),
        "contracts-skippable": str(contracts["skippable"]).lower(),
        "contracts-plan-digest": contracts["digest"],
    }
    gha.write_outputs(outputs)
    rows = [
        f"| {name} | {'yes' if on else 'no'} | {lane_class[name]} | {stages[name]} | {sel.why.get(name, '')} |"
        for name, on in sel.lanes.items()
    ]
    gha.write_summary(
        "\n".join(
            [
                f"### plan: {ev.name}, {profile}" + (", heavy" if heavy else "") + (", release PR" if release_only else ""),
                "",
                f"Tiers: {', '.join(t for t in TIERS if t in tiers)} (heavy: {heavy_why}).",
                "",
                f"Routing (best-effort): {reason}.",
                "",
                "| Lane | Runs | Class | Stage | Why |",
                "|---|---|---|---|---|",
                *rows,
                "",
                f"Contracts: present {contracts['present']}, required {contracts['required']}, {contracts['pairs']} changed paths.",
            ]
        )
    )
    print(json.dumps(outputs, indent=1))
    return 0


if __name__ == "__main__":
    gha.run_main(main)
