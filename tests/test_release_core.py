"""release-candidate (cut), release-provenance, T2 fields, the JSONPath subset, attest planning and
release-publish helpers."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from ciwf import attest, candidate, jsonpath, provenance, publish, t2
from ciwf.gha import CiwfError
from ghfake import BOT, REPO
from test_certify import World, files, must

REPO_ROOT = Path(__file__).resolve().parent.parent


# --- release-candidate ----------------------------------------------------------------------------


def plan(w: World, component: str = "app", pr: str = "") -> dict:
    g = w.gate()
    return candidate.resolve(w.ro, g.fams, g.config, REPO, BOT, component, pr)


def test_resolve_finds_the_release_pr_and_its_version():
    w = World()
    p = plan(w)
    assert (p["pr"], p["sha"], p["version"], p["component"]) == ("7", w.head, "1.1.0", "app")


def test_the_first_cut_is_rc_1_with_a_record():
    w = World()
    out = candidate.cut(w.rw, w.gate().fams, plan(w))
    assert out["tag"] == "v1.1.0-rc.1"
    record = json.loads(w.f.tags["v1.1.0-rc.1"]["message"])
    assert (record["release_pr"], record["head_sha"]) == (7, w.head)


def test_n_counts_every_rc_family_of_the_component():
    w = World()
    w.f.tag("rc/v1.1.0-rc.3", w.head)
    w.f.tag("v1.1.0-rc.2", w.head)
    w.f.tag("v1.0.0-rc.9", w.base)
    assert candidate.cut(w.rw, w.gate().fams, plan(w))["tag"] == "v1.1.0-rc.4"


def test_a_ref_race_moves_to_the_next_n():
    w = World()
    fams = w.gate().fams
    real = candidate.highest_rc
    calls = []

    def stale(repo, comp, f, version):
        calls.append(version)
        w.f.tag("v1.1.0-rc.1", w.head)  # another cut wins the race after the count
        return 0

    candidate.highest_rc = stale
    try:
        assert candidate.cut(w.rw, fams, plan(w))["tag"] == "v1.1.0-rc.2"
    finally:
        candidate.highest_rc = real


def test_a_non_release_pr_is_refused():
    w = World()
    w.f.pull(8, w.head, w.base, release=False)
    with pytest.raises(CiwfError, match="not an open release PR"):
        plan(w, pr="8")


def test_a_release_pr_that_does_not_release_the_component_is_refused():
    w = World()
    with pytest.raises(CiwfError, match="changes no release-owned field of lib"):
        plan(w, component="lib")


def test_several_release_prs_need_an_explicit_pr():
    w = World()
    w.f.pull(9, w.head, w.base)
    with pytest.raises(CiwfError, match="2 open release PRs"):
        plan(w)


def test_a_component_without_an_rc_family_cannot_be_cut():
    w = World()
    text = "version: 1\ncomponents: [{name: x, families: [{kind: stable}]}]\n"
    from ciwf import families

    with pytest.raises(CiwfError, match="no rc family"):
        candidate.resolve(w.ro, families.parse(text), {"packages": {".": {}}}, REPO, BOT, "x", "")


# --- release-provenance ---------------------------------------------------------------------------


def stable(w: World, *, ancestor: bool = True, version: str = "1.1.0") -> str:
    merged = w.f.commit("merged", files(app=version), tree=w.f.trees[w.head], on=("main",) if ancestor else ())
    w.f.tag(f"v{version}", merged)
    return merged


def test_production_accepts_a_stable_tag_with_a_certified_candidate():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    merged = stable(w)
    g = w.gate()
    out = provenance.production(g, g.fams.classify("v1.1.0"), merged)
    assert (out["candidate-tag"], out["make-latest"], out["prerelease"]) == ("v1.1.0-rc.1", "true", "false")


def test_production_refuses_a_stable_tag_without_a_certified_candidate():
    w = World()
    w.candidate_ok()  # completed but never certified
    merged = stable(w)
    g = w.gate()
    with pytest.raises(CiwfError, match="no certified candidate of app 1.1.0"):
        provenance.production(g, g.fams.classify("v1.1.0"), merged)


def test_production_refuses_a_stable_tag_off_the_base_branch():
    w = World()
    merged = stable(w, ancestor=False)
    g = w.gate()
    with pytest.raises(CiwfError, match="not an ancestor of main"):
        provenance.production(g, g.fams.classify("v1.1.0"), merged)


def test_production_refuses_a_tag_whose_version_disagrees_with_the_manifest():
    w = World()
    merged = w.f.commit("merged", files(app="1.1.0"), on=("main",))
    w.f.tag("v1.2.0", merged)
    g = w.gate()
    with pytest.raises(CiwfError, match="manifest at .* says 1.1.0"):
        provenance.production(g, g.fams.classify("v1.2.0"), merged)


def test_production_refuses_an_rc_tag_cut_by_hand():
    w = World()
    w.f.tag("v1.1.0-rc.1", w.head)  # lightweight, no record
    g = w.gate()
    with pytest.raises(CiwfError, match="no release-candidate cut record"):
        provenance.production(g, g.fams.classify("v1.1.0-rc.1"), w.head)


def test_production_accepts_an_rc_tag_with_its_cut_record():
    w = World()
    w.rc()
    g = w.gate()
    out = provenance.production(g, g.fams.classify("v1.1.0-rc.1"), w.head)
    assert (out["prerelease"], out["stamp-version"], out["pep440"], out["candidate-tag"]) == (
        "true",
        "1.1.0-rc.1",
        "1.1.0rc1",
        "",
    )


def test_stage_needs_an_attestation_record_when_attestations_are_on(tmp_path):
    (tmp_path / "a.tar.gz").write_bytes(b"x")
    with pytest.raises(CiwfError, match="attest-record.json is missing"):
        publish.load_record(str(tmp_path), ["a.tar.gz"], True)
    assert publish.load_record(str(tmp_path), ["a.tar.gz"], False) == ({}, "SHA256SUMS")


SPDX = attest.SBOM_TYPES["spdx"]


def write_record(tmp_path, subjects, checksums="SHA256SUMS"):
    (tmp_path / "attest-record.json").write_text(json.dumps({"subjects": subjects, "checksums": checksums}))


def test_stage_refuses_a_subject_without_an_attestation(tmp_path):
    write_record(
        tmp_path,
        [
            {
                "subject": "a.tar.gz",
                "sbom_path": "a.tar.gz.spdx.json",
                "sbom_format": "spdx",
                "predicate_types": [attest.SLSA, SPDX],
            },
            {"subject": "b.whl", "predicate_types": []},
        ],
    )
    with pytest.raises(CiwfError, match=r"'b.whl': \['https://slsa.dev/provenance/v1'\]"):
        publish.load_record(str(tmp_path), ["a.tar.gz", "a.tar.gz.spdx.json", "SHA256SUMS", "b.whl"], True)


def test_stage_refuses_a_subject_missing_only_its_sbom_predicate(tmp_path):
    write_record(
        tmp_path,
        [{"subject": "a.tar.gz", "sbom_path": "a.tar.gz.spdx.json", "sbom_format": "spdx", "predicate_types": [attest.SLSA]}],
    )
    with pytest.raises(CiwfError, match="spdx.dev"):
        publish.load_record(str(tmp_path), ["a.tar.gz", "a.tar.gz.spdx.json", "SHA256SUMS"], True)


def test_a_named_checksums_file_is_not_a_subject(tmp_path):
    write_record(
        tmp_path, [{"subject": "a.tar.gz", "sbom_path": "", "sbom_format": "", "predicate_types": [attest.SLSA]}], "CHECKSUMS.txt"
    )
    assert publish.load_record(str(tmp_path), ["a.tar.gz", "CHECKSUMS.txt"], True)[1] == "CHECKSUMS.txt"


def test_verify_requires_the_sbom_predicate_from_the_manifest():
    entry = {"name": "a.tar.gz", "sbom_path": "a.tar.gz.cdx.json", "sbom_format": "cyclonedx", "predicate_types": [attest.SLSA]}
    assert publish.missing_types(entry) == [attest.SBOM_TYPES["cyclonedx"]]
    with pytest.raises(CiwfError, match="no known format"):
        publish.required_types({"name": "x", "sbom_path": "x.json", "sbom_format": ""})


def test_a_require_rc_false_component_needs_no_candidate():
    w = World()
    merged = w.f.commit("lib-merged", files(lib="0.2.0"), on=("main",))
    w.f.tag("lib-v0.2.0", merged)
    g = w.gate()
    out = provenance.production(g, g.fams.classify("lib-v0.2.0"), merged)
    assert (out["component"], out["make-latest"]) == ("lib", "false")


def lib_world(extra: dict[str, str] | None = None) -> tuple[World, str]:
    w = World()
    lists = {".github/release-assets/lib.txt": "lib-{version}.crate\n"} | (extra or {})
    merged = w.f.commit("lib-merged", files(lib="0.2.0", extra=lists), on=("main",))
    w.f.branches["main"] = merged
    w.f.tag("lib-v0.2.0", merged)
    return w, merged


def test_rehearsal_reads_no_certificate(tmp_path):
    w, merged = lib_world()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "lib-0.2.0.crate").write_bytes(b"x")
    g = w.gate()
    out = provenance.rehearsal(g, g.fams.classify("lib-v0.2.0"), merged, "", str(tmp_path / "ev"), str(dist))
    assert json.loads(Path(out["rehearsal-file"]).read_text())["tag"] == "lib-v0.2.0"
    assert w.f.checks == [] and w.f.writes == []


def test_rehearsal_refuses_an_inventory_outside_the_delta(tmp_path):
    w, merged = lib_world()
    (tmp_path / "lib-0.2.0.crate").write_bytes(b"x")
    (tmp_path / "extra.bin").write_bytes(b"x")
    g = w.gate()
    with pytest.raises(CiwfError, match=r"extra \['extra.bin'\], missing \[\]"):
        provenance.rehearsal(g, g.fams.classify("lib-v0.2.0"), merged, "", str(tmp_path / "ev"), str(tmp_path))


def test_rehearsal_accepts_a_signed_off_delta(tmp_path):
    w, merged = lib_world({".github/release-assets/lib.shadow-delta.txt": "+extra.bin\n-lib-{version}.crate\n"})
    (tmp_path / "extra.bin").write_bytes(b"x")
    g = w.gate()
    provenance.rehearsal(g, g.fams.classify("lib-v0.2.0"), merged, "", str(tmp_path / "ev"), str(tmp_path))


def test_rehearsal_of_a_require_rc_false_component_needs_the_inventory(tmp_path):
    w, merged = lib_world()
    g = w.gate()
    with pytest.raises(CiwfError, match="pass dist-dir"):
        provenance.rehearsal(g, g.fams.classify("lib-v0.2.0"), merged, "", str(tmp_path))


def test_rehearsal_picks_the_highest_legacy_rc_across_families():
    w = World()
    for tag in ["v1.1.0-rc.9", "rc/v1.1.0-rc.10", "v1.1.0-rc.2"]:
        w.f.tag(tag, w.head)
    w.f.tag("v1.1.0-rc.11", w.base)  # another tree
    g = w.gate()
    assert provenance.newest_legacy_rc(g, g.fams.component("app"), "1.1.0", w.f.trees[w.head])[0] == "rc/v1.1.0-rc.10"


# --- T2 and the JSONPath subset -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("doc", "path", "want"),
    [
        ({"a": {"b": 1}}, "$.a.b", [1]),
        ({"a": [1, 2]}, "$.a[1]", [2]),
        ({"a": {"x-y": 3}}, "$.a['x-y']", [3]),
        ({"package": [{"name": "x", "version": "1"}, {"name": "y", "version": "2"}]}, "$.package[?(@.name=='y')].version", ["2"]),
        ({"a": [{"v": 1}, {"v": 2}]}, "$.a[*].v", [1, 2]),
        ({"a": {}}, "$.a.missing", []),
    ],
)
def test_jsonpath_values(doc, path, want):
    assert jsonpath.values(doc, path) == want


@pytest.mark.parametrize("path", ["a.b", "$..a", "$.a[?(@.n > 1)]"])
def test_unsupported_jsonpath_is_refused(path):
    with pytest.raises(CiwfError):
        jsonpath.parse(path)


def test_generic_tokens_follow_release_please_annotations():
    text = "a = 1.0.0 # x-release-please-version\nb = 2.0.0\n# x-release-please-start-version\nc 3.0.0-rc.1\n# x-release-please-end\nd 4.0.0\n"
    assert t2.generic_tokens(text) == ["1.0.0", "3.0.0-rc.1"]


def test_t2_fields_come_from_the_release_please_config():
    w = World()
    g = w.gate()
    labels = [f.label for f in t2.fields(g.fams, g.fams.component("lib"), g.config)]
    assert labels == [
        ".release-please-manifest.json:crates/lib",
        "crates/lib/Cargo.toml:$.package.version",
        "crates/lib/meta.json:$.version",
    ]


def test_a_virtual_workspace_reads_workspace_package_version():
    f = t2.Field("Cargo.toml", "toml", "$.package.version")
    assert t2.value(f, b'[workspace.package]\nversion = "2.0.0"\n') == "2.0.0"


def test_a_field_absent_at_both_commits_is_equal():
    f = t2.Field("x.json", "json", "$.version")
    assert t2.value(f, None) is None
    assert t2.value(f, b"{}") is None


# --- attest and release-publish helpers -----------------------------------------------------------


def test_subjects_exclude_side_files(tmp_path):
    for n in ["a.tar.gz", "a.tar.gz.spdx.json", "SHA256SUMS", "b.whl", "b.whl.minisig", "attest-record.json"]:
        (tmp_path / n).write_bytes(b"x")
    assert attest.subjects(str(tmp_path), "*", "SHA256SUMS") == ["a.tar.gz", "b.whl"]


def test_subjects_refuse_an_empty_match(tmp_path):
    with pytest.raises(CiwfError, match="match no file"):
        attest.subjects(str(tmp_path), "*.zip", "SHA256SUMS")


def test_subjects_refuse_more_than_the_unrolled_steps(tmp_path):
    for i in range(attest.MAX_SUBJECTS + 1):
        (tmp_path / f"f{i}").write_bytes(b"x")
    with pytest.raises(CiwfError, match="at most 32"):
        attest.subjects(str(tmp_path), "*", "SHA256SUMS")


def test_the_attest_action_unrolls_one_sbom_step_per_subject():
    action = yaml.safe_load((REPO_ROOT / "actions/attest/action.yml").read_text())
    sbom_steps = [s for s in action["runs"]["steps"] if s.get("name", "").startswith("attest / SBOM ")]
    assert len(sbom_steps) == attest.MAX_SUBJECTS
    assert sbom_steps[-1]["with"]["subject-path"] == f"${{{{ steps.plan.outputs.subject-{attest.MAX_SUBJECTS} }}}}"


def test_plan_writes_sums_over_subjects_and_sboms(tmp_path, monkeypatch):
    (tmp_path / "a.tar.gz").write_bytes(b"x")
    (tmp_path / "a.tar.gz.cdx.json").write_text("{}")
    out_file = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    monkeypatch.setenv("CIWF_DIST_DIR", str(tmp_path))
    attest.cmd_plan()
    sums = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert [line.split("  ")[1] for line in sums] == ["a.tar.gz", "a.tar.gz.cdx.json"]
    record = json.loads((tmp_path / "attest-record.json").read_text())["subjects"][0]
    assert (record["sbom_format"], record["predicate_types"][1]) == ("cyclonedx", "https://cyclonedx.org/bom")
    assert "sbom-1=" + os.path.join(str(tmp_path), "a.tar.gz.cdx.json") in out_file.read_text()


@pytest.mark.parametrize(
    ("name", "rank"), [("a.tar.gz", 0), ("a.tar.gz.spdx.json", 1), ("SHA256SUMS", 2), ("a.tar.gz.minisig", 3)]
)
def test_upload_order(name, rank):
    assert publish.upload_rank(name) == rank


def test_expected_assets_fill_placeholders_and_skip_comments():
    text = "# assets\napp-{version}.tar.gz\napp-{pep440}.whl  # wheel\n\n"
    assert publish.expected_assets(text, {"version": "1.0.0-rc.1", "pep440": "1.0.0rc1"}) == [
        "app-1.0.0-rc.1.tar.gz",
        "app-1.0.0rc1.whl",
    ]


# --- immutable releases (release-publish publish) ---------------------------------------------------


def test_an_immutable_release_has_no_problem():
    assert publish.immutable_problem({"tag_name": "v1.0.0", "immutable": True}) == ""


@pytest.mark.parametrize("value", [False, None])
def test_a_mutable_release_names_the_setting_and_the_opt_out(value):
    problem = publish.immutable_problem({"tag_name": "v1.0.0", "immutable": value})
    assert problem.startswith("release v1.0.0 is published but not immutable")
    assert "stays mutable" in problem and "release a new version" in problem
    assert "repos/{owner}/{repo}/immutable-releases" in problem and "immutable-releases: false" in problem


class _Reads:
    def __init__(self, answers: list[bool]) -> None:
        self.answers, self.paths = answers, []

    def get(self, path: str):
        self.paths.append(path)
        return {"id": 7, "immutable": self.answers.pop(0)}


def test_wait_immutable_rereads_until_the_release_reports_immutable():
    api, naps = _Reads([False, True]), []
    rel = publish.wait_immutable(api, {"id": 7, "immutable": False}, sleep=naps.append)  # type: ignore[arg-type]
    assert rel["immutable"] is True
    assert api.paths == ["/repos/{repo}/releases/7"] * 2 and len(naps) == 2


def test_wait_immutable_gives_up_after_its_tries():
    api = _Reads([False, False, False])
    rel = publish.wait_immutable(api, {"id": 7}, tries=3, sleep=lambda _s: None)  # type: ignore[arg-type]
    assert rel["immutable"] is False and len(api.paths) == 3


def test_wait_immutable_reads_nothing_when_the_patch_answer_is_immutable():
    api = _Reads([])
    assert publish.wait_immutable(api, {"id": 7, "immutable": True}, sleep=lambda _s: None)["immutable"] is True  # type: ignore[arg-type]
    assert api.paths == []
