"""plan.yml: lanes, tiers and the contracts plan for one run (docs/plan.md, design §2.2, §15.3).

`python -m ciwf.plan render` reads the lane file, resolves the base and head commits, and writes the
dorny/paths-filter `filters` for the lane and release-file globs. dorny/paths-filter matches them
against the changed files. `python -m ciwf.plan` then reads the lane file (`.github/ci-lanes.yml`,
converted to JSON by yq) at the head and, when the event has one, at the base commit, takes the match
results from paths-filter's outputs (`CIWF_FILTER_OUTPUTS`), and writes:

- `lanes`: one boolean per lane (the `plan` input of ci-gate.yml);
- `lane-class`: the class of each lane (light, heavy or hosted; informational since v2);
- `stages`, `staged`: the stage of each lane (fast or slow) and whether any lane is slow
  (docs/test-tiers.md#stages);
- `profile`, `capabilities`, `heavy`, `release-pr`, `base-sha`, `head-sha` and the contracts outputs;
- `run`: with `CIWF_LANE` (the `lane` input), that lane's boolean, for a job that is its own gate
  (docs/plan.md#single-lane-fast-path).

plan does not route jobs: callers pick the runner (docs/plan.md#runners).

Every function below `main` is pure, so tests/test_plan.py drives it with event payloads.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

from ciwf import gha
from ciwf.contracts_plan import UNRESOLVED_DIGEST, Change, diff_changes, matches, tree_files
from ciwf.gha import CiwfError
from ciwf.release_pr import DEFAULT_RELEASE_HEAD_REF, is_release_pr

CLASSES = ("light", "heavy", "hosted")
LANE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ZERO_SHA = "0" * 40
# The implicit force (docs/plan.md#which-lanes-run): without a diff to filter, or in the queue, every lane
# its tiers and events allow runs. A lane file's `force` replaces the push, schedule and dispatch entries;
# the merge_group entry stays unless the lane file names merge_group itself.
DEFAULT_FORCE = {"push": "all", "schedule": "all", "workflow_dispatch": "all"}
DEFAULT_QUEUE_FORCE = {"merge_group": "all"}
# On these events a lane file's `force: all` never forces a heavy-tier lane, on a heavy run either.
LIGHT_FORCE_ALL_EVENTS = ("merge_group", "push")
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


def lane_paths(spec: dict, where: str) -> list[str] | None:
    """A lane's path globs. `paths-ignore` is the exclude-list form: the lane runs for any changed path that none
    of its globs matches, so a path nobody listed runs it. It is `["**", "!<glob>", ...]`."""
    if "paths" in spec and "paths-ignore" in spec:
        raise CiwfError(f"{where}: set paths or paths-ignore, not both")
    if "paths-ignore" in spec:
        ignore = str_list(spec["paths-ignore"], f"{where}.paths-ignore")
        negated = [g for g in ignore if g.startswith("!")]
        if negated:
            raise CiwfError(f"{where}.paths-ignore: {negated[0]} is negated; list the paths to ignore, or use paths")
        return ["**", *(f"!{g}" for g in ignore)]
    return str_list(spec["paths"], f"{where}.paths") if "paths" in spec else None


def parse_lanes(doc) -> dict[str, Lane]:
    if not isinstance(doc, dict) or not isinstance(doc.get("lanes"), dict) or not doc["lanes"]:
        raise CiwfError("the lane file needs a non-empty `lanes` map (lane name: {paths, class, jobs})")
    known = {"paths", "paths-ignore", "class", "jobs", "events", "heavy", "tier", "requires", "stage"}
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
        cls = spec.get("class", "light")
        if cls not in CLASSES:
            raise CiwfError(f"{where}.class must be one of {', '.join(CLASSES)}, not '{cls}'")
        # Since v2 the class is informational (lane-class); a hosted-only lane always reads hosted.
        cls = "hosted" if requires else cls
        heavy = spec.get("heavy", False)
        if not isinstance(heavy, bool):
            raise CiwfError(f"{where}.heavy must be true or false")
        tiers = parse_tiers(spec.get("tier"), heavy, where)
        stage = spec.get("stage", "fast")
        if stage not in STAGES:
            raise CiwfError(f"{where}.stage must be fast or slow, not '{stage}'")
        paths = lane_paths(spec, where)
        if "tier" in spec and "heavy" in tiers and paths is not None:
            # T3 is a full run (docs/test-tiers.md): a path filter would skip it on the release PR.
            # The older `heavy: true` keeps its paths, as before tiers existed.
            raise CiwfError(f"{where}: a heavy-tier lane takes no paths; the heavy tier always runs in full")
        lanes[name] = Lane(
            name=name,
            paths=paths,
            cls=cls,
            jobs=parse_jobs(spec.get("jobs"), where),
            events=str_list(spec["events"], f"{where}.events") if "events" in spec else None,
            tiers=tiers,
            legacy=heavy and "tier" not in spec,
            requires=requires,
            stage=stage,
        )
    return lanes


@dataclass(frozen=True)
class Forced:
    """The lanes forced on one event. explicit: the lane file names the event under `force`, so the lanes
    run whatever their paths, tiers and events say. An implicit default overrides paths only.
    left_out: the heavy-tier lanes an explicit `all` on a LIGHT_FORCE_ALL_EVENTS event does not force."""

    names: frozenset[str]
    explicit: bool
    left_out: frozenset[str] = frozenset()


def parse_force(doc, lanes: dict[str, Lane]) -> dict[str, Forced]:
    present = isinstance(doc, dict) and "force" in doc
    given = doc.get("force") if present else None
    if present and not isinstance(given, dict):
        raise CiwfError("force must map an event to 'all' or a list of lanes")
    implicit = {**({} if present else DEFAULT_FORCE), **DEFAULT_QUEUE_FORCE}
    out: dict[str, Forced] = {}
    for explicit, raw in ((False, implicit), (True, given or {})):
        for event, value in raw.items():
            names = list(lanes) if value == "all" else str_list(value, f"force.{event}")
            unknown = [n for n in names if n not in lanes]
            if unknown:
                raise CiwfError(f"force.{event}: unknown lanes {', '.join(unknown)}")
            light_all = explicit and value == "all" and event in LIGHT_FORCE_ALL_EVENTS
            left_out = frozenset(n for n in names if lanes[n].heavy) if light_all else frozenset()
            out[event] = Forced(frozenset(names) - left_out, explicit, left_out)
    return out


# --- path filters (dorny/paths-filter) --------------------------------------------------------------


Token = tuple[str, object]  # (kind, value): kind is "dsl" (`**/`), "ds" (`**`), "s", "q", "alt" or "lit"


def glob_tokens(glob: str) -> list[Token]:
    """The glob as the lane file defines it (docs/plan.md#the-lane-file): `**/` spans directories, `**` any
    characters, `*` and `?` stay inside one directory, `{a,b}` alternates its literal pieces. A run of
    stars reads from the left: `***` is `**` then `*`."""
    i, out = 0, []
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append(("dsl", None))
            i += 3
            continue
        if glob.startswith("**", i):
            out.append(("ds", None))
            i += 2
            continue
        if c == "{":
            end = glob.find("}", i)
            if end == -1:
                raise CiwfError(f"glob '{glob}' has an unclosed {{")
            out.append(("alt", glob[i + 1 : end].split(",")))
            i = end + 1
            continue
        out.append({"*": ("s", None), "?": ("q", None)}.get(c, ("lit", c)))
        i += 1
    return out


PICOMATCH_LITERAL = frozenset("-_./")


def escape(text: str) -> str:
    """The text as literal picomatch: a backslash before each ASCII punctuation mark and space, except `-`, `_`, `.`
    and `/`. Picomatch reads `"`, `$`, `^`, `|`, `[`, `(`, `!` and more as syntax. A backslash is `[\\\\]`: picomatch
    misreads an escaped backslash before another escape."""
    out = []
    for c in text:
        if c == "\\":
            out.append("[\\\\]")
        elif c.isascii() and not c.isalnum() and c not in PICOMATCH_LITERAL:
            out.append("\\" + c)
        else:
            out.append(c)
    return "".join(out)


def picomatch_alternatives(glob: str) -> list[str]:
    """picomatch patterns (the matcher of dorny/paths-filter) of which a path matches one exactly when
    it matches the lane glob. Where picomatch reads a glob differently, this rewrites it:
    - `dir/**` ends in `/**/*`: picomatch also matches a file named `dir`, a lane glob means the contents;
    - `**` inside a path segment (`**.md`, `a**/b`) is a `*` in picomatch; it becomes the alternatives
      without and with a directory break;
    - punctuation (`[`, `(`, `{`, `+`, `@`, `!`, `$`, `^`, `|`, quotes, a space) and a backslash are literal in a lane
      glob and may be special in picomatch, so it is escaped, and so is a leading `./` (picomatch drops it;
      no changed path starts with it);
    - the pieces of `{a,b}` are literal, and picomatch reads `|` and `..` in a brace as alternation and a range,
      so each combination of pieces is a pattern of its own, without braces;
    - `?` is one character, where picomatch counts UTF-16 code units, so a character outside the BMP
      (a surrogate pair) is matched as a pair."""
    patterns: list[str] = []
    for tokens in expand_alternations(glob_tokens(glob)):
        for pattern in render_tokens(tokens):
            pattern = pattern.replace("./", "\\./", 1) if pattern.startswith("./") else pattern
            if pattern and pattern not in patterns:  # an empty pattern matches no path, and picomatch refuses it
                patterns.append(pattern)
    return patterns


def expand_alternations(tokens: list[Token]) -> list[list[Token]]:
    """The token lists of every combination of the pieces of each `{a,b}`, a piece being literal text."""
    out: list[list[Token]] = [[]]
    for kind, value in tokens:
        if kind == "alt":
            pieces = [[("lit", c) for c in piece] for piece in value]  # type: ignore[attr-defined]
            out = [[*done, *piece] for done in out for piece in pieces]
        else:
            out = [[*done, (kind, value)] for done in out]
    return out


# One character, as picomatch's `?` is one UTF-16 code unit: a surrogate pair, or a unit that is none.
ONE_CHARACTER = "@([\ud800-\udbff][\udc00-\udfff]|[^/\ud800-\udfff])"


def render_tokens(tokens: list[Token]) -> list[str]:
    tokens = [t for i, t in enumerate(tokens) if not (t == ("s", None) and i and tokens[i - 1] == ("s", None))]
    slash: Token = ("lit", "/")
    for i, (kind, _) in enumerate(tokens):
        before, after = tokens[:i], tokens[i + 1 :]
        at_segment_start = i == 0 or tokens[i - 1] == slash
        if kind == "dsl" and not at_segment_start:
            return render_tokens([*before, *after]) + render_tokens([*before, ("s", None), slash, ("dsl", None), *after])
        if kind == "ds" and not (at_segment_start and not after):
            return render_tokens([*before, ("s", None), *after]) + render_tokens(
                [*before, ("s", None), slash, ("dsl", None), ("s", None), *after]
            )
    out = []
    for i, (kind, value) in enumerate(tokens):
        if kind == "dsl":
            out.append("**/")
        elif kind == "ds":
            out.append("**" if i == 0 else "**/*")  # a trailing `/**` reads as `/**/*`
        elif kind == "s":
            out.append("*")
        elif kind == "q":
            out.append(ONE_CHARACTER)
        else:
            out.append(escape(value))  # type: ignore[arg-type]
    return ["".join(out)]


def hit_patterns(glob: str) -> list[str]:
    """The patterns of which one holds when a path matches `glob`. A `!glob` matches the paths it excludes."""
    return picomatch_alternatives(glob.removeprefix("!"))


def miss_patterns(glob: str) -> list[str]:
    """The patterns that all hold when a path does not match `glob`. picomatch reads a leading `!` as a negation."""
    return ["!" + p for p in hit_patterns(glob)]


def match_filters(globs: list[str]) -> list[list[str]]:
    """paths-filter filters (predicate-quantifier every: all patterns of a filter must hold) of which one
    holds exactly when a path matches a glob and no later `!glob` excludes it. A filter per glob
    alternative: the alternative, and a miss for every `!glob` after it."""
    return [
        [alt, *(m for n in globs[i + 1 :] if n.startswith("!") for m in miss_patterns(n))]
        for i, g in enumerate(globs)
        if not g.startswith("!")
        for alt in hit_patterns(g)
    ]


def outside_filters(globs: list[str]) -> list[list[str]]:
    """Filters of which one holds exactly when a path is not matched by the globs as match_filters reads
    them: no glob matches it, or the last glob that matches it is a `!glob`."""
    out = [["**", *(m for g in globs for m in miss_patterns(g))]]
    for j, g in enumerate(globs):
        if g.startswith("!"):
            out += [[hit, *(m for n in globs[j + 1 :] for m in miss_patterns(n))] for hit in hit_patterns(g)]
    return out


def lane_key(name: str, index: int) -> str:
    return f"lane.{name}.{index}"


def release_key(index: int) -> str:
    return f"release-outside.{index}"


def render_filters(lanes: dict[str, Lane], release_files: list[str]) -> dict[str, list[str]]:
    """The `filters` of dorny/paths-filter: a filter per lane glob, and the filters that hold for a
    changed file outside the release files."""
    filters: dict[str, list[str]] = {}
    for name, lane in lanes.items():
        for i, patterns in enumerate(match_filters(lane.paths or [])):
            filters[lane_key(name, i)] = patterns
    for i, patterns in enumerate(outside_filters(release_files)):
        filters[release_key(i)] = patterns
    return filters


def filter_results() -> dict[str, str]:
    """The outputs of the paths-filter step: JSON object of filter name to "true" or "false"."""
    raw = gha.env("CIWF_FILTER_OUTPUTS")
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise CiwfError("CIWF_FILTER_OUTPUTS must be the JSON of the paths-filter step's outputs") from exc
    if not isinstance(value, dict):
        raise CiwfError("CIWF_FILTER_OUTPUTS must be the JSON of the paths-filter step's outputs")
    return {str(k): str(v) for k, v in value.items()}


def filter_holds(results: dict[str, str], key: str) -> bool:
    if key not in results:
        raise CiwfError(f"paths-filter did not report {key}; its step must run between plan's render and plan steps")
    return results[key] == "true"


def lane_hits(lanes: dict[str, Lane], results: dict[str, str]) -> dict[str, bool]:
    """lane -> a changed path matches one of its globs (a lane without `paths` is not listed)."""
    return {
        name: any(filter_holds(results, lane_key(name, i)) for i in range(len(match_filters(lane.paths))))
        for name, lane in lanes.items()
        if lane.paths is not None
    }


def only_release_files(results: dict[str, str], release_files: list[str]) -> bool:
    """No changed path lies outside the release files."""
    return not any(filter_holds(results, release_key(i)) for i in range(len(outside_filters(release_files))))


# --- events ----------------------------------------------------------------------------------------


@dataclass
class Event:
    name: str
    payload: dict

    @property
    def pr(self) -> dict:
        return self.payload.get("pull_request") or {}

    @property
    def repo(self) -> dict:
        return self.payload.get("repository") or {}


def release_pr(ev: Event, bot_login: str, head_ref: str = DEFAULT_RELEASE_HEAD_REF) -> bool:
    """A release-please PR, by the predicate ci-gate.yml's heavy-gate shares (ciwf.release_pr)."""
    return is_release_pr(
        ev.pr, bot_login, head_ref, notice="plan: release-please branch, but bot-login is empty; running the full lanes"
    )


# --- capabilities (§17.4) -------------------------------------------------------------------------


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
    force: dict[str, Forced],
    *,
    event: str,
    tiers: set[str],
    hits: dict[str, bool] | None,
    release_lanes: list[str] | None,
    event_heavy: bool = False,
    nightly_skip: bool = False,
) -> Selection:
    """hits None means no diff (schedule, dispatch, a new branch): every eligible lane runs. Otherwise
    hits maps each lane with `paths` to whether a changed path matches them (lane_hits).
    tiers is the set of active tiers (active_tiers). release_lanes is set on a release-please PR
    that changed only release files; a heavy-tier lane still joins it when the heavy tier is on.
    A lane the lane file's `force` names for this event runs first of all: it overrides paths, tiers,
    events and the release-PR lanes. Only an unchanged nightly still skips a heavy lane. On merge_group
    and push, `all` never forces a heavy-tier lane (Forced.left_out): the rules below select it. A list
    that names one forces it. An implicit
    force (DEFAULT_FORCE, DEFAULT_QUEUE_FORCE) overrides paths, never tiers or events. A legacy
    `heavy: true` lane keeps the rules from before tiers: release lanes, then force, then event_heavy
    (the event is a heavy event), then paths."""
    sel = Selection({})
    entry = force.get(event, Forced(frozenset(), False))
    forced = set(entry.names)
    for name, lane in lanes.items():
        if entry.explicit and name in forced and not (nightly_skip and lane.heavy):
            sel.lanes[name], sel.why[name] = True, f"force.{event} in the lane file"
        elif lane.events is not None and event not in lane.events:
            sel.lanes[name], sel.why[name] = False, f"not on {event}"
        elif lane.legacy:
            # The queue default is not a force for a legacy heavy lane: it keeps its heavy-event rule.
            on, why = legacy_heavy(
                lane,
                forced if entry.explicit or event != "merge_group" else set(),
                event=event,
                event_heavy=event_heavy,
                hits=hits,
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
        elif hits is None:
            sel.lanes[name], sel.why[name] = True, "no diff on this event"
        else:
            sel.lanes[name], sel.why[name] = hits[name], "a changed path matches" if hits[name] else "no matching change"
        if name in entry.left_out and not sel.lanes[name]:
            sel.why[name] = f"force.{event}: all does not force a heavy lane; {sel.why[name]}"
    return sel


def legacy_heavy(
    lane: Lane,
    forced: set[str],
    *,
    event: str,
    event_heavy: bool,
    hits: dict[str, bool] | None,
    release_lanes: list[str] | None,
    nightly_skip: bool = False,
) -> tuple[bool, str]:
    """A `heavy: true` lane, selected as before tiers existed, so its callers keep their results.
    The one new rule: an unchanged nightly (nightly-changed: false) skips it, even when forced."""
    if release_lanes is not None:
        on = lane.name in release_lanes
        return on, "release PR lane" if on else "release PR: not a release-pr lane"
    if nightly_skip:
        return False, "schedule: nightly-since found the head tested within its window (its step summary says why)"
    if lane.name in forced:
        return True, f"forced on {event}"
    if not event_heavy:
        return False, f"heavy lane; {event} is not a heavy event"
    if lane.paths is None:
        return True, "no path filter"
    if hits is None:
        return True, "no diff on this event"
    return hits[lane.name], "a changed path matches" if hits[lane.name] else "no matching change"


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
            return False, "schedule: nightly-since found the head tested within its window (its step summary says why)"
        if h.nightly_changed == "true":
            return True, "schedule: nightly-since asked for a run (its step summary says why)"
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


# --- git -----------------------------------------------------------------------------------------


def git_out(*args: str, cwd: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def exact_head_base(ev: Event, cwd: str) -> str:
    """The base of a pull request whose checkout is the PR head (an exact-head checkout): the merge base of
    the payload's base commit and HEAD, so `base..HEAD` is the PR's own changes, as `base...HEAD` is. It
    needs the full history; a run that starts after the base branch moved still lists only the PR's changes.
    Without a merge base (a shallow checkout, or no base commit in the payload) there is no diff: "", with a
    warning, so plan selects every eligible lane and applies no release-file narrowing."""
    pr_base = (ev.pr.get("base") or {}).get("sha", "")
    try:
        if not pr_base:
            raise subprocess.CalledProcessError(1, "git")
        return git_out("merge-base", pr_base, "HEAD", cwd=cwd).strip()
    except subprocess.CalledProcessError:
        gha.annotate(
            "warning",
            "plan on a pull request head found no merge base with the PR base (a shallow checkout, or no base "
            "commit in the event), so it selects every eligible lane without a diff; check out the full history "
            "(fetch-depth 0) to select by changed paths",
        )
        return ""


def merged_pr(ev: Event) -> bool:
    """A pull_request run on a merged PR: its checkout is the base branch, and no merge commit of the PR
    exists to diff. A PR closed without a merge is not one: it can reopen at the same head, so it needs its
    real plan."""
    return ev.name == "pull_request" and ev.pr.get("merged") is True


def resolve_base(ev: Event, cwd: str, base_dir: str) -> tuple[str, str]:
    """(base_sha, head_sha); base is "" when the event has no diff."""
    head = git_out("rev-parse", "HEAD", cwd=cwd).strip()
    if merged_pr(ev):
        return "", head
    if ev.name in ("pull_request", "pull_request_target"):
        if head == (ev.pr.get("head") or {}).get("sha"):
            return exact_head_base(ev, cwd), head
        # The merge ref, fetched at depth 2: HEAD^1 is the base the PR merges into. The PR head, which
        # has one parent, would compare only its last commit, so a head that is not a merge commit fails.
        parents = git_out("rev-list", "--parents", "-n", "1", "HEAD", cwd=cwd).split()[1:]
        if len(parents) != 2:
            raise CiwfError(
                "plan on a pull request needs the merge commit of the PR into its base, but HEAD is not one. "
                "Check out the default merge ref with fetch-depth 2, or the PR head (plan.yml's exact-head) "
                "with the full history, as docs/plan.md shows under 'As a step'"
            )
        try:
            return git_out("rev-parse", "HEAD^1", cwd=cwd).strip(), head
        except subprocess.CalledProcessError as exc:
            raise CiwfError("plan needs the PR merge commit and its first parent (fetch-depth 2)") from exc
    if ev.name == "merge_group":
        # The action resolves it (ciwf.changed_base queue); base_sha is the entry ahead in the queue. Empty
        # leaves the plan without a diff, so every eligible lane runs.
        want = gha.env("CIWF_MERGE_GROUP_BASE")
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
        raise CiwfError(f"base commit {want} is not available; the plan action checks it out beside the head") from exc
    return got, head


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


# --- main ----------------------------------------------------------------------------------------


def json_list(raw: str, name: str, default: list[str]) -> list[str]:
    if not raw.strip():
        return list(default)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"{name} must be a JSON list of strings, not {raw}") from exc
    return str_list(value, name) if value else []


def read_event() -> Event:
    path = gha.env("GITHUB_EVENT_PATH")
    payload = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    return Event(name=gha.env("GITHUB_EVENT_NAME"), payload=payload)


@dataclass
class Setup:
    """What the render and plan steps both read: the event, the commits and the lane file."""

    ev: Event
    cwd: str
    base: str
    head: str
    head_doc: dict
    base_doc: dict
    lanes: dict[str, Lane]
    force: dict[str, Forced]


def load_setup() -> Setup:
    cwd = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    ev = read_event()
    lanes_file = gha.env("CIWF_LANES_FILE", ".github/ci-lanes.yml")
    inline = gha.env("CIWF_LANES")
    if ev.name == "pull_request_target":
        # Its checkout is the base branch, not the PR, so a diff would plan the wrong commit.
        raise CiwfError("plan.yml does not plan pull_request_target runs; call it from a pull_request workflow")
    base, head = resolve_base(ev, cwd, os.path.join(cwd, gha.env("CIWF_BASE_DIR", ".ciwf-base")))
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
    return Setup(ev, cwd, base, head, head_doc, base_doc, lanes, parse_force(head_doc, lanes))


def release_files_input() -> list[str]:
    return json_list(gha.env("CIWF_RELEASE_PR_FILES"), "release-pr-files", DEFAULT_RELEASE_FILES)


def render() -> int:
    """`plan render`: the inputs of the dorny/paths-filter step that runs between render and plan.

    diff is false on an event without a base commit, and the step is skipped. A pull request passes no
    ref: paths-filter then compares the base with the checked-out merge commit."""
    s = load_setup()
    filters = render_filters(s.lanes, release_files_input())
    is_pr = s.ev.name == "pull_request"
    gha.write_outputs(
        {
            "diff": str(bool(s.base)).lower(),
            "filters": json.dumps(filters, separators=(",", ":")),
            "base": s.base,
            "ref": "" if is_pr else s.head,
        }
    )
    return 0


def single_lane(ev: Event, lanes: dict, lane: str) -> str:
    """The `lane` input (docs/plan.md#single-lane-fast-path): the job that runs the planner is that lane's
    job and its own required gate. So, as ci-gate does, a draft PR fails it, and a name the lane file lacks
    fails it instead of reading as a lane that is off. No other lane may exist: no job would gate it, so a
    selected second lane would pass unrun."""
    lane = lane.strip()
    if not lane:
        return ""
    if lane not in lanes:
        raise CiwfError(f"lane '{lane}' is not in the lane file (lanes: {', '.join(sorted(lanes)) or 'none'})")
    others = sorted(n for n in lanes if n != lane)
    if others:
        raise CiwfError(
            f"lane '{lane}' must be the only lane in the lane file, which also has {', '.join(others)}; "
            "use a gate job for two or more lanes (docs/plan.md#single-lane-fast-path)"
        )
    if ev.pr.get("draft") is True and not merged_pr(ev):
        raise CiwfError("draft PR: CI did not run. Mark the PR ready for review.")
    return lane


def write_merged_pr_plan(s: Setup, *, own_lane: str, profile: str, caps: dict[str, bool], contracts_mode: str) -> int:
    """The plan of a merged PR (docs/plan.md#merged-pull-requests): every lane off and no tier, so plan
    succeeds and ci-gate passes with the lanes skipped. Every declared output is still written."""
    # No diff, so no contract is required; the kinds at the head are still reported.
    contracts = contracts_plan(
        contract_manifest(s.head_doc, contracts_mode),
        contract_exclude(s.head_doc),
        [],
        tree_files(s.head, s.cwd),
        [],
        fires_always=False,
    )
    outputs = {
        "lanes": json.dumps(dict.fromkeys(s.lanes, False), separators=(",", ":")),
        "lane-class": json.dumps({n: lane.cls for n, lane in s.lanes.items()}, separators=(",", ":")),
        "stages": json.dumps({n: lane.stage for n, lane in s.lanes.items()}, separators=(",", ":")),
        "staged": str(any(lane.stage == "slow" for lane in s.lanes.values())).lower(),
        "heavy": "false",
        "heavy-reason": "the PR is merged",
        "tiers": "[]",
        "release-pr": "false",
        "profile": profile,
        "capabilities": json.dumps(caps, separators=(",", ":")),
        "base-sha": s.base,
        "head-sha": s.head,
        "contracts-present": json.dumps(contracts["present"]),
        "contracts-required": "[]",
        "contracts-skippable": "true",
        "contracts-plan-digest": contracts["digest"],
        "run": "false" if own_lane else "",
    }
    gha.write_outputs(outputs)
    print("plan: the PR is merged, so no lane runs")
    gha.write_summary("### plan: the PR is merged\n\nNo lane runs.")
    return 0


def main() -> int:
    s = load_setup()
    ev, cwd, base, head, head_doc, base_doc, lanes, force = s.ev, s.cwd, s.base, s.head, s.head_doc, s.base_doc, s.lanes, s.force
    own_lane = single_lane(ev, lanes, gha.env("CIWF_LANE"))
    merge_queue = gha.env("CIWF_MERGE_QUEUE", "auto")
    if merge_queue not in ("auto", "true", "false"):
        raise CiwfError(f"merge-queue must be auto, true or false, not '{merge_queue}'")
    github_plan = gha.env("CIWF_GITHUB_PLAN", "free")
    if github_plan not in ("free", "team", "enterprise"):
        raise CiwfError(f"github-plan must be free, team or enterprise, not '{github_plan}'")
    contracts_mode = gha.env("CIWF_CONTRACTS", "auto")
    if contracts_mode not in ("auto", "none"):
        raise CiwfError(f"contracts must be auto or none, not '{contracts_mode}'")

    repo = ev.repo
    private = bool(repo.get("private")) if repo else gha.env("CIWF_REPO_PRIVATE") == "true"
    owner_type = ((repo.get("owner") or {}).get("type") if repo else "") or gha.env("CIWF_OWNER_TYPE")
    org = owner_type == "Organization"
    caps_out = capabilities(private=private, org=org, github_plan=github_plan, merge_queue=merge_queue)
    profile = "private-free" if private and github_plan == "free" else "public"
    if merged_pr(ev):
        return write_merged_pr_plan(s, own_lane=own_lane, profile=profile, caps=caps_out, contracts_mode=contracts_mode)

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

    # The contracts plan keeps its own rename-aware diff and whole-tree listing (ciwf.contracts_plan);
    # the lanes and the release files take paths-filter's results.
    changes = diff_changes(base, head, cwd) if base else []
    hits = None
    release_only = False
    if base:
        results = filter_results()
        hits = lane_hits(lanes, results)
        release_only = is_release and only_release_files(results, release_files_input())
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
        hits=hits,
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
        fires_always=hits is None or ev.name == "merge_group" or is_release,
    )
    # A merge group without a diff base shows the head tree only: a schema that an entry ahead deleted is
    # invisible. So the contracts job is never skippable then: plan marks its digest unresolved, and the job
    # resolves its own base and requires every kind its base..head inventory holds.
    contracts_unknown = ev.name == "merge_group" and not base and contracts_mode != "none"
    contracts_forced = (entry := force.get(ev.name)) is not None and entry.explicit and "contracts" in entry.names
    if "contracts" in lanes and not contracts_forced:
        lane = lanes["contracts"]
        legacy_on = lane.legacy and not nightly_skip
        # A legacy heavy lane that `all` left out and select() did not pick: contracts may not turn it on.
        kept_off = lane.legacy and entry is not None and "contracts" in entry.left_out and not sel.lanes["contracts"]
        if not kept_off and (lane.events is None or ev.name in lane.events) and (legacy_on or tiers.intersection(lane.tiers)):
            sel.lanes["contracts"] = contracts_unknown or bool(contracts["required"])
            sel.why["contracts"] = (
                "no merge group diff base" if contracts_unknown else f"required {','.join(contracts['required']) or 'none'}"
            )

    lane_class = {name: lane.cls for name, lane in lanes.items()}
    stages = {name: lane.stage for name, lane in lanes.items()}
    outputs = {
        "lanes": json.dumps(sel.lanes, separators=(",", ":")),
        "lane-class": json.dumps(lane_class, separators=(",", ":")),
        "stages": json.dumps(stages, separators=(",", ":")),
        "staged": str("slow" in stages.values()).lower(),
        "heavy": str(heavy).lower(),
        "heavy-reason": heavy_why,
        "tiers": json.dumps([t for t in TIERS if t in tiers]),
        "release-pr": str(release_only).lower(),
        "profile": profile,
        "capabilities": json.dumps(caps_out, separators=(",", ":")),
        "base-sha": base,
        "head-sha": head,
        "contracts-present": json.dumps(contracts["present"]),
        "contracts-required": json.dumps(contracts["required"]),
        "contracts-skippable": str(contracts["skippable"] and not contracts_unknown).lower(),
        "contracts-plan-digest": UNRESOLVED_DIGEST if contracts_unknown else contracts["digest"],
        "run": str(sel.lanes[own_lane]).lower() if own_lane else "",
    }
    gha.write_outputs(outputs)
    left_out = force[ev.name].left_out if ev.name in force else frozenset()
    # From the final results: the contracts pass may have changed a lane after select().
    if skipped := [n for n, on in sel.lanes.items() if n in left_out and not on]:
        print(
            f"plan: force.{ev.name}: all does not force heavy lanes, and these stay off: {', '.join(skipped)} "
            f"(the step summary says why for each); name a lane in force.{ev.name} to force it"
        )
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
                "| Lane | Runs | Class | Stage | Why |",
                "|---|---|---|---|---|",
                *rows,
                "",
                f"Contracts: present {contracts['present']}, required {contracts['required']}, {contracts['pairs']} changed paths.",
                *(
                    ["", f"This job is lane {own_lane}: {'it runs' if sel.lanes[own_lane] else 'it skips its work and passes'}."]
                    if own_lane
                    else []
                ),
            ]
        )
    )
    print(json.dumps(outputs, indent=1))
    return 0


def run() -> int:
    argv = sys.argv[1:]
    if argv == ["render"]:
        return render()
    if argv:
        raise CiwfError("usage: python -m ciwf.plan [render]")
    return main()


if __name__ == "__main__":
    gha.run_main(run)
