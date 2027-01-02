import dataclasses
import json
import os
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest
import yaml
from ciwf import plan
from ciwf.gha import CiwfError
from gha_expr import render

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import selftest_plan


@pytest.mark.skipif(shutil.which("yq") is None, reason="the lane file is YAML; plan converts it with yq")
@pytest.mark.parametrize("scenario", selftest_plan.SCENARIOS, ids=lambda s: s.name)
def test_scenario(scenario):
    """Runs render, the real dorny/paths-filter and plan on a built history (needs node and a fetch of paths-filter)."""
    try:
        assert selftest_plan.run(scenario) == []
    except selftest_plan.PathsFilterUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.parametrize(
    ("glob", "want"),
    [
        ("src/**", ["src/**/*"]),
        ("a/**/b/**", ["a/**/b/**/*"]),
        ("**/CHANGELOG.md", ["**/CHANGELOG.md"]),
        ("Cargo.*", ["Cargo.*"]),
        ("**", ["**"]),
        ("**/*.{rs,toml}", ["**/*.rs", "**/*.toml"]),
        # `**` inside a segment: picomatch reads it as `*`, a lane glob as any characters.
        ("**.md", ["*.md", "*/**/*.md"]),
        ("docs/**.md", ["docs/*.md", "docs/*/**/*.md"]),
        ("a**/b", ["ab", "a*/**/b"]),
        # Characters that are literal in a lane glob and special in picomatch.
        ("app/[id]/**", ["app/\\[id\\]/**/*"]),
        ("a+b/(c)/x", ["a\\+b/\\(c\\)/x"]),
        ('a$$b^^c"d', ['a\\$\\$b\\^\\^c\\"d']),
        ("a\\b", ["a[\\\\]b"]),
        ("./README.md", ["\\./README.md"]),
        ("{docs}/**", ["docs/**/*"]),
        ("{a,b+}/x", ["a/x", "b\\+/x"]),
        ("{*.md,x}", ["\\*.md", "x"]),
        # The pieces of a brace are literal: picomatch reads `|` and `..` in one as alternation and a range.
        ("x/{a|b,c}", ["x/a\\|b", "x/c"]),
        ("{a..z,x}", ["a..z", "x"]),
        ("{a,b}/{c,d}", ["a/c", "a/d", "b/c", "b/d"]),
        ("x{,y}", ["x", "xy"]),
        # A run of stars reads from the left: `***` is `**` then `*`.
        ("docs/***/index.md", ["docs/*/index.md", "docs/*/**/*/index.md"]),
    ],
)
def test_picomatch_alternatives_read_a_lane_glob_as_the_lane_file_defines_it(glob, want):
    assert plan.picomatch_alternatives(glob) == want


def test_a_question_mark_is_one_character_even_outside_the_bmp():
    [pattern] = plan.picomatch_alternatives(".config/?")
    assert pattern == ".config/" + plan.ONE_CHARACTER
    # A surrogate pair is one character, any other UTF-16 unit but `/` too.
    assert "[\ud800-\udbff][\udc00-\udfff]" in plan.ONE_CHARACTER
    assert "[^/\ud800-\udfff]" in plan.ONE_CHARACTER


def test_an_unclosed_brace_is_refused():
    with pytest.raises(CiwfError, match="unclosed"):
        plan.picomatch_alternatives("a/{b,c")


def test_match_filters_one_per_glob_with_the_later_excludes():
    assert plan.match_filters(["src/**", "Cargo.*"]) == [["src/**/*"], ["Cargo.*"]]
    assert plan.match_filters(["docs/**", "!docs/a.md"]) == [["docs/**/*", "!docs/a.md"]]
    # A later glob includes the path again: it is not held back by the exclude before it.
    assert plan.match_filters(["docs/**", "!docs/a.md", "docs/a.md"]) == [["docs/**/*", "!docs/a.md"], ["docs/a.md"]]
    assert plan.match_filters(["!docs/**"]) == []
    assert plan.match_filters([]) == []


