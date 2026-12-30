"""T8 (design §6.11) and its guard T3 (§6.9) against an in-memory GitHub: candidate states,
certificate issue and revocation, every verdict row, and the refusal paths."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from ciwf import certify, families
from ciwf.gha import CiwfError
from ghfake import BOT, REPO, SLUG, Fake, FakeApi

FAMILIES = """
version: 1
base-branch: main
components:
  - name: app
    path: "."
    require-rc: true
    families:
      - {kind: stable}
      - {kind: rc, cut: true}
      - {kind: rc-legacy}
    gates:
      required: [{id: smoke, name: "gate / smoke", evidence: true}]
      optional: [{id: extra, name: "gate / extra"}]
  - name: lib
    path: crates/lib
    families:
      - {kind: component, prefix: "lib-"}
      - {kind: rc, prefix: "lib-"}
"""
CONFIG = {
    "packages": {
        ".": {"release-type": "rust"},
        "crates/lib": {"release-type": "rust", "extra-files": [{"type": "json", "path": "meta.json", "jsonpath": "$.version"}]},
    }
}


def files(app: str = "1.0.0", lib: str = "0.1.0", extra: dict[str, str] | None = None) -> dict[str, str]:
    out = {
        ".github/release-families.yml": FAMILIES,
        "release-please-config.json": json.dumps(CONFIG),
        ".release-please-manifest.json": json.dumps({".": app, "crates/lib": lib}),
        "Cargo.toml": f'[package]\nname = "app"\nversion = "{app}"\n',
        "crates/lib/Cargo.toml": f'[package]\nname = "lib"\nversion = "{lib}"\n',
        "crates/lib/meta.json": json.dumps({"version": lib}),
    }
    out.update(extra or {})
    return out


def must(value):
    """Narrow an optional for the type checker; a None here is a test failure."""
    if value is None:
        raise AssertionError("expected a value")
    return value


class World:
    """main at 1.0.0, release PR #7 at 1.1.0, and helpers for RC tags, runs and releases."""

    def __init__(self) -> None:
        self.f = Fake()
        self.base = self.f.commit("main", files(), on=("main",))
        self.f.branches["main"] = self.base
        self.head = self.f.commit("rp-head", files(app="1.1.0"))
        self.pr = self.f.pull(7, self.head, self.base)
        self.ro = FakeApi(self.f)
        self.rw = FakeApi(self.f, "app")

    def gate(self) -> certify.Gate:
        return certify.Gate(
            repo_name=REPO,
            ro=self.ro,
            rw=self.rw,
            fams=families.parse(FAMILIES),
            config=CONFIG,
            bot_login=BOT,
            app_slug=SLUG,
            default_branch="main",
        )

    def rc(self, tag: str = "v1.1.0-rc.1", commit: str | None = None, rid: int = 50, **run: Any) -> dict[str, Any]:
        commit = commit or self.head
        rec = {
            "record": "ciwf-candidate/v1",
            "component": "app",
            "version": "1.1.0",
            "release_pr": 7,
            "head_sha": commit,
            "base_sha": self.base,
        }
        self.f.tag(tag, commit, json.dumps(rec))
        return self.f.run(rid, tag, **run)

    def staged(
        self,
        tag: str = "v1.1.0-rc.1",
        rid: int = 50,
        attempt: int = 1,
        *,
        assets: dict[str, bytes] | None = None,
        author: str = BOT,
        **override: Any,
    ) -> dict[str, Any]:
        assets = assets if assets is not None else {"app-1.1.0-rc.1.tar.gz": b"bytes"}
        commit = self.f.tags[tag]["sha"]
        manifest = {
            "tag": tag,
            "component": "app",
            "version": "1.1.0",
            "sha": commit,
            "tree": self.f.trees[commit],
            "run_id": rid,
            "staged_attempt": attempt,
            "assets": [{"name": n, "sha256": hashlib.sha256(b).hexdigest()} for n, b in assets.items()],
        }
        manifest.update(override)
        rel = self.f.release(tag, assets, author=author, manifest=manifest)
        return manifest | {"_release": rel}

    def gate_job(
        self,
        rid: int,
        attempt: int = 1,
        conclusion: str = "success",
        *,
        evidence: bool = True,
        jid: int | None = None,
        name: str = "gate / smoke",
    ) -> None:
        tag = self.f.runs[rid]["head_branch"]
        commit = self.f.tags[tag]["sha"]
        jid = jid or self.f.new_id()
        self.f.jobs.setdefault(rid, []).append(
            {
                "id": jid,
                "name": name,
                "run_attempt": attempt,
                "conclusion": conclusion,
                "head_sha": commit,
                "completed_at": f"t{attempt}",
            }
        )
        if evidence and conclusion == "success" and name == "gate / smoke":
            rel = next(r for r in self.f.releases if r["tag_name"] == tag)
            mblob = next(self.f.blobs[a["id"]] for a in rel["assets"] if a["name"] == "release-manifest.json")
            payload = {
                "gate": "smoke",
                "job_id": jid,
                "run_attempt": attempt,
                "tag": tag,
                "sha": commit,
                "manifest_sha256": hashlib.sha256(mblob).hexdigest(),
            }
            self.f.evidence(rid, f"gate-evidence-smoke-a{attempt}", payload)

    def candidate_ok(self, tag: str = "v1.1.0-rc.1", rid: int = 50) -> None:
        self.rc(tag, rid=rid)
        self.staged(tag, rid)
        self.gate_job(rid)

    def verdict(self, target: certify.Target | None = None, g: certify.Gate | None = None) -> certify.Verdict:
        g = g or self.gate()
        return certify.Judge(g, self.f.queue).verdict(target or certify.Target("pr", 7, self.base, self.head))


