"""plan.yml's planner against real git histories, one scenario per event (docs/plan.md#self-test).

    python3 scripts/selftest_plan.py            # every scenario
    python3 scripts/selftest_plan.py push       # the scenarios whose name starts with push

Each scenario builds a repository in a temporary directory: a base commit on main and a head
commit (for a PR, the merge commit whose first parent is the base), writes the event payload,
runs `python -m ciwf.plan` the way plan.yml does, and compares the outputs it names. The lane file
is YAML, so yq converts it, as on ubuntu-latest. tests/test_plan.py runs the same scenarios.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LANES = (REPO / "fixtures" / "plan" / "ci-lanes.yml").read_text(encoding="utf-8")
BASE_FILES = {
    ".github/ci-lanes.yml": LANES,
    "src/lib.rs": "pub fn f() {}\n",
    "docs/a.md": "# a\n",
    "schemas/event.json": '{"type": "object"}\n',
    "CHANGELOG.md": "# Changelog\n",
}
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
    run_number: int = 2
    fails_with: str = ""  # a substring of the ::error:: line when plan must fail


SIX_AND_SIX = json.dumps({"lanes": {"small": {"class": "light", "jobs": 6}, "big": {"class": "heavy", "jobs": 6}}})


def pr(ref: str = "feature", author: str = "someone", head_repo: str = "ciwf/fixture", labels: tuple[str, ...] = ()) -> dict:
    return {
        "pull_request": {
            "head": {"ref": ref, "repo": {"full_name": head_repo}},
            "user": {"login": author},
            "draft": False,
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


def lanes(**values: bool) -> str:
    return json.dumps(values, separators=(",", ":"))


SCENARIOS = [
    Scenario(
        "pull_request-docs",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {
            "lanes": lanes(lint=True, rust=False, docs=True, fuzz=False, image=False, contracts=False),
            "heavy": "false",
            "n-light": "2",
            "n-heavy": "0",
            "route-light": "pool",
            "route-heavy": "hosted",
            "trusted": "true",
            "contracts-present": '["jsonschema"]',
            "contracts-required": "[]",
            "contracts-skippable": "true",
            "profile": "public",
        },
        payload=pr(),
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
        "pull_request-fork",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"trusted": "false", "n-heavy": "3", "route-light": "hosted", "route-heavy": "hosted"},
        payload=pr(head_repo="someone/fixture"),
    ),
    Scenario(
        "pull_request-dependabot",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {"trusted": "false", "route-heavy": "hosted"},
        payload=pr(author="dependabot[bot]"),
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
            "n-heavy": "1",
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
            "lanes": lanes(lint=True, rust=True, docs=False, fuzz=False, image=False, contracts=True),
            "heavy": "false",
            "tiers": '["queue"]',
            "n-light": "2",
            "n-heavy": "3",
            # A merge group can hold a fork PR, and plan reads no queue: hosted.
            "route-heavy": "hosted",
            "route-light": "hosted",
            "min-idle-heavy": "1",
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
            "n-heavy": "3",
        },
        payload={"before": "@base", "ref": "refs/heads/main"},
    ),
    Scenario(
        "dispatch-default-branch",
        "workflow_dispatch",
        {},
        {"trusted": "true", "route-heavy": "pool"},
        env={"GITHUB_REF": "refs/heads/main"},
    ),
    Scenario(
        # A dispatch on another branch can carry changes staged from a fork.
        "dispatch-other-branch",
        "workflow_dispatch",
        {},
        {"trusted": "false", "route-heavy": "hosted", "route-light": "hosted"},
        env={"GITHUB_REF": "refs/heads/staging"},
    ),
    Scenario(
        # Git allows trailing Unicode whitespace in a branch name; it must not read as the default branch.
        "dispatch-padded-ref",
        "workflow_dispatch",
        {},
        {"trusted": "false", "route-heavy": "hosted", "route-light": "hosted"},
        env={"GITHUB_REF": "refs/heads/main\u00a0"},
    ),
    Scenario(
        # A push to a merge queue branch carries the queue's commit, which can hold a fork PR.
        "push-queue-branch",
        "push",
        {"docs/a.md": "# pushed\n"},
        {"n-heavy": "3", "n-light": "2", "route-heavy": "hosted", "route-light": "hosted"},
        payload={"before": "@base", "ref": f"refs/heads/gh-readonly-queue/main/pr-3-{'a' * 40}"},
    ),
    Scenario(
        "schedule",
        "schedule",
        {},
        {
            "lanes": lanes(lint=True, rust=True, docs=True, fuzz=True, image=True, contracts=True),
            "heavy": "true",
            "n-light": "3",
            "n-heavy": "4",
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
            "heavy-reason": "schedule: no commit since the last successful nightly",
            "n-heavy": "3",
        },
        env={"CIWF_NIGHTLY_CHANGED": "false"},
    ),
    Scenario(
        "schedule-changed",
        "schedule",
        {},
        {"heavy": "true", "heavy-reason": "schedule: new commits since the last successful nightly", "n-heavy": "4"},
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
        {"heavy": "true", "tiers": '["queue", "heavy"]', "n-heavy": "4"},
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
            "n-heavy": "2",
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
        "legacy-heavy-forced-on-push",
        "push",
        {"docs/a.md": "# pushed\n"},
        {"heavy": "false", "lanes": json.dumps({"fuzz": True}, separators=(",", ":"))},
        payload={"before": "@base", "ref": "refs/heads/main"},
        env={"CIWF_LANES": json.dumps({"lanes": {"fuzz": {"heavy": True}}, "force": {"push": "all"}})},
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
        "blacksmith-odd-private-org",
        "schedule",
        {},
        {
            "fallback-light": '"blacksmith-2vcpu-ubuntu-2404"',
            "fallback-heavy": '"blacksmith-4vcpu-ubuntu-2404"',
            "blacksmith": "true",
            "profile": "private-free",
        },
        env={"CIWF_BLACKSMITH_ENABLED": "true"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
        run_number=7,
    ),
    Scenario(
        "blacksmith-even-private-org",
        "schedule",
        {},
        {"fallback-light": '"ubuntu-latest"', "fallback-heavy": '"ubuntu-latest"', "blacksmith": "true"},
        env={"CIWF_BLACKSMITH_ENABLED": "true"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
        run_number=8,
    ),
    Scenario(
        "blacksmith-user-owner",
        "schedule",
        {},
        {"fallback-light": '"ubuntu-latest"', "blacksmith": "false"},
        env={"CIWF_BLACKSMITH_ENABLED": "true"},
        repository={"private": True, "owner": {"type": "User", "login": "someone"}, "default_branch": "main"},
        run_number=7,
    ),
    Scenario(
        "blacksmith-label-refused",
        "schedule",
        {},
        {},
        env={"CIWF_FALLBACK": "blacksmith-4vcpu-ubuntu-2404", "CIWF_BLACKSMITH_ENABLED": "false"},
        fails_with="blacksmith label blacksmith-4vcpu-ubuntu-2404 not allowed",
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
        "pull_request_target-refused",
        "pull_request_target",
        {"docs/a.md": "# b\n"},
        {},
        payload=pr(),
        fails_with="plan.yml does not plan pull_request_target runs",
    ),
    Scenario(
        "fallback-self-hosted-refused",
        "schedule",
        {},
        {},
        env={"CIWF_FALLBACK": "self-hosted"},
        fails_with="the fallback must never reach the pool",
    ),
    Scenario(
        "fallback-x64-refused",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {},
        payload=pr(head_repo="someone/fixture"),
        env={"CIWF_FALLBACK": "x64"},
        fails_with="fallback x64 is not one hosted runner label",
    ),
    Scenario(
        "fallback-ubuntu-private-refused",
        "pull_request",
        {"src/lib.rs": "pub fn g() {}\n"},
        {},
        payload=pr(head_repo="someone/fixture"),
        env={"CIWF_FALLBACK": "ubuntu-private"},
        fails_with="fallback ubuntu-private is not one hosted runner label",
    ),
    Scenario(
        "min-idle-override",
        "schedule",
        {},
        {"min-idle-heavy": "2", "min-idle-light": "1", "route-heavy": "pool"},
        env={"CIWF_MIN_IDLE_HEAVY": "2"},
    ),
    Scenario(
        "min-idle-over-cap",
        "merge_group",
        {"src/lib.rs": "pub fn g() {}\n"},
        {},
        payload={"merge_group": {"base_sha": "@base", "head_sha": "@head"}},
        env={"CIWF_MIN_IDLE_HEAVY": "8"},
        fails_with="min-idle 8 exceeds the 6 registered heavy runners per org",
    ),
    Scenario(
        "fallback-blacksmith-even-run",
        "schedule",
        {},
        {"fallback-light": '"ubuntu-latest"', "fallback-heavy": '"ubuntu-latest"'},
        env={"CIWF_FALLBACK": "blacksmith-4vcpu-ubuntu-2404", "CIWF_BLACKSMITH_ENABLED": "true"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
        run_number=8,
    ),
    Scenario(
        "fallback-blacksmith-odd-run",
        "schedule",
        {},
        {"fallback-heavy": '"blacksmith-4vcpu-ubuntu-2404"'},
        env={"CIWF_FALLBACK": "blacksmith-4vcpu-ubuntu-2404", "CIWF_BLACKSMITH_ENABLED": "true"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
        run_number=9,
    ),
    Scenario(
        "pool-cap",
        "schedule",
        {},
        {"n-heavy": "7", "route-heavy": "hosted"},
        env={"CIWF_LANES": json.dumps({"lanes": {"big": {"class": "heavy", "jobs": 7}}})},
    ),
    # A private org: inline routing sends light to pool-x86-large too, so 6 + 6 overflows its 6 runners;
    # the selectors keep two pools and two caps.
    Scenario(
        "pool-cap-private-org-selectors",
        "schedule",
        {},
        {"route-light": "pool", "route-heavy": "pool", "selector-light": "pool", "selector-heavy": "pool"},
        env={"CIWF_LANES": SIX_AND_SIX},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
    ),
    Scenario(
        "pool-cap-private-org-inline",
        "schedule",
        {},
        {"route-light": "hosted", "route-heavy": "pool", "runs-on-heavy": '["self-hosted","linux","x64","pool-x86-large"]'},
        env={"CIWF_LANES": SIX_AND_SIX, "CIWF_ROUTING": "inline"},
        repository={"private": True, "owner": {"type": "Organization", "login": "ciwf"}, "default_branch": "main"},
    ),
    Scenario(
        "hosted-only-override",
        "schedule",
        {},
        {},
        env={"CIWF_LANES": json.dumps({"lanes": {"image": {"requires": ["docker"], "class": "light"}}})},
        fails_with="lane image needs a hosted runner (docker); remove the pool override",
    ),
    # Inline routing (docs/plan.md#routing-inline): plan answers runs-on itself and no selector job runs.
    Scenario(
        "inline-pr-pool",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {
            "route-light": "pool",
            "selector-light": "inline",
            "selector-heavy": "inline",
            "runs-on-light": '["self-hosted","linux","x64","pool-x86"]',
            "runs-on-heavy": '"ubuntu-latest"',
        },
        payload=pr(),
        env={"CIWF_ROUTING": "inline"},
    ),
    Scenario(
        "inline-pr-share-zero",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "hosted", "selector-light": "inline", "runs-on-light": '"ubuntu-latest"'},
        payload=pr(),
        env={"CIWF_ROUTING": "inline", "CIWF_POOL_SHARE_LIGHT_VAR": "0"},
    ),
    Scenario(
        "inline-pool-off",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "hosted", "selector-light": "inline", "runs-on-light": '"ubuntu-latest"'},
        payload=pr(),
        env={"CIWF_ROUTING": "inline", "CIWF_POOL_OFF": "true"},
    ),
    # POOL_OFF beats POOL_FORCE: the effective route is hosted, in both modes.
    Scenario(
        "inline-pool-off-beats-force",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "hosted", "selector-light": "inline", "runs-on-light": '"ubuntu-latest"'},
        payload=pr(),
        env={"CIWF_ROUTING": "inline", "CIWF_POOL_OFF": "true", "CIWF_POOL_FORCE": "true"},
    ),
    Scenario(
        "inline-force-takes-the-pool",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "pool", "selector-light": "inline", "runs-on-light": '["self-hosted","linux","x64","pool-x86"]'},
        payload=pr(),
        env={"CIWF_ROUTING": "inline", "CIWF_POOL_FORCE": "true", "CIWF_POOL_SHARE_LIGHT_VAR": "0"},
    ),
    Scenario(
        "selectors-pool-off-keeps-the-selector-route",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "pool", "selector-light": "pool", "runs-on-light": '"ubuntu-latest"'},
        payload=pr(),
        env={"CIWF_POOL_OFF": "true", "CIWF_POOL_FORCE": "true"},
    ),
    Scenario(
        "inline-fork-pr-hosted",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "hosted", "selector-light": "inline", "runs-on-light": '"ubuntu-latest"', "trusted": "false"},
        payload=pr(head_repo="fork/fixture"),
        env={"CIWF_ROUTING": "inline"},
    ),
    Scenario(
        "selectors-keep-the-selector-job",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {"route-light": "pool", "selector-light": "pool", "runs-on-light": '"ubuntu-latest"'},
        payload=pr(),
    ),
    Scenario(
        "routing-must-be-known",
        "pull_request",
        {"docs/a.md": "# a, changed\n"},
        {},
        payload=pr(),
        env={"CIWF_ROUTING": "both"},
        fails_with="routing must be selectors or inline",
    ),
]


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
        git("checkout", "-q", "main", cwd=root)
        git("commit", "-q", "--allow-empty", "-m", "main moved on", cwd=root)
        moved = git("rev-parse", "HEAD", cwd=root)
        git("merge", "-q", "--no-ff", "-m", "merge", "feature", cwd=root)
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


def run(sc: Scenario) -> list[str]:
    """Problems with this scenario; empty when it passes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        root.mkdir()
        base, head = build(sc, root)
        payload = {**resolve(sc.payload, base, head), "repository": sc.repository}
        event_path = Path(tmp) / "event.json"
        event_path.write_text(json.dumps(payload), encoding="utf-8")
        out_path = Path(tmp) / "out"
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("CIWF_", "GITHUB_"))},
            "PYTHONPATH": str(REPO / "scripts"),
            "GITHUB_WORKSPACE": str(root),
            "GITHUB_EVENT_NAME": sc.event,
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(out_path),
            "GITHUB_REPOSITORY": "ciwf/fixture",
            "GITHUB_RUN_NUMBER": str(sc.run_number),
            "GITHUB_ACTOR": "someone",
            "CIWF_CAPACITY_FILE": str(REPO / "presets" / "pool" / "capacity.yml"),
            "CIWF_BLACKSMITH_ENABLED": "false",
            **sc.env,
        }
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "ciwf.plan"], cwd=root, env=env, capture_output=True, text=True, check=False
        )
        if sc.fails_with:
            if proc.returncode == 0:
                return [f"{sc.name}: plan succeeded, expected an error with '{sc.fails_with}'"]
            return [] if sc.fails_with in proc.stdout else [f"{sc.name}: error lacks '{sc.fails_with}': {proc.stdout[-500:]}"]
        if proc.returncode:
            return [f"{sc.name}: plan failed: {proc.stdout[-800:]}{proc.stderr[-800:]}"]
        got = dict(line.split("=", 1) for line in out_path.read_text(encoding="utf-8").splitlines() if "=" in line)
        want = {**sc.expect}
        if sc.event in ("push", "merge_group") and "base-sha" not in want:
            want["base-sha"] = base
        if "head-sha" not in want:
            want["head-sha"] = head
        return [f"{sc.name}: {k} is {got.get(k)!r}, expected {v!r}" for k, v in want.items() if got.get(k) != v]


def main(argv: list[str]) -> int:
    chosen = [s for s in SCENARIOS if not argv or any(s.name.startswith(a) for a in argv)]
    problems = []
    for sc in chosen:
        found = run(sc)
        print(f"{'FAIL' if found else 'pass'} {sc.name}")
        problems += found
    for p in problems:
        print(f"::error::{p}")
    print(f"{len(chosen) - len({p.split(':')[0] for p in problems})}/{len(chosen)} scenarios pass")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