def test_match_filters_make_a_filter_per_alternative_and_exclude_every_alternative():
    assert plan.match_filters(["**.md", "!docs**"]) == [
        ["*.md", "!docs*", "!docs*/**/*"],
        ["*/**/*.md", "!docs*", "!docs*/**/*"],
    ]


def test_outside_filters_hold_for_a_path_no_glob_matches_or_a_last_exclude_takes():
    assert plan.outside_filters([]) == [["**"]]
    assert plan.outside_filters(["CHANGELOG.md", "**/CHANGELOG.md"]) == [["**", "!CHANGELOG.md", "!**/CHANGELOG.md"]]
    assert plan.outside_filters(["docs/**", "!docs/a.md"]) == [["**", "!docs/**/*", "!docs/a.md"], ["docs/a.md"]]


def test_render_filters_names_one_filter_per_lane_glob():
    lanes = plan.parse_lanes(
        {"lanes": {"lint": {}, "rust": {"paths": ["src/**", "!src/gen/**", "Cargo.*"]}, "docs": {"paths": ["docs/**"]}}}
    )
    assert plan.render_filters(lanes, ["CHANGELOG.md"]) == {
        "lane.rust.0": ["src/**/*", "!src/gen/**/*"],
        "lane.rust.1": ["Cargo.*"],
        "lane.docs.0": ["docs/**/*"],
        "release-outside.0": ["**", "!CHANGELOG.md"],
    }


def test_lane_hits_reads_the_paths_filter_outputs():
    lanes = plan.parse_lanes({"lanes": {"lint": {}, "rust": {"paths": ["src/**", "Cargo.*"]}, "docs": {"paths": ["docs/**"]}}})
    results = {"lane.rust.0": "false", "lane.rust.1": "true", "lane.docs.0": "false"}
    assert plan.lane_hits(lanes, results) == {"rust": True, "docs": False}
    with pytest.raises(CiwfError, match="paths-filter did not report lane.docs.0"):
        plan.lane_hits(lanes, {"lane.rust.0": "false", "lane.rust.1": "false"})


def test_only_release_files_needs_every_outside_filter_false():
    assert plan.only_release_files({"release-outside.0": "false"}, ["CHANGELOG.md"])
    assert not plan.only_release_files({"release-outside.0": "true"}, ["CHANGELOG.md"])
    # A `!glob` adds a filter for the paths it takes back out.
    both = ["docs/**", "!docs/a.md"]
    assert not plan.only_release_files({"release-outside.0": "false", "release-outside.1": "true"}, both)


def test_select_runs_a_lane_on_its_hit_and_every_lane_without_a_diff():
    lanes = plan.parse_lanes({"lanes": {"lint": {}, "rust": {"paths": ["src/**"]}}})
    kwargs = {"event": "pull_request", "tiers": {"pr"}, "release_lanes": None}
    miss = plan.select(lanes, {}, hits={"rust": False}, **kwargs)
    assert miss.lanes == {"lint": True, "rust": False}
    assert plan.select(lanes, {}, hits={"rust": True}, **kwargs).lanes == {"lint": True, "rust": True}
    assert plan.select(lanes, {}, hits=None, **kwargs).lanes == {"lint": True, "rust": True}


def tag_push_runs_heavy(tag: str, tags: list[str]) -> bool:
    heavy = plan.HeavyInputs(["schedule"], "ci:heavy", tags, False, True, "")
    return plan.heavy_run(plan.Event("push", {"ref": f"refs/tags/{tag}"}), heavy)[0]


def test_a_heavy_tag_matches_its_glob():
    assert tag_push_runs_heavy("v1.2.0-rc.1", ["**-rc.*"]) is True
    assert tag_push_runs_heavy("v1.2.0", ["**-rc.*"]) is False