# --- tag families (§6.8) --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "component", "kind", "version", "rc"),
    [
        ("v1.2.3", "app", "stable", "1.2.3", None),
        ("v1.2.3-rc.4", "app", "rc", "1.2.3", 4),
        ("rc/v1.2.3-rc.10", "app", "rc-legacy", "1.2.3", 10),
        ("lib-v0.1.0", "lib", "component", "0.1.0", None),
        ("lib-v0.1.0-rc.1", "lib", "rc", "0.1.0", 1),
    ],
)
def test_each_family_parses_its_tags(tag, component, kind, version, rc):
    p = families.parse(FAMILIES).classify(tag)
    assert (p.component, p.kind, p.version, p.rc) == (component, kind, version, rc)


@pytest.mark.parametrize(
    "tag",
    [
        "v1.2",
        "v01.2.3",
        "v1.2.3-rc.0",
        "v1.2.3-rc.01",
        "v1.2.3-beta.1",
        "1.2.3",
        "lib-v1.2.3-rc",
        "other-v1.0.0",
        "rc/lib-v1.0.0-rc.1",
        "v1.2.3 ",
    ],
)
def test_a_tag_outside_every_family_is_refused(tag):
    with pytest.raises(CiwfError, match="matches no tag family"):
        families.parse(FAMILIES).classify(tag)


def test_a_legacy_prefix_is_named_in_the_refusal():
    fams = families.parse(FAMILIES + "legacy: [old-]\n")
    with pytest.raises(CiwfError, match="legacy tag"):
        fams.classify("old-v1.0.0")


def test_overlapping_parsers_are_refused_at_classify():
    text = (
        FAMILIES
        + """  - name: dup
    families: [{kind: stable, parser: '^v(?P<version>1\\.2\\.3)$', example: v1.2.3}]
"""
    )
    fams = families.parse(text)
    with pytest.raises(CiwfError, match="more than one family"):
        fams.classify("v1.2.3")
    assert any("also matches" in p for p in families.check(fams))


def test_the_shipped_table_checks_clean():
    assert families.check(families.parse(FAMILIES)) == []


def test_a_push_filter_that_misses_its_example_is_reported():
    text = FAMILIES.replace('{kind: component, prefix: "lib-"}', '{kind: component, prefix: "lib-", push: "lib/v*"}')
    assert "lib/component: push filter lib/v* does not admit lib-v1.2.3" in families.check(families.parse(text))


