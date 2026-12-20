import shutil
import sys
from pathlib import Path

import pytest
from ciwf import plan
from ciwf.gha import CiwfError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import selftest_plan


@pytest.mark.skipif(shutil.which("yq") is None, reason="the lane file is YAML; plan converts it with yq")
@pytest.mark.parametrize("scenario", selftest_plan.SCENARIOS, ids=lambda s: s.name)
def test_scenario(scenario):
    assert selftest_plan.run(scenario) == []


@pytest.mark.parametrize(
    ("glob", "path", "want"),
    [
        ("src/**", "src/a/b.rs", True),
        ("src/**", "srcx/a.rs", False),
        ("**/CHANGELOG.md", "CHANGELOG.md", True),
        ("**/CHANGELOG.md", "crates/a/CHANGELOG.md", True),
        ("Cargo.*", "Cargo.lock", True),
        ("Cargo.*", "crates/a/Cargo.toml", False),
        ("*.md", "docs/a.md", False),
        ("**/openapi.{yaml,json}", "api/openapi.json", True),
        ("**/openapi.{yaml,json}", "api/openapi.yml", False),
        ("docs/?.md", "docs/ab.md", False),
    ],
)
def test_glob(glob, path, want):
    assert plan.matches(path, [glob]) is want


def test_negated_glob():
    assert plan.matches("docs/a.md", ["docs/**", "!docs/a.md"]) is False
    assert plan.matches("docs/b.md", ["docs/**", "!docs/a.md"]) is True


@pytest.mark.parametrize(
    ("doc", "error"),
    [
        ({}, "non-empty `lanes` map"),
        ({"lanes": {"Bad Name": {}}}, "must match"),
        ({"lanes": {"a": {"class": "medium"}}}, "class must be one of"),
        ({"lanes": {"a": {"jobs": 65}}}, "jobs must be"),
        ({"lanes": {"a": {"color": "red"}}}, "unknown keys color"),
        ({"lanes": {"a": {"requires": ["gpu"]}}}, "requires: gpu unknown"),
        ({"lanes": {"a": {"requires": ["secrets"], "class": "heavy"}}}, "needs a hosted runner (secrets)"),
        ({"lanes": {"a": {"stage": "medium"}}}, "stage must be fast or slow, not 'medium'"),
    ],
)
def test_lane_file_errors(doc, error):
    with pytest.raises(CiwfError, match=error.replace("(", r"\(").replace(")", r"\)")):
        plan.parse_lanes(doc)


def test_requires_defaults_to_hosted_and_jobs_per_event():
    lanes = plan.parse_lanes(
        {"lanes": {"img": {"requires": ["docker"]}, "t": {"class": "heavy", "jobs": {"merge_group": 4, "default": 1}}}}
    )
    assert lanes["img"].cls == "hosted"
    assert lanes["t"].job_count("merge_group") == 4
    assert lanes["t"].job_count("pull_request") == 1


def test_force_unknown_lane():
    lanes = plan.parse_lanes({"lanes": {"a": {}}})
    with pytest.raises(CiwfError, match="unknown lanes b"):
        plan.parse_force({"force": {"push": ["b"]}}, lanes)


@pytest.mark.parametrize(
    ("n", "trusted", "want", "note"),
    [
        ({"light": 0, "heavy": 6}, True, {"light": "hosted", "heavy": "pool"}, False),
        ({"light": 1, "heavy": 7}, True, {"light": "pool", "heavy": "hosted"}, True),
        ({"light": 1, "heavy": 1}, False, {"light": "hosted", "heavy": "hosted"}, False),
    ],
)
def test_routes_follow_t7(n, trusted, want, note):
    route, notes = plan.routes(n, dict(plan.DEFAULT_CAPS), trusted)
    assert route == want
    assert bool(notes) is note


@pytest.mark.parametrize(
    ("n", "want"),
    [
        ({"light": 6, "heavy": 6}, {"light": "hosted", "heavy": "pool"}),
        ({"light": 3, "heavy": 3}, {"light": "pool", "heavy": "pool"}),
        ({"light": 4, "heavy": 0}, {"light": "pool", "heavy": "hosted"}),
    ],
)
def test_inline_private_org_counts_both_classes_against_the_heavy_runners(n, want):
    route, notes = plan.routes(n, dict(plan.DEFAULT_CAPS), True, shared_heavy=True)
    assert route == want
    assert any("share the 6 pool-x86-large runners" in x for x in notes) is (want["light"] == "hosted")


