"""plan.yml's planner against real git histories, one scenario per event (docs/plan.md#self-test).

    python3 scripts/selftest_plan.py            # every scenario
    python3 scripts/selftest_plan.py push       # the scenarios whose name starts with push

Each scenario builds a repository in a temporary directory: a base commit on main and a head
commit (for a PR, the merge commit whose first parent is the base), writes the event payload,
runs the plan steps the way plan.yml does, and compares the outputs it names. The steps are
`python -m ciwf.plan render`, the real dorny/paths-filter and `python -m ciwf.plan`. The lane file
is YAML, so yq converts it, as on ubuntu-latest. tests/test_plan.py runs the same scenarios.

paths-filter is fetched from GitHub at the commit actions/plan pins, into ~/.cache/ciwf, or taken from
the checkout CIWF_PATHS_FILTER_DIR names. It needs node.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PATHS_FILTER_REPO = "https://github.com/dorny/paths-filter.git"
LANES = (REPO / "fixtures" / "plan" / "ci-lanes.yml").read_text(encoding="utf-8")
BASE_FILES = {
    ".github/ci-lanes.yml": LANES,
    "src/lib.rs": "pub fn f() {}\n",
    "docs/a.md": "# a\n",
    "schemas/event.json": '{"type": "object"}\n',
    "CHANGELOG.md": "# Changelog\n",
}
# Routing outputs plan.yml wrote before v2 (docs/plan.md#runners); no scenario may see one.
REMOVED_OUTPUTS = (
    "route-light",
    "route-heavy",
    "route-reason",
    "n-light",
    "n-heavy",
    "min-idle-light",
    "min-idle-heavy",
    "fallback-light",
    "fallback-heavy",
    "selector-light",
    "selector-heavy",
    "runs-on-light",
    "runs-on-heavy",
    "trusted",
    "blacksmith",
)
ORG_PUBLIC = {"private": False, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"}


@dataclass
class Scenario:
    name: str
    event: str
    change: dict[str, str | None]  # path -> new content, None deletes
    expect: dict[str, str]
    payload: dict = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    repository: dict = field(default_factory=lambda: dict(ORG_PUBLIC))
    fails_with: str = ""  # a substring of the ::error:: line when plan must fail
    checkout_pr_head: bool = False  # a pull_request run whose checkout is the PR head, not the merge commit
    exact_head: bool = False  # the same, with the PR head in the payload: plan diffs from its merge base with the PR base
    second_change: dict[str, str | None] = field(default_factory=dict)  # a second PR commit, after `change`
    main_change: dict[str, str | None] = field(default_factory=dict)  # a commit only on main, after the PR branched
    shallow: bool = False  # the checkout is a depth-1 clone of the PR head, so no merge base exists
    warns_with: str = ""  # a substring of a ::warning:: line plan must print
    prints: str = ""  # a substring of another line plan must print


def pr(
    ref: str = "feature",
    author: str = "someone",
    head_repo: str = "ciwf/fixture",
    labels: tuple[str, ...] = (),
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
) -> dict:
    return {
        "pull_request": {
            "head": {"ref": ref, "repo": {"full_name": head_repo}},
            "user": {"login": author},
            "state": state,
            "draft": draft,
            "merged": merged,
            "labels": [{"name": n} for n in labels],
        }
    }


ZERO = "0" * 40
# Inline lanes for the tier scenarios (docs/test-tiers.md): T1 only, T1 and T2 (no tier), T2 only, T3.
TIER_LANES = json.dumps(
    {
        "lanes": {
            "lint": {"tier": "pr"},
            "unit": {},
            "integration": {"tier": "queue"},
            "fuzz": {"tier": "heavy", "class": "heavy"},
        },
        "force": {"schedule": "all", "workflow_dispatch": "all"},
    }
)

# Inline lanes for the stage scenarios (docs/test-tiers.md#stages): two fast lanes, two slow ones.
STAGE_LANES = json.dumps(
    {
        "lanes": {
            "lint": {"tier": "pr"},
            "unit": {"stage": "fast"},
            "integration": {"tier": "queue", "stage": "slow", "class": "heavy", "jobs": 2},
            "fuzz": {"tier": "heavy", "class": "heavy", "stage": "slow"},
        },
    }
)


# Inline lanes for the path scenarios: a later !glob excludes, a later glob includes again, `**/` spans
# directories, `{a,b}` alternates, a glob without a slash matches at the root only, `dir/**` is the contents.
GLOB_LANES = json.dumps(
    {
        "lanes": {
            "excluded": {"paths": ["docs/**", "!docs/a.md"]},
            "reincluded": {"paths": ["docs/**", "!docs/a.md", "docs/a.md"]},
            "any-dir": {"paths": ["**/CHANGELOG.md"]},
            "braces": {"paths": ["**/*.{rs,toml}"]},
            "root-only": {"paths": ["*.md"]},
            "contents": {"paths": ["src/**"]},
            "only-excluded": {"paths": ["!docs/**"]},
        }
    }
)


# Inline lanes for the exclude-list form: `paths-ignore` runs the lane for any changed path its globs do not
# match, so a path nobody listed (a new directory, a dotfile) runs it.
IGNORE_LANES = json.dumps({"lanes": {"app": {"paths-ignore": ["docs/**", "**/*.md"]}, "docs": {"paths": ["docs/**", "**/*.md"]}}})


def lanes(**values: bool) -> str:
    return json.dumps(values, separators=(",", ":"))


# Inline lanes for the single-lane fast path: one path-filtered lane whose job is its own gate.
SINGLE_LANE = json.dumps({"lanes": {"rust": {"paths": ["src/**", "Cargo.*"]}}})

# Inline lanes for the force scenarios: a PR-tier lane, a PR-only lane and a path-filtered lane.
FORCE_LANES = json.dumps(
    {
        "lanes": {
            "lint": {"tier": "pr"},
            "title": {"events": ["pull_request"]},
            "rust": {"paths": ["src/**"]},
        }
    }
)


# Inline lanes for the heavy force scenarios: a path-filtered lane, a heavy-tier lane and a `heavy: true` lane.
HEAVY_FORCE_LANES = json.dumps(
    {
        "lanes": {
            "lint": {"paths": ["src/**"]},
            "fuzz": {"tier": "heavy"},
            "soak": {"heavy": True},
            "nightly": {"tier": "heavy", "events": ["schedule"]},
        },
        "force": {"push": "all", "merge_group": "all"},
    }
)


# A `heavy: true` contracts lane under `force: all`, with a JSON Schema kind that the queue requires.
LEGACY_CONTRACTS_LANE_FORCE_ALL = json.dumps(
    {
        "lanes": {"contracts": {"heavy": True}},
        "force": {"merge_group": "all", "push": "all"},
        "contracts": {"kinds": {"jsonschema": {"paths": ["schemas/**/*.json"]}}},
    }
)


# Inline lanes for the glob translations (docs/plan.md#the-lane-file): picomatch, the matcher of
# dorny/paths-filter, reads these differently from the lane file, so ciwf.plan rewrites them.
TRANSLATED_GLOB_LANES = json.dumps(
    {
        "lanes": {
            "inside-segment": {"paths": ["**.md"]},
            "bracket": {"paths": ["app/[id]/**"]},
            "literal-specials": {"paths": ["a+b/(c)/**"]},
            "dot-slash": {"paths": ["./README.md"]},
            "one-piece-braces": {"paths": ["{docs}/**"]},
            "name-prefix": {"paths": ["docs**"]},
        }
    }
)


# Inline lanes for the globs picomatch reads differently from the lane file even after rewriting the
# punctuation: literal brace pieces (`|`, `..`), `?` on a character outside the BMP, and a run of stars.
LITERAL_PIECE_LANES = json.dumps(
    {
        "lanes": {
            "pipe-piece": {"paths": ["x/{a|b,c}"]},
            "range-piece": {"paths": ["{a..z,x}"]},
            "one-character": {"paths": [".config/?"]},
            "three-stars": {"paths": ["docs/***/index.md"]},
        }
    }
)


def literal_piece_expect(**values: bool) -> dict[str, str]:
    return {"lanes": json.dumps(values, separators=(",", ":"))}


SCENARIOS = [
    Scenario(
        "pull_request-docs",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {
            "lanes": lanes(lint=True, rust=False, docs=True, fuzz=False, image=False, contracts=False),
            "heavy": "false",
            "contracts-present": '["jsonschema"]',
            "contracts-required": "[]",
            "contracts-skippable": "true",
            "profile": "public",
        },
        payload=pr(),
    ),
    # A run on a merged PR (docs/plan.md#merged-pull-requests). The checkout is the base branch: HEAD is
    # no merge commit, and no lane runs. A PR closed without a merge plans as an open one: it can reopen.
    Scenario(
        "merged-pull_request-plans-no-lane",
        "pull_request",
        {},
        {
            "lanes": lanes(lint=False, rust=False, docs=False, fuzz=False, image=False, contracts=False),
            "heavy": "false",
            "tiers": "[]",
            "release-pr": "false",
            "base-sha": "",
            "contracts-present": '["jsonschema"]',
            "contracts-required": "[]",
            "contracts-skippable": "true",
        },
        payload=pr(state="closed", merged=True),
    ),
    Scenario(
        "closed-unmerged-pull_request-plans-its-changes",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"lanes": lanes(lint=True, rust=True, docs=False, fuzz=False, image=False, contracts=False)},
        payload=pr(state="closed"),
    ),
    Scenario(
        "merged-release-pull_request-runs-no-heavy-tier",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.0.0\n"},
        {
            "lanes": lanes(lint=False, rust=False, docs=False, fuzz=False, image=False, contracts=False),
            "heavy": "false",
            "release-pr": "false",
        },
        payload=pr(ref="release-please--branches--main", author="app[bot]", state="closed", merged=True),
        env={"CIWF_BOT_LOGIN": "app[bot]"},
    ),
    Scenario(
        "closed-unmerged-release-pull_request-keeps-the-heavy-tier",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.0.0\n"},
        {"heavy": "true", "release-pr": "true"},
        payload=pr(ref="release-please--branches--main", author="app[bot]", state="closed"),
        env={"CIWF_BOT_LOGIN": "app[bot]"},
    ),
    Scenario(
        "paths-excluded-and-reincluded",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {
            "lanes": json.dumps(
                {
                    "excluded": False,
                    "reincluded": True,
                    "any-dir": False,
                    "braces": False,
                    "root-only": False,
                    "contents": False,
                    "only-excluded": False,
                },
                separators=(",", ":"),
            )
        },
        payload=pr(),
        env={"CIWF_LANES": GLOB_LANES},
    ),
    Scenario(
        "paths-ignore-docs-only",
        "pull_request",
        # One file per ignore glob: docs/logo.svg only matches docs/**, README.md only **/*.md.
        {"docs/logo.svg": "<svg/>\n", "README.md": "# readme\n"},
        {"lanes": lanes(app=False, docs=True)},
        payload=pr(),
        env={"CIWF_LANES": IGNORE_LANES},
    ),
    Scenario(
        "paths-ignore-new-directory",
        "pull_request",
        {"tools/new/run.sh": "echo\n"},
        {"lanes": lanes(app=True, docs=False)},
        payload=pr(),
        env={"CIWF_LANES": IGNORE_LANES},
    ),
    Scenario(
        "paths-ignore-root-dotfile",
        "pull_request",
        {".editorconfig": "root = true\n"},
        {"lanes": lanes(app=True, docs=False)},
        payload=pr(),
        env={"CIWF_LANES": IGNORE_LANES},
    ),
    Scenario(
        "paths-dirs-braces-and-root",
        "pull_request",
        {
            "docs/b.md": "# b\n",
            "crates/x/CHANGELOG.md": "# x\n",
            "crates/x/Cargo.toml": "[package]\n",
            "README.md": "# readme\n",
            "src/deep/mod.rs": "mod m;\n",
        },
        {
            "lanes": json.dumps(
                {
                    "excluded": True,
                    "reincluded": True,
                    "any-dir": True,
                    "braces": True,
                    "root-only": True,
                    "contents": True,
                    "only-excluded": False,
                },
                separators=(",", ":"),
            )
        },
        payload=pr(),
        env={"CIWF_LANES": GLOB_LANES},
    ),
    Scenario(
        "paths-root-glob-misses-a-subdirectory",
        "pull_request",
        {"docs/b.md": "# b\n", "crates/x/lib.py": "x = 1\n"},
        {
            "lanes": json.dumps(
                {
                    "excluded": True,
                    "reincluded": True,
                    "any-dir": False,
                    "braces": False,
                    "root-only": False,
                    "contents": False,
                    "only-excluded": False,
                },
                separators=(",", ":"),
            )
        },
        payload=pr(),
        env={"CIWF_LANES": GLOB_LANES},
    ),
    Scenario(
        "paths-translated-globs-hit",
        "pull_request",
        {"docs/x/a.md": "# x\n", "app/[id]/page.tsx": "x\n", "a+b/(c)/f.txt": "x\n"},
        {
            "lanes": json.dumps(
                {
                    "inside-segment": True,
                    "bracket": True,
                    "literal-specials": True,
                    "dot-slash": False,
                    "one-piece-braces": True,
                    "name-prefix": True,
                },
                separators=(",", ":"),
            )
        },
        payload=pr(),
        env={"CIWF_LANES": TRANSLATED_GLOB_LANES},
    ),
    Scenario(
        "paths-translated-globs-miss",
        "pull_request",
        {"app/i/page.tsx": "x\n", "a+b/c/f.txt": "x\n", "README.md": "# r\n"},
        {
            "lanes": json.dumps(
                {
                    "inside-segment": True,
                    "bracket": False,
                    "literal-specials": False,
                    "dot-slash": False,
                    "one-piece-braces": False,
                    "name-prefix": False,
                },
                separators=(",", ":"),
            )
        },
        payload=pr(),
        env={"CIWF_LANES": TRANSLATED_GLOB_LANES},
    ),
    Scenario(
        "paths-literal-brace-pieces-and-wide-characters-hit",
        "pull_request",
        {"x/a|b": "x\n", ".config/\U0001f600": "x\n", "docs/api/index.md": "x\n"},
        literal_piece_expect(**{"pipe-piece": True, "range-piece": False, "one-character": True, "three-stars": True}),
        payload=pr(),
        env={"CIWF_LANES": LITERAL_PIECE_LANES},
    ),
    Scenario(
        "paths-literal-brace-pieces-and-wide-characters-miss",
        "pull_request",
        {"x/a": "x\n", "a": "x\n", ".config/ab": "x\n", "docs/index.md": "x\n"},
        literal_piece_expect(**{"pipe-piece": False, "range-piece": False, "one-character": False, "three-stars": False}),
        payload=pr(),
        env={"CIWF_LANES": LITERAL_PIECE_LANES},
    ),
    Scenario(
        "paths-range-piece-is-literal",
        "pull_request",
        {"a..z": "x\n"},
        literal_piece_expect(**{"pipe-piece": False, "range-piece": True, "one-character": False, "three-stars": False}),
        payload=pr(),
        env={"CIWF_LANES": LITERAL_PIECE_LANES},
    ),
    Scenario(
        "push-forced-has-no-diff",
        "push",
        {"src/lib.rs": "pub fn g() {}\n"},
        {
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=False, image=True, contracts=True),
            "base-sha": "",
        },
        payload={"before": "@base", "ref": "refs/heads/main", "forced": True},
    ),
    Scenario(
        "pull_request-schema-deleted",
        "pull_request",
        {"schemas/event.json": None},
        {
            "lanes": lanes(lint=True, rust=False, docs=False, fuzz=False, image=False, contracts=True),
            "contracts-present": '["jsonschema"]',
            "contracts-required": '["jsonschema"]',
            "contracts-skippable": "false",
        },
        payload=pr(),
    ),
    Scenario(
        "pull_request-release",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {
            "release-pr": "true",
            "heavy": "true",
            "heavy-reason": "release PR",
            "lanes": lanes(lint=True, rust=False, docs=False, fuzz=True, image=False, contracts=True),
        },
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]"},
    ),
    Scenario(
        "pull_request-release-files-exclude",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n", "docs/a.md": "# a, changed\n"},
        {"release-pr": "true", "lanes": lanes(lint=True, rust=False, docs=False, fuzz=False, image=False, contracts=True)},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={
            "CIWF_BOT_LOGIN": "ciwf-release[bot]",
            "CIWF_RELEASE_PR_FILES": '["CHANGELOG.md","docs/**","!docs/b.md"]',
            "CIWF_RELEASE_PR_HEAVY": "false",
        },
    ),
    Scenario(
        "pull_request-release-files-excluded-path-changed",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n", "docs/b.md": "# b\n"},
        {"release-pr": "false", "lanes": lanes(lint=True, rust=False, docs=True, fuzz=False, image=False, contracts=True)},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={
            "CIWF_BOT_LOGIN": "ciwf-release[bot]",
            "CIWF_RELEASE_PR_FILES": '["CHANGELOG.md","docs/**","!docs/b.md"]',
            "CIWF_RELEASE_PR_HEAVY": "false",
        },
    ),
    Scenario(
        "pull_request-release-heavy-off",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {
            "release-pr": "true",
            "heavy": "false",
            "lanes": lanes(lint=True, rust=False, docs=False, fuzz=False, image=False, contracts=True),
        },
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]", "CIWF_RELEASE_PR_HEAVY": "false"},
    ),
    Scenario(
        "pull_request-release-wrong-author",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"release-pr": "false", "lanes": lanes(lint=True, rust=False, docs=False, fuzz=False, image=False, contracts=False)},
        payload=pr(ref="release-please--branches--main", author="someone"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]"},
    ),
    Scenario(
        "pull_request-no-merge-queue",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {"heavy": "false", "lanes": lanes(lint=True, rust=False, docs=True, fuzz=False, image=False, contracts=False)},
        payload=pr(),
        env={"CIWF_MERGE_QUEUE": "false"},
    ),
    Scenario(
        "pull_request-no-merge-queue-heavy-queue",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {"heavy": "true", "lanes": lanes(lint=True, rust=False, docs=True, fuzz=True, image=False, contracts=False)},
        payload=pr(),
        env={"CIWF_MERGE_QUEUE": "false", "CIWF_HEAVY_EVENTS": '["merge_group","schedule","workflow_dispatch"]'},
    ),
    Scenario(
        "pull_request-heavy-label",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {
            "heavy": "true",
            "heavy-reason": "label ci:heavy",
            "tiers": '["pr", "heavy"]',
            "lanes": lanes(lint=True, rust=False, docs=True, fuzz=True, image=False, contracts=False),
        },
        payload=pr(labels=("bug", "ci:heavy")),
    ),
    Scenario(
        "pull_request-other-label",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {
            "heavy": "false",
            "tiers": '["pr"]',
            "lanes": lanes(lint=True, rust=False, docs=True, fuzz=False, image=False, contracts=False),
        },
        payload=pr(labels=("bug",)),
    ),
    Scenario(
        "merge_group-rust",
        "merge_group",
        {"src/lib.rs": "pub fn g() {}\n"},
        {
            # The queue runs every lane its tiers allow, whatever its paths (DEFAULT_QUEUE_FORCE).
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=False, image=True, contracts=True),
            "heavy": "false",
            "tiers": '["queue"]',
            "contracts-required": '["jsonschema"]',
        },
        payload={
            "merge_group": {"base_sha": "@base", "head_sha": "@head", "head_ref": "refs/heads/gh-readonly-queue/main/pr-1-x"}
        },
    ),
    Scenario(
        "push-main",
        "push",
        {"docs/a.md": "# pushed\n"},
        {
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=False, image=False, contracts=False),
            "heavy": "false",
        },
        payload={"before": "@base", "ref": "refs/heads/main"},
    ),
    Scenario(
        "schedule",
        "schedule",
        {},
        {
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=True, image=True, contracts=True),
            "heavy": "true",
            "base-sha": "",
            "contracts-required": '["jsonschema"]',
        },
    ),
    Scenario(
        "schedule-unchanged",
        "schedule",
        {},
        {
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=False, image=True, contracts=True),
            "heavy": "false",
            "heavy-reason": "schedule: nightly-since found the head tested within its window (its step summary says why)",
        },
        env={"CIWF_NIGHTLY_CHANGED": "false"},
    ),
    Scenario(
        "schedule-changed",
        "schedule",
        {},
        {"heavy": "true", "heavy-reason": "schedule: nightly-since asked for a run (its step summary says why)"},
        env={"CIWF_NIGHTLY_CHANGED": "true"},
    ),
    Scenario(
        "schedule-nightly-changed-bad",
        "schedule",
        {},
        {},
        env={"CIWF_NIGHTLY_CHANGED": "maybe"},
        fails_with="nightly-changed must be true, false or empty",
    ),
    Scenario(
        "workflow_dispatch",
        "workflow_dispatch",
        {},
        {"heavy": "true", "heavy-reason": "workflow_dispatch is a heavy event", "tiers": '["pr", "queue", "heavy"]'},
        env={"CIWF_NIGHTLY_CHANGED": "false"},
    ),
    Scenario(
        "push-rc-tag",
        "push",
        {},
        {"heavy": "true", "heavy-reason": "release-candidate tag v1.2.0-rc.1", "base-sha": ""},
        payload={"ref": "refs/tags/v1.2.0-rc.1", "before": ZERO},
    ),
    Scenario(
        "push-rc-legacy-tag",
        "push",
        {},
        {"heavy": "true", "base-sha": ""},
        payload={"ref": "refs/tags/rc/lib-v0.3.0-rc.2", "before": ZERO},
    ),
    Scenario(
        "push-rc-tag-custom-glob-matches-without-a-slash",
        "push",
        {},
        {"heavy": "true", "base-sha": ""},
        payload={"ref": "refs/tags/v1.0-rc.1", "before": ZERO},
        env={"CIWF_HEAVY_TAGS": '["**/*-rc.*"]'},
    ),
    Scenario(
        "push-tag-custom-glob-with-an-exclude",
        "push",
        {},
        {"heavy": "false", "base-sha": ""},
        payload={"ref": "refs/tags/test/rc.1", "before": ZERO},
        env={"CIWF_HEAVY_TAGS": '["**","!test/**"]'},
    ),
    Scenario(
        "push-stable-tag",
        "push",
        {},
        {"heavy": "false", "base-sha": ""},
        payload={"ref": "refs/tags/v1.2.0", "before": ZERO},
    ),
    Scenario(
        "merge_group-heavy-listed",
        "merge_group",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"heavy": "true", "tiers": '["queue", "heavy"]'},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_HEAVY_EVENTS": '["merge_group","schedule","workflow_dispatch"]'},
    ),
    Scenario(
        "tier-pull_request",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {
            "tiers": '["pr"]',
            "lanes": json.dumps({"lint": True, "unit": True, "integration": False, "fuzz": False}, separators=(",", ":")),
        },
        payload=pr(),
        env={"CIWF_LANES": TIER_LANES},
    ),
    Scenario(
        "tier-pull_request-no-merge-queue",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {
            "tiers": '["pr", "queue"]',
            "lanes": json.dumps({"lint": True, "unit": True, "integration": True, "fuzz": False}, separators=(",", ":")),
        },
        payload=pr(),
        env={"CIWF_LANES": TIER_LANES, "CIWF_MERGE_QUEUE": "false"},
    ),
    Scenario(
        "tier-merge_group",
        "merge_group",
        {"docs/a.md": "# b\n"},
        {
            "tiers": '["queue"]',
            "lanes": json.dumps({"lint": False, "unit": True, "integration": True, "fuzz": False}, separators=(",", ":")),
        },
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": TIER_LANES},
    ),
    Scenario(
        "stage-merge_group",
        "merge_group",
        {"docs/a.md": "# b\n"},
        {
            "stages": json.dumps({"lint": "fast", "unit": "fast", "integration": "slow", "fuzz": "slow"}, separators=(",", ":")),
            "staged": "true",
            "lanes": json.dumps({"lint": False, "unit": True, "integration": True, "fuzz": False}, separators=(",", ":")),
        },
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": STAGE_LANES},
    ),
    Scenario(
        "stage-none-without-the-key",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {
            "stages": json.dumps({"lint": "fast", "unit": "fast", "integration": "fast", "fuzz": "fast"}, separators=(",", ":")),
            "staged": "false",
        },
        payload=pr(),
        env={"CIWF_LANES": TIER_LANES},
    ),
    Scenario(
        "tier-schedule-unchanged-forced",
        "schedule",
        {},
        {"lanes": json.dumps({"lint": True, "unit": True, "integration": True, "fuzz": False}, separators=(",", ":"))},
        env={"CIWF_LANES": TIER_LANES, "CIWF_NIGHTLY_CHANGED": "false"},
    ),
    # force (docs/plan.md#which-lanes-run): the queue runs the full suite by default, and a lane the lane
    # file forces runs whatever its paths, tiers and events say.
    Scenario(
        "force-queue-default-overrides-paths",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(rust=True, unit=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={
            "CIWF_LANES": json.dumps(
                {"lanes": {"rust": {"paths": ["src/**"]}, "unit": {"paths": ["src/**"]}}, "force": {"push": ["rust"]}}
            )
        },
    ),
    Scenario(
        "force-queue-default-keeps-tiers-and-events",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(lint=False, title=False, rust=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": FORCE_LANES},
    ),
    Scenario(
        "force-queue-opt-out",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(rust=False)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": json.dumps({"lanes": {"rust": {"paths": ["src/**"]}}, "force": {"merge_group": []}})},
    ),
    Scenario(
        "force-all-overrides-tiers-and-events",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(lint=True, title=True, rust=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": json.dumps({**json.loads(FORCE_LANES), "force": {"merge_group": "all"}})},
    ),
    Scenario(
        "force-list-equals-all",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(lint=True, title=True, rust=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": json.dumps({**json.loads(FORCE_LANES), "force": {"merge_group": ["lint", "title", "rust"]}})},
    ),
    Scenario(
        "force-queue-default-keeps-a-legacy-heavy-lane-off",
        "merge_group",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"heavy": "false", "lanes": lanes(lint=True, fuzz=False)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": json.dumps({"lanes": {"lint": {}, "fuzz": {"heavy": True}}})},
    ),
    Scenario(
        "force-keeps-a-forced-contracts-lane-on",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"contracts-required": "[]", "lanes": lanes(contracts=True)},
        payload=pr(),
        env={"CIWF_LANES": json.dumps({"lanes": {"contracts": {}}, "force": {"pull_request": "all"}}), "CIWF_CONTRACTS": "none"},
    ),
    Scenario(
        "force-all-leaves-a-heavy-contracts-lane-to-the-contracts-plan",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"contracts-required": "[]", "lanes": lanes(contracts=False)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={
            "CIWF_LANES": json.dumps({"lanes": {"contracts": {"tier": ["queue", "heavy"]}}, "force": {"merge_group": "all"}}),
            "CIWF_CONTRACTS": "none",
        },
        prints="force.merge_group: all does not force heavy lanes, and these stay off: contracts",
    ),
    Scenario(
        "force-list-keeps-a-named-heavy-contracts-lane-on",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"contracts-required": "[]", "lanes": lanes(contracts=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={
            "CIWF_LANES": json.dumps(
                {"lanes": {"contracts": {"tier": ["queue", "heavy"]}}, "force": {"merge_group": ["contracts"]}}
            ),
            "CIWF_CONTRACTS": "none",
        },
    ),
    Scenario(
        "force-null-is-refused",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {},
        payload=pr(),
        env={"CIWF_LANES": json.dumps({"lanes": {"lint": {}}, "force": None})},
        fails_with="force must map an event to 'all' or a list of lanes",
    ),
    Scenario(
        "force-overrides-the-release-pr-lanes",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"release-pr": "true", "lanes": lanes(lint=True, rust=True)},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={
            "CIWF_BOT_LOGIN": "ciwf-release[bot]",
            "CIWF_LANES": json.dumps({"lanes": {"lint": {}, "rust": {"paths": ["src/**"]}}, "force": {"pull_request": ["rust"]}}),
        },
    ),
    Scenario(
        "legacy-heavy-with-paths-workflow_dispatch",
        "workflow_dispatch",
        {},
        {"heavy": "true", "lanes": json.dumps({"fuzz": True}, separators=(",", ":"))},
        env={"CIWF_LANES": json.dumps({"lanes": {"fuzz": {"heavy": True, "paths": ["src/**"]}}, "force": {}})},
    ),
    Scenario(
        "legacy-heavy-with-paths-label-no-match",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {"heavy": "true", "lanes": json.dumps({"fuzz": False}, separators=(",", ":"))},
        payload=pr(labels=("ci:heavy",)),
        env={"CIWF_LANES": json.dumps({"lanes": {"fuzz": {"heavy": True, "paths": ["src/**"]}}})},
    ),
    Scenario(
        "release-pr-custom-head-ref",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"release-pr": "true", "heavy": "true", "heavy-reason": "release PR"},
        payload=pr(ref="releases/next", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]", "CIWF_RELEASE_PR_HEAD_REF": "releases/*"},
    ),
    Scenario(
        "contracts-lane-honors-its-tier",
        "pull_request",
        {"schemas/event.json": '{"type": "array"}\n'},
        {"contracts-required": '["jsonschema"]', "lanes": json.dumps({"contracts": False}, separators=(",", ":"))},
        payload=pr(),
        env={
            "CIWF_LANES": json.dumps(
                {
                    "lanes": {"contracts": {"tier": "queue"}},
                    "contracts": {"kinds": {"jsonschema": {"paths": ["schemas/**/*.json"]}}},
                }
            )
        },
    ),
    Scenario(
        "legacy-heavy-release-pr-stays-off",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"heavy": "true", "lanes": json.dumps({"lint": True, "fuzz": False}, separators=(",", ":"))},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]", "CIWF_LANES": json.dumps({"lanes": {"lint": {}, "fuzz": {"heavy": True}}})},
    ),
    Scenario(
        "force-all-on-push-skips-heavy",
        "push",
        {"docs/a.md": "# pushed\n"},
        {"heavy": "false", "lanes": lanes(lint=True, fuzz=False, soak=False, nightly=False)},
        payload={"before": "@base", "ref": "refs/heads/main"},
        env={"CIWF_LANES": HEAVY_FORCE_LANES},
    ),
    Scenario(
        "force-all-on-merge_group-skips-heavy",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"heavy": "false", "lanes": lanes(lint=True, fuzz=False, soak=False, nightly=False)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": HEAVY_FORCE_LANES},
    ),
    Scenario(
        "force-all-on-rc-tag-leaves-heavy-to-its-events",
        "push",
        {},
        {"heavy": "true", "lanes": lanes(lint=True, fuzz=True, soak=False, nightly=False), "base-sha": ""},
        payload={"ref": "refs/tags/v1.2.0-rc.1", "before": ZERO},
        env={"CIWF_LANES": HEAVY_FORCE_LANES},
    ),
    Scenario(
        "force-list-on-push-keeps-a-named-heavy-lane",
        "push",
        {"docs/a.md": "# pushed\n"},
        {"heavy": "false", "lanes": lanes(lint=False, fuzz=True, soak=True, nightly=False)},
        payload={"before": "@base", "ref": "refs/heads/main"},
        env={
            "CIWF_LANES": json.dumps(
                {**json.loads(HEAVY_FORCE_LANES), "force": {"push": ["fuzz", "soak"]}},
            )
        },
    ),
    Scenario(
        "legacy-heavy-unchanged-nightly-default-force",
        "schedule",
        {},
        {"heavy": "false", "lanes": json.dumps({"lint": True, "fuzz": False}, separators=(",", ":"))},
        env={"CIWF_LANES": json.dumps({"lanes": {"lint": {}, "fuzz": {"heavy": True}}}), "CIWF_NIGHTLY_CHANGED": "false"},
    ),
    Scenario(
        "legacy-heavy-contracts-lane-follows-the-contracts-plan",
        "push",
        {"docs/a.md": "# pushed\n"},
        {"contracts-required": "[]", "lanes": json.dumps({"contracts": False}, separators=(",", ":"))},
        payload={"before": "@base", "ref": "refs/heads/main"},
        env={"CIWF_LANES": json.dumps({"lanes": {"contracts": {"heavy": True}}}), "CIWF_CONTRACTS": "none"},
    ),
    Scenario(
        "legacy-contract-queue",
        "merge_group",
        {"docs/a.md": "# changed\n"},
        {"heavy": "false", "contracts-required": json.dumps(["jsonschema"]), "lanes": lanes(contracts=False)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": LEGACY_CONTRACTS_LANE_FORCE_ALL},
    ),
    Scenario(
        "legacy-contract-rc-tag",
        "push",
        {},
        {"heavy": "true", "contracts-required": json.dumps(["jsonschema"]), "lanes": lanes(contracts=False), "base-sha": ""},
        payload={"ref": "refs/tags/v1.2.0-rc.1", "before": ZERO},
        env={"CIWF_LANES": LEGACY_CONTRACTS_LANE_FORCE_ALL},
    ),
    Scenario(
        "legacy-contract-queue-named",
        "merge_group",
        {"docs/a.md": "# changed\n"},
        {"heavy": "false", "lanes": lanes(contracts=True)},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": json.dumps({**json.loads(LEGACY_CONTRACTS_LANE_FORCE_ALL), "force": {"merge_group": ["contracts"]}})},
    ),
    Scenario(
        "legacy-heavy-contracts-lane-unchanged-nightly",
        "schedule",
        {},
        {"contracts-required": '["jsonschema"]', "lanes": json.dumps({"contracts": False}, separators=(",", ":"))},
        env={
            "CIWF_LANES": json.dumps(
                {
                    "lanes": {"contracts": {"heavy": True}},
                    "force": {},
                    "contracts": {"kinds": {"jsonschema": {"paths": ["schemas/**/*.json"]}}},
                }
            ),
            "CIWF_NIGHTLY_CHANGED": "false",
        },
    ),
    Scenario(
        "pull_request-heavy-label-any-case",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {"heavy": "true", "heavy-reason": "label ci:heavy"},
        payload=pr(labels=("CI:Heavy",)),
    ),
    Scenario(
        "release-pr-head-ref-character-class",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"release-pr": "true", "heavy": "true"},
        payload=pr(ref="releases/1", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]", "CIWF_RELEASE_PR_HEAD_REF": "releases/[0-9]*"},
    ),
    Scenario(
        "tier-heavy-with-paths-refused",
        "schedule",
        {},
        {},
        env={"CIWF_LANES": json.dumps({"lanes": {"fuzz": {"tier": "heavy", "paths": ["src/**"]}}})},
        fails_with="a heavy-tier lane takes no paths",
    ),
    Scenario(
        "tier-unknown-refused",
        "schedule",
        {},
        {},
        env={"CIWF_LANES": json.dumps({"lanes": {"x": {"tier": "nightly"}}})},
        fails_with="lanes.x.tier: nightly unknown",
    ),
    Scenario(
        "tier-heavy-conflict-refused",
        "schedule",
        {},
        {},
        env={"CIWF_LANES": json.dumps({"lanes": {"x": {"tier": "pr", "heavy": True}}})},
        fails_with="heavy: true conflicts with tier pr",
    ),
    Scenario(
        "profile-private-org",
        "schedule",
        {},
        {"profile": "private-free"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
    ),
    Scenario(
        "pull_request-release-no-bot-login",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {"release-pr": "false", "lanes": lanes(lint=True, rust=False, docs=False, fuzz=False, image=False, contracts=False)},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
    ),
    Scenario(
        "pull_request-release-unknown-lane",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {},
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]", "CIWF_RELEASE_PR_LANES": '["lnit"]'},
        fails_with="release-pr-lanes: unknown lanes lnit",
    ),
    Scenario(
        "pull_request-head-checkout-refused",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {},
        payload=pr(),
        fails_with="needs the merge commit of the PR into its base",
        checkout_pr_head=True,
    ),
    # Two PR commits (docs in the first, src in the second) and a schemas change only on main: the merge
    # base selects docs, rust and not schemas. HEAD^1 would miss docs; the moved base tip would select schemas.
    Scenario(
        "pull_request-exact-head",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": '{"docs":true,"rust":true,"schemas":false}'},
        payload=pr(),
        env={
            "CIWF_LANES": json.dumps(
                {"lanes": {"docs": {"paths": ["docs/**"]}, "rust": {"paths": ["src/**"]}, "schemas": {"paths": ["schemas/**"]}}}
            )
        },
        exact_head=True,
        second_change={"src/lib.rs": "pub fn f() { g() }\n"},
        main_change={"schemas/event.json": '{"type": "array"}\n'},
    ),
    # No merge base (a depth-1 checkout of the PR head): no diff, so every eligible lane runs, and a
    # release PR is not narrowed to the release files.
    Scenario(
        "pull_request-exact-head-shallow",
        "pull_request",
        {"CHANGELOG.md": "# Changelog\n\n## 1.1.0\n"},
        {
            "release-pr": "false",
            "base-sha": "",
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=True, image=True, contracts=True),
        },
        payload=pr(ref="release-please--branches--main", author="ciwf-release[bot]"),
        env={"CIWF_BOT_LOGIN": "ciwf-release[bot]"},
        exact_head=True,
        shallow=True,
        warns_with="no merge base",
    ),
    Scenario(
        "pull_request_target-refused",
        "pull_request_target",
        {"docs/a.md": "# b\n"},
        {},
        payload=pr(),
        fails_with="plan.yml does not plan pull_request_target runs",
    ),
    Scenario(
        "hosted-only-lane-with-a-class",
        "schedule",
        {},
        {"lane-class": '{"image":"hosted"}', "lanes": '{"image":true}'},
        env={"CIWF_LANES": json.dumps({"lanes": {"image": {"requires": ["docker"], "class": "light"}}})},
    ),
    # The single-lane fast path (docs/plan.md#single-lane-fast-path): the lane's own job runs the planner.
    Scenario(
        "single-lane-pull_request-runs",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"lanes": lanes(rust=True), "run": "true"},
        payload=pr(),
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust"},
    ),
    Scenario(
        "single-lane-pull_request-docs-skips",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(rust=False), "run": "false"},
        payload=pr(),
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust"},
    ),
    Scenario(
        "single-lane-merge_group-docs-runs-the-full-suite",
        "merge_group",
        {"docs/a.md": "# a, changed\n"},
        {"lanes": lanes(rust=True), "run": "true"},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust", "CIWF_MERGE_QUEUE": "true"},
    ),
    Scenario(
        "single-lane-without-lane-writes-no-run",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"lanes": lanes(rust=True), "run": ""},
        payload=pr(),
        env={"CIWF_LANES": SINGLE_LANE},
    ),
    Scenario(
        "single-lane-merged-pull_request-skips",
        "pull_request",
        {},
        {"lanes": lanes(rust=False), "run": "false"},
        payload=pr(state="closed", merged=True),
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust"},
    ),
    Scenario(
        "single-lane-closed-unmerged-pull_request-runs",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"lanes": lanes(rust=True), "run": "true"},
        payload=pr(state="closed"),
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust"},
    ),
    Scenario(
        "single-lane-unknown-lane",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {},
        payload=pr(),
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "unit"},
        fails_with="lane 'unit' is not in the lane file (lanes: rust)",
    ),
    Scenario(
        "single-lane-with-a-second-lane-fails",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {},
        payload=pr(),
        env={"CIWF_LANES": json.dumps({"lanes": {"rust": {"paths": ["src/**"]}, "lint": {}}}), "CIWF_LANE": "rust"},
        fails_with="lane 'rust' must be the only lane in the lane file, which also has lint",
    ),
    Scenario(
        "single-lane-draft-fails",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {},
        payload={"pull_request": {**pr()["pull_request"], "draft": True}},
        env={"CIWF_LANES": SINGLE_LANE, "CIWF_LANE": "rust"},
        fails_with="draft PR: CI did not run",
    ),
]


class PathsFilterUnavailable(Exception):
    """node or the pinned paths-filter is missing, so a scenario with a diff cannot run."""


class PathsFilterFailed(Exception):
    """paths-filter ran and exited nonzero: a broken diff or filter, which fails the scenario."""


def paths_filter_dist() -> Path:
    """dist/index.js of the paths-filter commit actions/plan pins (the one pin; Renovate bumps it)."""
    if shutil.which("node") is None:
        raise PathsFilterUnavailable("node is not on PATH")
    given = os.environ.get("CIWF_PATHS_FILTER_DIR")
    if given:
        return Path(given) / "dist" / "index.js"
    text = (REPO / "actions" / "plan" / "action.yml").read_text(encoding="utf-8")
    found = re.search(r"dorny/paths-filter@([0-9a-f]{40})", text)
    if not found:
        raise PathsFilterUnavailable("actions/plan pins no dorny/paths-filter commit")
    sha = found.group(1)
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ciwf" / f"paths-filter-{sha}"
    dist = cache / "dist" / "index.js"
    if not dist.is_file():
        tmp = Path(tempfile.mkdtemp(prefix="paths-filter-"))
        try:
            for cmd in (
                ["git", "init", "-q"],
                ["git", "fetch", "-q", "--depth=1", PATHS_FILTER_REPO, sha],
                ["git", "checkout", "-q", "FETCH_HEAD"],
            ):
                subprocess.run(cmd, cwd=tmp, check=True, capture_output=True)
            cache.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(cache, ignore_errors=True)
            shutil.copytree(tmp, cache, ignore=shutil.ignore_patterns(".git"))
        except (subprocess.CalledProcessError, OSError) as exc:
            raise PathsFilterUnavailable(f"cannot fetch dorny/paths-filter {sha}: {exc}") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return dist


def read_outputs(path: Path) -> dict[str, str]:
    """$GITHUB_OUTPUT: `name=value` lines, and `name<<DELIMITER` blocks (what @actions/core writes)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    lines = iter(path.read_text(encoding="utf-8").splitlines())
    for line in lines:
        if "<<" in line.split("=", 1)[0]:
            name, delimiter = line.split("<<", 1)
            out[name] = "\n".join(iter(lambda: next(lines), delimiter))
        elif "=" in line:
            name, value = line.split("=", 1)
            out[name] = value
    return out