def test_patterns_render_from_the_table():
    pats = families.patterns(families.parse(FAMILIES))
    assert pats["push"] == ["lib-v[0-9]*", "rc/v[0-9]*", "v[0-9]*"]
    assert "refs/tags/rc/v[0-9]*" in pats["ruleset-create"]


def test_glob_star_does_not_cross_a_slash():
    assert families.glob_match("v[0-9]*", "v1.2.3")
    assert not families.glob_match("v*", "v1/x")
    assert families.glob_match("release-please--*", "release-please--branches--main")


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("version: 2\ncomponents: []\n", "version: 1"),
        ("version: 1\ncomponents: [{name: a, families: [{kind: nope}]}]\n", "kind must be"),
        ("version: 1\ncomponents: [{name: a, require-rc: true, families: [{kind: stable}]}]\n", "no rc family"),
        ("version: 1\ncomponents: [{name: a, families: [{kind: stable, cut: true}]}]\n", "cut: true"),
        ("version: 1\ncomponents: [{name: a, families: [{kind: stable, parser: '^x$'}]}]\n", "literal example"),
        ("version: 1\ncomponents: [{name: a, signing: maybe, families: [{kind: stable}]}]\n", "signing"),
    ],
)
def test_a_bad_families_file_is_refused(text, match):
    with pytest.raises(CiwfError, match=match):
        families.parse(text)


@pytest.mark.parametrize(("version", "pep"), [("1.2.3", "1.2.3"), ("1.2.3-rc.4", "1.2.3rc4")])
def test_pep440(version, pep):
    assert families.pep440(version) == pep


# --- part C: verdicts for a release PR ------------------------------------------------------------


def test_v7_release_pr_with_no_candidate_fails():
    v = World().verdict()
    assert (v.row, v.state) == ("V7", "failure")
    assert "cut a candidate for app" in v.description


def test_v6_a_running_candidate_is_pending():
    w = World()
    w.rc(status="in_progress", conclusion=None)
    v = w.verdict()
    assert (v.row, v.state) == ("V6", "pending")


def test_v6_a_completed_uncertified_candidate_is_pending():
    w = World()
    w.candidate_ok()
    v = w.verdict()
    assert (v.row, v.state, v.description) == ("V6", "pending", "candidate v1.1.0-rc.1 awaiting certification")


def test_v5_a_certified_candidate_passes():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    v = w.verdict()
    assert (v.row, v.state, v.description) == ("V5", "success", "certified v1.1.0-rc.1")


def test_a_certificate_from_another_app_never_counts():
    w = World()
    w.candidate_ok()
    w.f.check_for(w.head, "ciwf/candidate: app", "50/1", "success", slug="someone-else")
    assert must(w.gate().candidate("v1.1.0-rc.1")).state == certify.A2


def test_a_certificate_for_an_older_attempt_never_counts():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    w.f.runs[50].update(run_attempt=2, status="in_progress", conclusion=None)
    v = w.verdict()
    assert (v.row, v.state) == ("V6", "pending")
    w.f.runs[50].update(status="completed", conclusion="failure")
    assert w.verdict().row == "V7"


def test_a_moved_tag_refuses_a_certified_candidate():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    w.f.tags["v1.1.0-rc.1"]["obj"] = "moved"
    w.f.tags["v1.1.0-rc.1"]["annotated"] = False
    w.f.tags["v1.1.0-rc.1"]["sha"] = w.base
    cand = w.gate().candidate("v1.1.0-rc.1")
    assert cand is None or cand.state != certify.A3
    assert w.verdict().row == "V7"


def test_a_changed_asset_refuses_a_certified_candidate():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    rel = w.f.releases[0]
    asset = next(a for a in rel["assets"] if a["name"].endswith(".tar.gz"))
    asset["digest"] = "sha256:" + "0" * 64
    cand = must(w.gate().candidate("v1.1.0-rc.1"))
    assert (cand.state, cand.reason) == (certify.A4, "T3 row 4: asset app-1.1.0-rc.1.tar.gz changed since staging")


def test_a_candidate_with_another_tree_does_not_count():
    w = World()
    other = w.f.commit("other", files(app="1.1.0", extra={"x": "1"}))
    w.rc(commit=other)
    w.staged()
    w.gate_job(50)
    assert w.verdict().row == "V7"