def test_a_heavy_tag_glob_keeps_the_lane_dialect_and_the_ordered_excludes():
    # `**/` may match nothing, so `**/*-rc.*` matches a tag without a slash.
    assert tag_push_runs_heavy("v1.0-rc.1", ["**/*-rc.*"]) is True
    assert tag_push_runs_heavy("v1.0", ["**/*-rc.*"]) is False
    # A later `!glob` excludes what an earlier glob matched.
    assert tag_push_runs_heavy("test/rc.1", ["**", "!test/**"]) is False
    assert tag_push_runs_heavy("v1.0-rc.1", ["**", "!test/**"]) is True
    assert tag_push_runs_heavy("v1.0.0-{a,b}", ["**-{a,b}"]) is False
    assert tag_push_runs_heavy("v1.0.0-a", ["**-{a,b}"]) is True


@pytest.mark.parametrize(
    ("doc", "error"),
    [
        ({}, "non-empty `lanes` map"),
        ({"lanes": {"Bad Name": {}}}, "must match"),
        ({"lanes": {"a": {"class": "medium"}}}, "class must be one of"),
        ({"lanes": {"a": {"jobs": 65}}}, "jobs must be"),
        ({"lanes": {"a": {"color": "red"}}}, "unknown keys color"),
        ({"lanes": {"a": {"requires": ["gpu"]}}}, "requires: gpu unknown"),
        ({"lanes": {"a": {"stage": "medium"}}}, "stage must be fast or slow, not 'medium'"),
        ({"lanes": {"a": {"paths": ["src/**"], "paths-ignore": ["docs/**"]}}}, "set paths or paths-ignore, not both"),
        ({"lanes": {"a": {"paths-ignore": ["docs/**", "!docs/api/**"]}}}, "paths-ignore: !docs/api/.* is negated"),
        ({"lanes": {"a": {"tier": "heavy", "paths-ignore": ["docs/**"]}}}, "a heavy-tier lane takes no paths"),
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


HEAVY_FORCE_LANES = {
    "lint": {"tier": "pr"},
    "title": {"events": ["pull_request"], "paths": ["src/**"]},
    "fuzz": {"tier": "heavy"},
    "soak": {"heavy": True},
    "nightly": {"tier": "heavy", "events": ["schedule"]},
}
HEAVY_FORCE_ALL = {"force": {"merge_group": "all", "push": "all"}}


def select_forced(doc, event, *, heavy=False, event_heavy=False):
    lanes = plan.parse_lanes({"lanes": HEAVY_FORCE_LANES})
    return plan.select(
        lanes,
        plan.parse_force(doc, lanes),
        event=event,
        tiers=plan.active_tiers(event, heavy=heavy, merge_queue=True),
        hits={"title": False},
        release_lanes=None,
        event_heavy=event_heavy,
    )


@pytest.mark.parametrize("event", ["merge_group", "push"])
def test_explicit_force_all_skips_heavy_lanes_in_the_queue_and_on_push(event):
    sel = select_forced(HEAVY_FORCE_ALL, event)
    # The other lanes stay forced: their tiers, events and paths do not apply.
    assert sel.lanes == {"lint": True, "title": True, "fuzz": False, "soak": False, "nightly": False}
    for name in ("fuzz", "soak", "nightly"):
        assert f"force.{event}: all does not force a heavy lane" in sel.why[name]


@pytest.mark.parametrize("event", ["merge_group", "push"])
def test_a_force_list_keeps_the_heavy_lanes_it_names(event):
    sel = select_forced({"force": {event: ["fuzz", "soak"]}}, event)
    assert (sel.lanes["fuzz"], sel.lanes["soak"]) == (True, True)


@pytest.mark.parametrize("event", ["merge_group", "push"])
def test_force_all_leaves_heavy_lanes_to_normal_selection_on_a_heavy_run(event):
    """An RC tag push: the heavy tier is on, the event is not in heavy-events."""
    sel = select_forced(HEAVY_FORCE_ALL, event, heavy=True)
    # The tier lane runs, the schedule-only lane keeps its events, the `heavy: true` lane follows heavy-events.
    assert (sel.lanes["fuzz"], sel.lanes["nightly"], sel.lanes["soak"]) == (True, False, False)
    listed = select_forced(HEAVY_FORCE_ALL, event, heavy=True, event_heavy=True)
    assert (listed.lanes["fuzz"], listed.lanes["nightly"], listed.lanes["soak"]) == (True, False, True)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "pull_request"])