def test_light_alone_counts_against_the_heavy_cap_when_shared():
    caps = {"light": 6, "heavy": 3}
    route, notes = plan.routes({"light": 4, "heavy": 0}, caps, True, shared_heavy=True)
    assert route == {"light": "hosted", "heavy": "hosted"}
    assert notes == ["pool-cap: light needs 4, 3 pool-x86-large registered per org"]
    route, _ = plan.routes({"light": 4, "heavy": 0}, caps, True)
    assert route["light"] == "pool"


def test_a_public_org_keeps_separate_caps():
    route, _ = plan.routes({"light": 6, "heavy": 6}, dict(plan.DEFAULT_CAPS), True)
    assert route == {"light": "pool", "heavy": "pool"}


@pytest.mark.parametrize(
    "label",
    [
        "x64",
        "self-hosted",
        "linux",
        "pool-x86-large",
        '["ubuntu-latest"]',
        "ubuntu-latest,x64",
        "ubuntu-private",
        "macos-big",
        "windows-2099",
        "macos-99",
        "ubuntu-24.04 ubuntu-22.04",
        "blacksmith-4vcpu-ubuntu-9999",
    ],
)
def test_fallback_refuses_non_hosted_labels(label):
    with pytest.raises(CiwfError, match="not one hosted runner label"):
        plan.fallbacks(blacksmith=False, run_number=1, override=label)


@pytest.mark.parametrize("label", ["ubuntu-24.04", "ubuntu-24.04-arm", "windows-2025", "macos-15", "macos-latest"])
def test_fallback_accepts_hosted_labels(label):
    assert plan.fallbacks(blacksmith=False, run_number=1, override=label)["heavy"] == label


def test_capabilities_private_free_and_personal():
    priv = plan.capabilities(private=True, org=True, github_plan="free", merge_queue="auto")
    assert not priv["merge_queue"] and not priv["rulesets"] and not priv["attestations"] and priv["npm_trusted_publishing"]
    personal = plan.capabilities(private=False, org=False, github_plan="free", merge_queue="auto")
    assert not personal["merge_queue"] and personal["rulesets"]
    assert plan.capabilities(private=False, org=True, github_plan="free", merge_queue="false")["merge_queue"] is False


@pytest.mark.parametrize(
    ("owner", "enabled", "private", "public_ok", "want"),
    [
        ("User", "true", True, False, False),
        ("Organization", "true", True, False, True),
        ("Organization", "false", True, False, False),
        ("Organization", "", True, False, False),
        ("Organization", "true", False, False, False),
        ("Organization", "true", False, True, True),
    ],
)
def test_blacksmith_rule(owner, enabled, private, public_ok, want):
    assert plan.blacksmith_rule(owner_type=owner, enabled=enabled, private=private, public_ok=public_ok) is want


def test_contracts_plan_typespec_always_required():
    manifest = plan.contract_manifest(
        {"contracts": {"kinds": {"typespec": {"paths": ["**/*.tsp"]}, "jsonschema": {"paths": ["gen/*.json"]}}}}, "auto"
    )
    out = plan.contracts_plan(
        manifest,
        [],
        ["api/main.tsp", "gen/a.json"],
        ["api/main.tsp", "gen/a.json"],
        [plan.Change("M", "README.md", "README.md")],
        False,
    )
    assert out["present"] == ["jsonschema", "typespec"]
    assert out["required"] == ["jsonschema", "typespec"]
    assert not out["skippable"]


def test_contracts_plan_digest_tracks_pairs():
    manifest = plan.contract_manifest({"contracts": {"kinds": {"jsonschema": {"paths": ["**/*.json"]}}}}, "auto")
    a = plan.contracts_plan(manifest, [], ["a.json"], [], [plan.Change("D", "a.json", "")], False)
    b = plan.contracts_plan(manifest, [], ["a.json"], ["b.json"], [plan.Change("R", "a.json", "b.json")], False)
    assert a["required"] == ["jsonschema"] and a["digest"] != b["digest"]
    assert plan.contracts_plan(manifest, ["**/fixtures/**"], ["x/fixtures/a.json"], [], [], False)["present"] == []


def test_stage_defaults_to_fast_and_a_slow_lane_keeps_its_stage():
    lanes = plan.parse_lanes({"lanes": {"lint": {}, "unit": {"stage": "fast"}, "integration": {"stage": "slow"}}})
    assert {name: lane.stage for name, lane in lanes.items()} == {"lint": "fast", "unit": "fast", "integration": "slow"}