def test_v4_release_pr_changing_no_release_owned_field_fails():
    w = World()
    same = w.f.commit("same", files(extra={"README.md": "x"}))
    w.f.pull(7, same, w.base)
    v = w.verdict(certify.Target("pr", 7, w.base, same))
    assert (v.row, v.state) == ("V4", "failure")


def test_v5_a_require_rc_false_component_passes_without_a_candidate():
    w = World()
    head = w.f.commit("lib-bump", files(lib="0.2.0"))
    w.f.pull(7, head, w.base)
    v = w.verdict(certify.Target("pr", 7, w.base, head))
    assert (v.row, v.state, v.description) == ("V5", "success", "require-rc false: lib")


def test_v1_a_read_failure_is_unresolved():
    w = World()
    w.f.fail.add(r"/contents/")
    v = w.verdict()
    assert (v.row, v.state) == ("V1", "failure")
    assert v.description.startswith("unresolved:")


def test_a_malformed_release_owned_file_is_unresolved():
    w = World()
    bad = w.f.commit("bad", files(app="1.1.0", extra={"crates/lib/meta.json": "{nope"}))
    w.f.pull(7, bad, w.base)
    v = w.verdict(certify.Target("pr", 7, w.base, bad))
    assert v.row == "V1"


# --- part C: non-release PRs and identity ---------------------------------------------------------


def test_v2_an_ordinary_pr_passes():
    w = World()
    head = w.f.commit("feature", files(extra={"src.rs": "fn main() {}"}))
    w.f.pull(8, head, w.base, release=False)
    v = w.verdict(certify.Target("pr", 8, w.base, head))
    assert (v.row, v.state) == ("V2", "success")


@pytest.mark.parametrize(
    "field_files", [files(app="9.9.9"), files(lib="0.1.0", extra={"crates/lib/meta.json": '{"version": "5.0.0"}'})]
)
def test_v3_an_ordinary_pr_changing_a_release_owned_field_fails(field_files):
    w = World()
    head = w.f.commit("sneaky", field_files)
    w.f.pull(8, head, w.base, release=False)
    v = w.verdict(certify.Target("pr", 8, w.base, head))
    assert (v.row, v.state) == ("V3", "failure")


def test_a_fork_pr_by_the_bot_login_is_not_a_release_pr():
    w = World()
    w.f.pull(9, w.head, w.base, fork=True)
    v = w.verdict(certify.Target("pr", 9, w.base, w.head))
    assert v.row == "V3"


def test_a_bot_pr_on_another_head_ref_is_not_a_release_pr():
    w = World()
    w.f.pull(9, w.head, w.base, ref="bot-chore")
    assert w.verdict(certify.Target("pr", 9, w.base, w.head)).row == "V3"


# --- part C: merge-queue heads ----------------------------------------------------------------------


def queue_entry(pos: int, pr: int, head: str, base: str) -> dict[str, Any]:
    return {"position": pos, "headCommit": {"oid": head}, "baseCommit": {"oid": base}, "pullRequest": {"number": pr}}


def test_v9_an_ordinary_group_passes():
    w = World()
    head = w.f.commit("feat", files(extra={"a": "1"}))
    w.f.pull(8, head, w.base, release=False)
    w.f.queue = [queue_entry(1, 8, head, w.base)]
    v = w.verdict(certify.Target("queue", 8, w.base, head))
    assert (v.row, v.state) == ("V9", "success")


def test_v10_a_group_changing_a_release_owned_field_without_a_release_pr_fails():
    w = World()
    head = w.f.commit("feat", files(app="2.0.0"))
    w.f.pull(8, head, w.base, release=False)
    w.f.queue = [queue_entry(1, 8, head, w.base)]
    assert w.verdict(certify.Target("queue", 8, w.base, head)).row == "V10"


def test_v10_covers_the_entries_ahead_of_an_ordinary_group():
    # HEADGREEN: A merges on the result of B's group, so B's verdict must cover A's changes too.
    w = World()
    ahead = w.f.commit("feat-a", files(app="2.0.0"))
    head = w.f.commit("feat-b", files(app="2.0.0"))
    w.f.pull(8, ahead, w.base, release=False)
    w.f.pull(9, head, ahead, release=False)
    w.f.queue = [queue_entry(1, 8, ahead, w.base), queue_entry(2, 9, head, ahead)]
    w.ro.merge_base_override = {head: w.base}
    assert w.verdict(certify.Target("queue", 9, ahead, head)).row == "V10"