def run_paths_filter(rendered: dict[str, str], root: Path, tmp: str, event: str, event_path: Path) -> dict[str, str]:
    """The paths-filter step of actions/plan: git only (token empty), every pattern of a filter must hold."""
    out_path = Path(tmp) / "filter-out"
    out_path.touch()  # the runner creates the file; paths-filter appends to it
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("INPUT_", "GITHUB_"))},
        "GITHUB_WORKSPACE": str(root),
        "GITHUB_EVENT_NAME": event,
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_OUTPUT": str(out_path),
        "GITHUB_REPOSITORY": "ciwf/fixture",
        "INPUT_FILTERS": rendered["filters"],
        "INPUT_BASE": rendered["base"],
        "INPUT_REF": rendered["ref"],
        "INPUT_TOKEN": "",
        "INPUT_LIST-FILES": "none",
        "INPUT_PREDICATE-QUANTIFIER": "every",
    }
    proc = subprocess.run(["node", str(paths_filter_dist())], cwd=root, env=env, capture_output=True, text=True, check=False)
    if proc.returncode:
        raise PathsFilterFailed(f"paths-filter exited {proc.returncode}: {proc.stdout[-600:]}{proc.stderr[-600:]}")
    return read_outputs(out_path)


def git(*args: str, cwd: Path) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "ciwf",
        "GIT_AUTHOR_EMAIL": "ciwf@example.invalid",
        "GIT_COMMITTER_NAME": "ciwf",
        "GIT_COMMITTER_EMAIL": "ciwf@example.invalid",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def write(root: Path, files: Mapping[str, str | None]) -> None:
    for rel, content in files.items():
        p = root / rel
        if content is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")