def test_force_all_on_other_events_still_covers_heavy_lanes(event):
    sel = select_forced({"force": {event: "all"}}, event)
    assert (sel.lanes["fuzz"], sel.lanes["soak"]) == (True, True)


def test_the_queue_default_runs_no_heavy_lane():
    sel = select_forced({}, "merge_group")
    assert (sel.lanes["lint"], sel.lanes["fuzz"], sel.lanes["soak"]) == (False, False, False)


def test_force_unknown_lane():
    lanes = plan.parse_lanes({"lanes": {"a": {}}})
    with pytest.raises(CiwfError, match="unknown lanes b"):
        plan.parse_force({"force": {"push": ["b"]}}, lanes)


def test_capabilities_private_free_and_personal():
    priv = plan.capabilities(private=True, org=True, github_plan="free", merge_queue="auto")
    assert not priv["merge_queue"] and not priv["rulesets"] and not priv["attestations"] and priv["npm_trusted_publishing"]
    personal = plan.capabilities(private=False, org=False, github_plan="free", merge_queue="auto")
    assert not personal["merge_queue"] and personal["rulesets"]
    assert plan.capabilities(private=False, org=True, github_plan="free", merge_queue="false")["merge_queue"] is False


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


def test_a_hosted_only_lane_with_another_class_still_plans():
    # v2: the class is informational, so a legacy light or heavy class no longer refuses the lane.
    lanes = plan.parse_lanes({"lanes": {"a": {"requires": ["secrets"], "class": "heavy"}}})
    assert lanes["a"].cls == "hosted"


def test_plan_yml_declares_no_routing_interface():
    # v2 removed routing: a caller that still passes or reads one of these must fail loudly.
    doc = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github/workflows/plan.yml").read_text())
    call = doc.get("on", doc.get(True))["workflow_call"]
    removed_inputs = {"routing", "blacksmith-enabled", "blacksmith-public", "fallback", "min-idle-light", "min-idle-heavy"}
    assert not removed_inputs & set(call.get("inputs", {}))
    assert not set(selftest_plan.REMOVED_OUTPUTS) & set(call.get("outputs", {}))
    assert "secrets" not in call
    assert set(doc["jobs"]) == {"plan"}
    assert not set(selftest_plan.REMOVED_OUTPUTS) & set(doc["jobs"]["plan"]["outputs"])


def test_plan_yml_and_actions_plan_share_one_interface():
    # plan.yml wraps the action: an input or output only one of them has would be dropped or left empty.
    root = Path(__file__).resolve().parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/plan.yml").read_text())
    call = workflow.get("on", workflow.get(True))["workflow_call"]
    action = yaml.safe_load((root / "actions/plan/action.yml").read_text())
    # exact-head picks plan.yml's own checkout; the action recognizes an exact-head checkout by HEAD.
    assert set(call["inputs"]) - {"exact-head"} == set(action["inputs"])
    assert set(call["outputs"]) == set(action["outputs"])
    passed = workflow["jobs"]["plan"]["steps"][-1]["with"]
    assert set(passed) == set(action["inputs"])


@pytest.mark.skipif(shutil.which("node") is None, reason="the fake paths-filter is a node script")
def test_a_paths_filter_that_exits_nonzero_fails_the_scenario(tmp_path, monkeypatch):
    # A broken diff or filter must not read as a skip: pytest would stay green.
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.js").write_text("console.error('bad filter'); process.exit(1);\n")
    monkeypatch.setenv("CIWF_PATHS_FILTER_DIR", str(tmp_path))
    scenario = selftest_plan.Scenario(
        "paths-filter-exits-nonzero",
        "pull_request",
        {"docs/a.md": "# b\n"},
        {},
        payload=selftest_plan.pr(),
        env={"CIWF_LANES": '{"lanes": {"docs": {"paths": ["docs/**"]}}}'},
    )
    problems = selftest_plan.run(scenario)
    assert len(problems) == 1
    assert "paths-filter exited 1" in problems[0]