def test_an_ordinary_group_without_a_merge_base_is_unresolved():
    w = World()
    head = w.f.commit("feat", files())
    w.f.pull(8, head, w.base, release=False)
    w.f.queue = [queue_entry(1, 8, head, w.base)]
    w.f.fail.add("/compare/")
    v = w.verdict(certify.Target("queue", 8, w.base, head))
    assert v.state == "failure" and v.description.startswith("unresolved")


def test_an_ordinary_group_whose_head_is_already_merged_is_unresolved():
    # The merge base is the head itself, so the comparison would be of identical trees.
    w = World()
    head = w.f.commit("feat", files())
    w.f.pull(8, head, w.base, release=False)
    w.f.queue = [queue_entry(1, 8, head, w.base)]
    w.ro.merge_base_override = {head: head}
    v = w.verdict(certify.Target("queue", 8, w.base, head))
    assert v.state == "failure" and v.description.startswith("unresolved")


def test_v11_a_release_pr_grouped_with_others_fails():
    w = World()
    other = w.f.commit("feat", files(extra={"a": "1"}))
    w.f.pull(8, other, w.base, release=False)
    w.f.queue = [queue_entry(1, 8, other, w.base), queue_entry(2, 7, w.head, w.base)]
    v = w.verdict(certify.Target("queue", 7, w.base, w.head))
    assert (v.row, v.description) == ("V11", "queue the release PR alone")


def test_v12_a_lone_release_group_follows_its_candidate():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    w.f.queue = [queue_entry(1, 7, w.head, w.base)]
    v = w.verdict(certify.Target("queue", 7, w.base, w.head), g)
    assert (v.row, v.state) == ("V12/V5", "success")


def test_v8_a_head_outside_the_queue_is_unresolved():
    w = World()
    v = w.verdict(certify.Target("queue", 7, w.base, w.head))
    assert (v.row, v.state) == ("V8", "failure")


def test_v8_a_head_ref_naming_another_pr_is_unresolved():
    w = World()
    w.f.queue = [queue_entry(1, 7, w.head, w.base)]
    t = certify.Target("queue", 0, w.base, w.head, "refs/heads/gh-readonly-queue/main/pr-99-abc")
    assert w.verdict(t).row == "V8"


# --- B7 step 1: issue (T3 rows 1-9) and revoke ------------------------------------------------------


def issued(w: World) -> tuple[str, dict[str, Any]]:
    g = w.gate()
    cand = must(g.candidate("v1.1.0-rc.1"))
    g.issue(cand)
    check = w.f.checks[-1]
    return check["conclusion"], check


def test_issue_writes_a_success_certificate_with_the_t3_record():
    w = World()
    w.candidate_ok()
    conclusion, check = issued(w)
    assert conclusion == "success"
    assert (check["name"], check["external_id"], check["head_sha"]) == ("ciwf/candidate: app", "50/1", w.head)
    record = json.loads(check["output"]["text"])
    assert record["certified_attempt"] == 1
    assert [g["name"] for g in record["gates"]] == ["gate / smoke"]


@pytest.mark.parametrize(
    ("setup", "row"),
    [
        (lambda w: w.f.releases[0].update(author={"login": "dev"}), "T3 row 3"),
        (lambda w: w.f.releases[0].update(draft=True), "T3 row 3"),
        (lambda w: w.f.jobs[50].clear(), "T3 row 6"),
        (lambda w: w.f.jobs[50][0].update(conclusion="failure"), "T3 row 5"),
        (lambda w: w.f.artifacts[50].clear(), "T3 row 7"),
    ],
)
def test_issue_refuses_on_each_t3_row(setup, row):
    w = World()
    w.candidate_ok()
    setup(w)
    g = w.gate()
    cand = must(g.candidate("v1.1.0-rc.1"))
    g.issue(cand)
    check = w.f.checks[-1]
    assert check["conclusion"] == "failure"
    assert check["output"]["title"].startswith(row)