def build(sc: Scenario, root: Path) -> tuple[str, str]:
    """(base, head). A PR's head is a merge commit whose first parent is the base, as on GitHub."""
    git("init", "-q", "-b", "main", cwd=root)
    write(root, BASE_FILES)
    git("add", "-A", cwd=root)
    git("commit", "-q", "-m", "base", cwd=root)
    base = git("rev-parse", "HEAD", cwd=root)
    if not sc.change:
        return base, base
    if sc.event == "pull_request":
        git("checkout", "-q", "-b", "feature", cwd=root)
        write(root, sc.change)
        git("add", "-A", cwd=root)
        git("commit", "-q", "-m", "change", cwd=root)
        if sc.second_change:
            write(root, sc.second_change)
            git("add", "-A", cwd=root)
            git("commit", "-q", "-m", "second change", cwd=root)
        git("checkout", "-q", "main", cwd=root)
        write(root, sc.main_change)
        git("add", "-A", cwd=root)
        git("commit", "-q", "--allow-empty", "-m", "main moved on", cwd=root)
        moved = git("rev-parse", "HEAD", cwd=root)
        git("merge", "-q", "--no-ff", "-m", "merge", "feature", cwd=root)
        if sc.checkout_pr_head or sc.exact_head:
            git("checkout", "-q", "feature", cwd=root)
        return moved, git("rev-parse", "HEAD", cwd=root)
    write(root, sc.change)
    git("add", "-A", cwd=root)
    git("commit", "-q", "-m", "change", cwd=root)
    return base, git("rev-parse", "HEAD", cwd=root)