UNIT_LANES = json.dumps(
    {"lanes": {"unit": {"paths": ["src/**"]}}, "contracts": {"kinds": {"jsonschema": {"paths": ["schemas/**/*.json"]}}}}
)


@pytest.fixture(scope="module")
def unit_pr(tmp_path_factory):
    """The one history of the planner integration tests: a PR whose change selects `unit`. Returns
    planned(merged=..., lane=...), the outputs of a closed PR's run on that same head."""
    if shutil.which("yq") is None:
        pytest.skip("plan converts the lane file with yq")
    root = tmp_path_factory.mktemp("unit-pr") / "repo"
    root.mkdir()
    history = selftest_plan.Scenario("unit-pr", "pull_request", {"src/lib.rs": "pub fn g() {}\n"}, {})
    base, head = selftest_plan.build(history, root)

    @cache
    def planned(*, merged: bool, lane: str = "") -> dict[str, str]:
        case = dataclasses.replace(
            history,
            payload=selftest_plan.pr(state="closed", merged=merged),
            env={"CIWF_LANES": UNIT_LANES, "CIWF_LANE": lane},
        )
        try:
            proc, outputs = selftest_plan.plan_steps(case, root, base, head, tmp_path_factory.mktemp("planned"))
        except selftest_plan.PathsFilterUnavailable as exc:
            pytest.skip(str(exc))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return outputs

    return planned


def test_a_merged_pr_plan_writes_every_output_plan_yml_declares(unit_pr):
    workflow = selftest_plan.REPO / ".github" / "workflows" / "plan.yml"
    declared = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["plan"]["outputs"]
    assert set(unit_pr(merged=True)) == set(declared)


def test_a_merged_pr_plan_still_reports_the_contracts_of_its_head(unit_pr):
    outputs = unit_pr(merged=True)
    assert (outputs["contracts-present"], outputs["contracts-required"]) == ('["jsonschema"]', "[]")


@pytest.mark.skipif(shutil.which("jq") is None, reason="the gate runs jq")
@pytest.mark.parametrize(("merged", "passes"), [(False, False), (True, True)])
def test_only_a_merged_pr_passes_ci_gate_with_unit_skipped(tmp_path, unit_pr, merged, passes):
    """The planner's outputs and ci-gate.yml's PR_MERGED, each from the same payload, on one head."""
    outputs = unit_pr(merged=merged)
    gate = yaml.safe_load((selftest_plan.REPO / ".github" / "workflows" / "ci-gate.yml").read_text(encoding="utf-8"))
    step = next(s for s in gate["jobs"]["verdict"]["steps"] if s.get("id") == "gate")
    ctx = {"github.event_name": "pull_request", "github.event.pull_request.state": "closed",
           "github.event.pull_request.merged": merged}  # fmt: skip
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(tmp_path / "gate-out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "DRAFT": "false",
        "PR_MERGED": str(render(step["env"]["PR_MERGED"], ctx)).lower(),
        "NEEDS": json.dumps({"plan": {"result": "success"}, "unit": {"result": "skipped"}}),
        "PLAN": outputs["lanes"],
        "PLANNER": "plan",
        "ADAPTER": "booleans",
        "ADVISORY": "",
        "STAGE": "",
        "STAGES": outputs["stages"],
        "STAGE_GATE": "",
        "RETRIES": "",
        "DRY_RUN": "false",
    }
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
    assert (proc.returncode == 0) == passes, proc.stdout + proc.stderr
    assert ("::error::unit: selected, result skipped" in proc.stdout) != passes


@pytest.mark.parametrize(("merged", "run"), [(False, "true"), (True, "false")])
def test_the_single_lane_job_skips_its_work_only_on_a_merged_pr(unit_pr, merged, run):
    assert unit_pr(merged=merged, lane="unit")["run"] == run