@pytest.mark.parametrize("change", [{"event": "workflow_dispatch"}, {"path": ".github/workflows/other.yml"}])
def test_a_run_that_is_not_a_push_of_the_release_workflow_is_no_candidate(change):
    w = World()
    w.candidate_ok()
    w.f.runs[50].update(change)
    assert must(w.gate().candidate("v1.1.0-rc.1")).state == certify.NONE
    assert w.verdict().row == "V7"


def test_t3_row_1_refuses_a_run_on_another_tag():
    w = World()
    w.candidate_ok()
    g = w.gate()
    cand = must(g.candidate("v1.1.0-rc.1"))
    cand.run = dict(must(cand.run), head_branch="v1.1.0-rc.9")
    g.issue(cand)
    assert w.f.checks[-1]["output"]["title"].startswith("T3 row 1")


def test_issue_refuses_a_manifest_for_another_run():
    w = World()
    w.rc()
    w.staged(run_id=999)
    w.gate_job(50)
    conclusion, check = issued(w)
    assert conclusion == "failure"
    assert "T3 row 3: manifest fields run_id" in check["output"]["title"]


def test_issue_refuses_an_extra_asset():
    w = World()
    w.candidate_ok()
    w.f._asset(w.f.releases[0], "sneaky.bin", b"x")
    conclusion, check = issued(w)
    assert (conclusion, check["output"]["title"]) == (
        "failure",
        "T3 row 4: assets differ from the manifest (extra ['sneaky.bin'], missing [])",
    )


def test_issue_refuses_evidence_for_another_manifest():
    w = World()
    w.rc()
    w.staged()
    w.gate_job(50, evidence=False)
    job = w.f.jobs[50][0]
    w.f.evidence(
        50,
        "gate-evidence-smoke-a1",
        {
            "gate": "smoke",
            "job_id": job["id"],
            "run_attempt": 1,
            "tag": "v1.1.0-rc.1",
            "sha": w.head,
            "manifest_sha256": "0" * 64,
        },
    )
    conclusion, check = issued(w)
    assert (conclusion, check["output"]["title"]) == ("failure", "T3 row 7: gate-evidence-smoke-a1 names another manifest_sha256")


def test_the_effective_gate_job_is_the_newest_up_to_the_certified_attempt():
    w = World()
    w.rc(attempt=2)
    w.staged(attempt=1)
    w.gate_job(50, attempt=1, conclusion="failure")
    w.gate_job(50, attempt=2)
    conclusion, check = issued(w)
    assert conclusion == "success"
    assert json.loads(check["output"]["text"])["gates"][0]["run_attempt"] == 2


def test_a_skipped_optional_gate_is_recorded_not_refused():
    w = World()
    w.candidate_ok()
    w.f.jobs[50].append({"id": 1, "name": "gate / extra", "run_attempt": 1, "conclusion": "skipped", "head_sha": w.head})
    conclusion, check = issued(w)
    assert conclusion == "success"
    assert json.loads(check["output"]["text"])["gates"][1]["conclusion"] == "skipped"


def test_a_failed_optional_gate_refuses():
    w = World()
    w.candidate_ok()
    w.f.jobs[50].append({"id": 1, "name": "gate / extra", "run_attempt": 1, "conclusion": "failure", "head_sha": w.head})
    conclusion, check = issued(w)
    assert (conclusion, check["output"]["title"]) == ("failure", "T3 row 8: gate gate / extra is failure in attempt 1")


def test_a_failed_rerun_revokes_the_older_certificate():
    w = World()
    w.candidate_ok()
    issued(w)
    w.f.runs[50].update(run_attempt=2, conclusion="failure")
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    check = w.f.checks[-1]
    assert (check["external_id"], check["conclusion"], check["output"]["title"]) == (
        "50/2",
        "failure",
        "revoked: attempt 2 failure",
    )


def test_a_missing_checks_grant_names_the_fix():
    w = World()
    w.candidate_ok()
    g = w.gate()

    def denied(method, path, payload=None):
        raise certify.ApiError(method, path, 403, "Resource not accessible by integration")

    w.rw.send = denied  # type: ignore[method-assign]
    with pytest.raises(CiwfError, match="checks: write"):
        g.issue(must(g.candidate("v1.1.0-rc.1")))