def resolve(value: dict, base: str, head: str) -> dict:
    return {k: resolve_one(v, base, head) for k, v in value.items()}


def resolve_one(value, base: str, head: str):
    if isinstance(value, dict):
        return {k: resolve_one(v, base, head) for k, v in value.items()}
    return {"@base": base, "@head": head}.get(value, value) if isinstance(value, str) else value


def plan_steps(sc: Scenario, root: Path, base: str, head: str, tmp: Path) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    """render, paths-filter and plan on a built history, as plan.yml runs them: the last process and its outputs."""
    payload = {**resolve(sc.payload, base, head), "repository": sc.repository}
    if sc.event == "pull_request":
        payload["pull_request"]["base"] = {"sha": base}
        payload["pull_request"]["head"]["sha"] = head if sc.exact_head else ""
    event_path = tmp / "event.json"
    event_path.write_text(json.dumps(payload), encoding="utf-8")
    out_path = tmp / "out"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("CIWF_", "GITHUB_"))},
        "PYTHONPATH": str(REPO / "scripts"),
        "GITHUB_WORKSPACE": str(root),
        "GITHUB_EVENT_NAME": sc.event,
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_OUTPUT": str(out_path),
        # actions/plan's queue-base step: the merge group's merge base with its base branch.
        **({"CIWF_MERGE_GROUP_BASE": base} if sc.event == "merge_group" else {}),
        **sc.env,
    }
    plan_cmd = [sys.executable, "-P", "-m", "ciwf.plan"]
    proc = subprocess.run([*plan_cmd, "render"], cwd=root, env=env, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        rendered = read_outputs(out_path)
        out_path.unlink()
        if rendered["diff"] == "true":
            env["CIWF_FILTER_OUTPUTS"] = json.dumps(run_paths_filter(rendered, root, str(tmp), sc.event, event_path))
        proc = subprocess.run(plan_cmd, cwd=root, env=env, capture_output=True, text=True, check=False)
    return proc, read_outputs(out_path)


def run(sc: Scenario) -> list[str]:
    """Problems with this scenario; empty when it passes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        root.mkdir()
        base, head = build(sc, root)
        if sc.shallow:
            clone = Path(tmp) / "shallow"
            git("clone", "-q", "--depth", "1", "--no-tags", "--branch", "feature", f"file://{root}", str(clone), cwd=root)
            root = clone
        try:
            proc, got = plan_steps(sc, root, base, head, Path(tmp))
        except PathsFilterFailed as exc:
            return [f"{sc.name}: {exc}"]
        if sc.fails_with:
            if proc.returncode == 0:
                return [f"{sc.name}: plan succeeded, expected an error with '{sc.fails_with}'"]
            return [] if sc.fails_with in proc.stdout else [f"{sc.name}: error lacks '{sc.fails_with}': {proc.stdout[-500:]}"]
        if proc.returncode:
            return [f"{sc.name}: plan failed: {proc.stdout[-800:]}{proc.stderr[-800:]}"]
        if sc.warns_with and not any(ln.startswith("::warning::") and sc.warns_with in ln for ln in proc.stdout.splitlines()):
            return [f"{sc.name}: plan printed no ::warning:: with '{sc.warns_with}': {proc.stdout[-500:]}"]
        if sc.prints and not any(sc.prints in ln for ln in proc.stdout.splitlines()):
            return [f"{sc.name}: plan printed no line with '{sc.prints}': {proc.stdout[-500:]}"]
        want = {**sc.expect}
        if sc.event in ("push", "merge_group") and "base-sha" not in want:
            want["base-sha"] = base
        if sc.exact_head and not sc.shallow:
            # The PR base moved on ("main moved on"), so the diff starts at the merge base, not at `base`.
            want["base-sha"] = git("merge-base", base, head, cwd=root)
        if "head-sha" not in want:
            want["head-sha"] = head
        found = [f"{sc.name}: {k} is {got.get(k)!r}, expected {v!r}" for k, v in want.items() if got.get(k) != v]
        # v2 removed routing: plan must not write any of its old routing outputs.
        return found + [f"{sc.name}: plan wrote the removed output {k}" for k in REMOVED_OUTPUTS if k in got]


def main(argv: list[str]) -> int:
    chosen = [s for s in SCENARIOS if not argv or any(s.name.startswith(a) for a in argv)]
    problems = []
    for sc in chosen:
        try:
            found = run(sc)
        except PathsFilterUnavailable as exc:
            found = [f"{sc.name}: {exc}"]
        print(f"{'FAIL' if found else 'pass'} {sc.name}")
        problems += found
    for p in problems:
        print(f"::error::{p}")
    print(f"{len(chosen) - len({p.split(':')[0] for p in problems})}/{len(chosen)} scenarios pass")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