# --- the writers -------------------------------------------------------------------------------------


def test_reconcile_certifies_before_it_judges():
    w = World()
    w.candidate_ok()
    g = w.gate()
    certify.run_reconcile(g, "workflow_run", {"workflow_run": w.f.runs[50]})
    assert [c["conclusion"] for c in w.f.checks] == ["success"]
    assert [(s["state"], s["sha"]) for s in w.f.statuses] == [("success", w.head)]


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_target"])
def test_reconcile_finds_a_completed_candidate_without_its_trigger(event_name):
    w = World()
    w.candidate_ok()
    certify.run_reconcile(w.gate(), event_name, {"pull_request": w.pr})
    assert must(w.f.status_of(w.head))["state"] == "success"


def test_reconcile_posts_an_unchanged_status_once():
    w = World()
    certify.run_reconcile(w.gate(), "workflow_dispatch", {})
    certify.run_reconcile(w.gate(), "workflow_dispatch", {})
    assert len(w.f.statuses) == 1


def test_reconcile_judges_the_retained_queue_head_absent_from_the_listing():
    w = World()
    w.f.branches["gh-readonly-queue/main/pr-7-abc"] = w.head
    event = {"merge_group": {"base_sha": w.base, "head_sha": w.head, "head_ref": "refs/heads/gh-readonly-queue/main/pr-7-abc"}}
    certify.run_reconcile(w.gate(), "merge_group", event)
    # The listing never shows it, so membership is unresolved (V8) but the head still gets a status.
    assert must(w.f.status_of(w.head))["state"] == "failure"


def test_reconcile_discards_a_retained_head_whose_ref_is_gone():
    w = World()
    w.f.pulls.clear()
    event = {"merge_group": {"base_sha": w.base, "head_sha": w.head, "head_ref": "refs/heads/gh-readonly-queue/main/pr-7-abc"}}
    certify.run_reconcile(w.gate(), "merge_group", event)
    assert w.f.statuses == []


def test_reconcile_fails_loudly_when_the_release_pr_listing_fails(tmp_path, monkeypatch):
    w = World()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    w.f.fail.add(r"/pulls$")
    assert certify.run_reconcile(w.gate(), "workflow_dispatch", {}) == 1
    assert w.f.statuses == []
    assert "- read error: release PRs:" in summary.read_text()


def test_reconcile_fails_loudly_when_the_queue_listing_fails():
    w = World()
    w.f.fail.add(r"/graphql")
    assert certify.run_reconcile(w.gate(), "workflow_dispatch", {}) == 1


def test_reconcile_keeps_exit_0_when_every_target_still_gets_a_status(tmp_path, monkeypatch):
    w = World()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    w.f.fail.add(r"/pulls/7$")
    assert certify.run_reconcile(w.gate(), "workflow_dispatch", {}) == 0
    assert must(w.f.status_of(w.head))["state"] == "failure"
    assert "unresolved: re-read of the target failed" in summary.read_text()


def test_reconcile_keeps_exit_0_when_the_queue_listing_recovers_on_retry(monkeypatch):
    w = World()
    w.f.branches["gh-readonly-queue/main/pr-7-abc"] = w.head
    w.f.queue.append({"position": 1, "headCommit": {"oid": w.head}, "baseCommit": {"oid": w.base}, "pullRequest": {"number": 7}})
    event = {"merge_group": {"base_sha": w.base, "head_sha": w.head, "head_ref": "refs/heads/gh-readonly-queue/main/pr-7-abc"}}
    real = certify.list_queue
    calls = []

    def fails_once(gate):
        calls.append(1)
        if len(calls) == 1:
            raise certify.ApiError("POST", "/graphql", 500, "boom")
        return real(gate)

    monkeypatch.setattr(certify, "list_queue", fails_once)
    assert certify.run_reconcile(w.gate(), "merge_group", event) == 0
    assert len(calls) > 1
    assert must(w.f.status_of(w.head))


def test_w1_never_writes_a_release_pr_head():
    w = World()
    certify.run_pr(w.gate(), {"pull_request": w.pr})
    assert w.f.statuses == []


def test_w1_needs_a_pull_request_payload():
    w = World()
    with pytest.raises(CiwfError, match="pull_request or pull_request_target"):
        certify.run_pr(w.gate(), {})


def test_w1_never_writes_a_head_shared_with_a_release_pr():
    w = World()
    p = w.f.pull(8, w.head, w.base, release=False)
    certify.run_pr(w.gate(), {"pull_request": p})
    assert w.f.statuses == []


def test_w1_posts_v3_on_an_ordinary_pr():
    w = World()
    head = w.f.commit("sneaky", files(app="9.9.9"))
    p = w.f.pull(8, head, w.base, release=False)
    certify.run_pr(w.gate(), {"pull_request": p})
    assert must(w.f.status_of(head))["state"] == "failure"


def test_w1_writes_nothing_when_the_release_pr_listing_fails():
    w = World()
    head = w.f.commit("feat", files(extra={"a": "1"}))
    p = w.f.pull(8, head, w.base, release=False)
    w.f.fail.add(r"/pulls$")
    with pytest.raises(CiwfError, match="left unwritten"):
        certify.run_pr(w.gate(), {"pull_request": p})
    assert w.f.statuses == []


def test_w2_posts_v1_when_the_final_reread_fails(monkeypatch):
    w = World()
    w.candidate_ok()
    g = w.gate()
    monkeypatch.setattr(certify, "reread", lambda _g, _t: (None, "re-read of the target failed: GET /pulls/7: 500 boom"))
    certify.run_reconcile(g, "workflow_dispatch", {})
    s = must(w.f.status_of(w.head))
    assert (s["state"], s["description"]) == ("failure", "unresolved: re-read of the target failed: GET /pulls/7: 500 boom")


def test_reread_failure_is_unresolved_not_kept():
    w = World()
    w.f.fail.add(r"/pulls/7$")
    assert certify.reread(w.gate(), certify.Target("pr", 7, w.base, w.head))[0] is None


def test_a_replaced_manifest_refuses_a_certified_candidate():
    w = World()
    w.candidate_ok()
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    rel = w.f.releases[0]
    rel["assets"] = [a for a in rel["assets"] if a["name"] != "release-manifest.json"]
    w.f._asset(rel, "release-manifest.json", b'{"other": true}')
    cand = must(w.gate().candidate("v1.1.0-rc.1"))
    assert (cand.state, cand.reason) == (certify.A4, "release-manifest.json changed since certification")


def test_a_mutable_release_is_refused_by_default():
    w = World()
    w.candidate_ok()
    w.f.releases[0]["immutable"] = False
    conclusion, check = issued(w)
    assert conclusion == "failure"
    assert check["output"]["title"].startswith("T3 row 3: release v1.1.0-rc.1 is not immutable")


def test_immutable_releases_false_accepts_a_mutable_release():
    w = World()
    w.candidate_ok()
    w.f.releases[0]["immutable"] = False
    g = w.gate()
    g.fams = families.parse(FAMILIES + "immutable-releases: false\n")
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    assert w.f.checks[-1]["conclusion"] == "success"


def test_top_level_extra_files_are_release_owned():
    w = World()
    config = {
        "extra-files": [{"type": "json", "path": "root.json", "jsonpath": "$.v"}],
        "packages": {".": {"release-type": "rust"}, "crates/lib": {}},
    }
    w.f.files[w.base]["crates/lib/root.json"] = b'{"v": "1"}'
    head = w.f.commit("root-field", files(extra={"crates/lib/root.json": '{"v": "9"}'}))
    w.f.pull(8, head, w.base, release=False)
    g = w.gate()
    g.config = config
    v = certify.Judge(g, []).verdict(certify.Target("pr", 8, w.base, head))
    assert v.row == "V3"


def test_the_default_release_type_is_node():
    from ciwf import t2

    g = World().gate()
    labels = [f.label for f in t2.fields(g.fams, g.fams.component("lib"), {"packages": {"crates/lib": {}}})]
    assert "crates/lib/package.json:$.version" in labels
