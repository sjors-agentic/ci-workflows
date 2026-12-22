"""The heavy tier in the release gate (docs/test-tiers.md, docs/rc-gate.md): with require-rc false the
release PR's own heavy run decides V5-V7; with require-rc true the heavy gate joins the candidate's
required gates, so a failed heavy job means no certificate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from ciwf import certify, families
from ciwf.gha import CiwfError
from gha_expr import render
from ghfake import REPO
from test_certify import FAMILIES, World, files, must

HEAVY = "heavy / heavy-gate"
HEAVY_FAMILIES = FAMILIES + f'heavy:\n  job: "{HEAVY}"\n  workflow: .github/workflows/ci.yml\n'


class HeavyWorld(World):
    """World with a heavy tier, and release PR #7 bumping lib (require-rc false) only."""

    def __init__(self) -> None:
        super().__init__()
        self.lib_head = self.f.commit("lib-bump", files(lib="0.2.0"))
        self.f.pull(7, self.lib_head, self.base)

    def gate(self) -> certify.Gate:
        g = super().gate()
        g.fams = families.parse(HEAVY_FAMILIES)
        return g

    def ci_run(
        self,
        rid: int,
        *,
        sha: str | None = None,
        status: str = "completed",
        conclusion: str | None = "success",
        attempt: int = 1,
        path: str = ".github/workflows/ci.yml",
        event: str = "pull_request",
        branch: str = "release-please--branches--main",
        repo: str = REPO,
        prs: tuple[int, ...] = (7,),
    ) -> dict[str, Any]:
        r = {
            "id": rid,
            "head_branch": branch,
            "head_repository": {"full_name": repo},
            "pull_requests": [{"number": n} for n in prs],
            "head_sha": sha or self.lib_head,
            "status": status,
            "conclusion": conclusion,
            "run_attempt": attempt,
            "path": path,
            "event": event,
        }
        self.f.runs[rid] = r
        return r

    def ci_job(
        self,
        rid: int,
        conclusion: str | None = "success",
        *,
        attempt: int = 1,
        name: str = HEAVY,
        steps: tuple[tuple[str, str | None], ...] = (),
    ) -> None:
        self.f.jobs.setdefault(rid, []).append(
            {
                "id": self.f.new_id(),
                "name": name,
                "run_attempt": attempt,
                "status": "completed" if conclusion else "in_progress",
                "conclusion": conclusion,
                "head_sha": self.f.runs[rid]["head_sha"],
                "completed_at": f"t{attempt}" if conclusion else None,
                "steps": [{"name": n, "conclusion": c} for n, c in steps],
            }
        )

    def lib_verdict(self) -> certify.Verdict:
        return self.verdict(certify.Target("pr", 7, self.base, self.lib_head))


# --- require-rc false: the release PR's heavy run ------------------------------------------------


def test_v6_no_heavy_run_yet_is_pending():
    v = HeavyWorld().lib_verdict()
    assert (v.row, v.state, v.description) == (
        "V6",
        "pending",
        f"heavy: no ci.yml run for #7 on {HeavyWorld().lib_head[:12]} yet",
    )


def test_v6_a_running_heavy_run_is_pending():
    w = HeavyWorld()
    w.ci_run(300, status="in_progress", conclusion=None)
    w.ci_job(300, None)
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V6", "pending", f"heavy {HEAVY} running in run 300")


def test_v5_a_green_heavy_run_passes():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V5", "success", "require-rc false: lib; heavy passed in run 300")


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out"])
def test_v7_a_heavy_job_that_did_not_pass_fails(conclusion):
    w = HeavyWorld()
    w.ci_run(300, conclusion="failure")
    w.ci_job(300, conclusion)
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V7", "failure", f"heavy {HEAVY} {conclusion} in run 300")


def test_v7_a_completed_run_without_the_heavy_job_fails():
    # plan.heavy was false, so the caller's heavy job was skipped and its gate never ran.
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "skipped", name="heavy")
    v = w.lib_verdict()
    assert (v.row, v.state) == ("V7", "failure")
    assert "did not run in run 300" in v.description


# --- ci-gate.yml with heavy-gate true: the verdict job's heavy-gate step stands in for the gate job ---

VERDICT = "ci-gate / verdict"


def test_v5_a_green_heavy_gate_job_passes_without_reading_the_verdict():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    w.ci_job(300, "failure", name=VERDICT, steps=(("heavy-gate", "failure"),))
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V5", "success", "require-rc false: lib; heavy passed in run 300")


@pytest.mark.parametrize("gate_job", [None, "skipped"], ids=["absent", "skipped-by-heavy.yml-gate-false"])
def test_v5_without_the_heavy_gate_job_a_green_heavy_gate_step_passes(gate_job):
    w = HeavyWorld()
    w.ci_run(300)
    if gate_job:
        w.ci_job(300, gate_job)
    w.ci_job(300, "success", name=VERDICT, steps=(("gate", "success"), ("heavy-gate", "success")))
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V5", "success", "require-rc false: lib; heavy passed in run 300")


def test_v7_without_the_heavy_gate_job_a_skipped_heavy_gate_step_fails():
    # The heavy job was skipped, so ci-gate skipped its heavy-gate step; the verdict itself may pass.
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success", name=VERDICT, steps=(("heavy-gate", "skipped"), ("gate", "success")))
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == (
        "V7",
        "failure",
        f"heavy: step heavy-gate of {VERDICT} skipped in run 300",
    )


def test_v7_without_the_heavy_gate_job_or_the_heavy_gate_step_fails():
    # A ci-gate verdict without heavy-gate true has no such step, and never stands in for the gate job.
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success", name=VERDICT, steps=(("gate", "success"),))
    v = w.lib_verdict()
    assert (v.row, v.state) == ("V7", "failure")
    assert f"heavy {HEAVY} did not run in run 300" in v.description


def test_v7_a_green_heavy_gate_step_in_a_failed_verdict_fails():
    w = HeavyWorld()
    w.ci_run(300, conclusion="failure")
    w.ci_job(300, "failure", name=VERDICT, steps=(("heavy-gate", "success"), ("gate", "failure")))
    v = w.lib_verdict()
    assert (v.row, v.state) == ("V7", "failure")
    assert f"heavy {VERDICT} failure in run 300" in v.description


def test_v6_a_running_verdict_with_a_heavy_gate_step_is_pending():
    w = HeavyWorld()
    w.ci_run(300, status="in_progress", conclusion=None)
    w.ci_job(300, None, name=VERDICT, steps=(("heavy-gate", None),))
    v = w.lib_verdict()
    assert (v.row, v.state, v.description) == ("V6", "pending", f"heavy {VERDICT} running in run 300")


def test_heavy_fold_job_names_another_verdict_job():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success", name="gate / verdict", steps=(("heavy-gate", "success"),))
    g = w.gate()
    g.fams = families.parse(FAMILIES + 'heavy:\n  fold-job: "gate / verdict"\n')
    assert g.heavy_result(w.lib_head, {"number": 7, "head": {"ref": "release-please--branches--main"}})[0] == "success"


@pytest.mark.parametrize(
    "run",
    [
        {"path": ".github/workflows/other.yml"},
        {"event": "push"},
        {"sha": "f" * 40},
        {"branch": "feature-8", "prs": (8,)},
        {"repo": "fork/r", "prs": ()},
        {"prs": (8,)},
    ],
    ids=["other-workflow", "other-event", "other-commit", "other-branch", "fork", "other-pr"],
)
def test_a_same_named_green_job_elsewhere_never_counts(run):
    w = HeavyWorld()
    w.ci_run(300, **run)
    w.ci_job(300, "success")
    assert w.lib_verdict().row == "V6"


def test_an_older_green_attempt_does_not_mask_a_running_rerun():
    w = HeavyWorld()
    w.ci_run(300, status="in_progress", conclusion=None, attempt=2)
    w.ci_job(300, "success", attempt=1)
    v = w.lib_verdict()
    assert (v.row, v.state) == ("V6", "pending")


def test_a_rerun_whose_heavy_job_already_failed_fails_while_the_run_goes_on():
    w = HeavyWorld()
    w.ci_run(300, status="in_progress", conclusion=None, attempt=2)
    w.ci_job(300, "success", attempt=1)
    w.ci_job(300, "failure", attempt=2)
    assert w.lib_verdict().row == "V7"


def test_an_older_failed_attempt_is_replaced_by_a_green_rerun():
    w = HeavyWorld()
    w.ci_run(300, attempt=2)
    w.ci_job(300, "failure", attempt=1)
    w.ci_job(300, "success", attempt=2)
    assert w.lib_verdict().row == "V5"


def test_the_newest_run_on_the_head_decides():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    w.ci_run(301, conclusion="failure")
    w.ci_job(301, "failure")
    assert w.lib_verdict().row == "V7"


def test_another_pr_on_the_same_head_never_replaces_the_release_prs_run():
    # PR #8 shares the release PR's head SHA from another branch; its newer run failed.
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    w.ci_run(301, conclusion="failure", branch="copy-of-release", prs=(8,))
    w.ci_job(301, "failure")
    assert w.lib_verdict().row == "V5"


def test_a_newer_run_that_names_no_pull_request_hides_an_older_green():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    w.ci_run(301, prs=())
    w.ci_job(301, "failure")
    assert (w.lib_verdict().row, w.lib_verdict().state) == ("V6", "pending")


def test_a_run_that_names_no_pull_request_waits():
    w = HeavyWorld()
    w.ci_run(300, prs=())
    w.ci_job(300, "success")
    assert (w.lib_verdict().row, w.lib_verdict().state) == ("V6", "pending")


@pytest.mark.parametrize("order", ["green-first", "red-first"])
def test_release_prs_sharing_a_head_get_one_combined_status(order):
    # Two release PRs on one SHA from two branches: #9's heavy run failed, so the SHA fails.
    w = HeavyWorld()
    del w.f.pulls[7]
    pulls = [(7, "release-please--branches--main", 300, "success"), (9, "release-please--branches--main--x", 301, "failure")]
    if order == "red-first":
        pulls.reverse()
    for n, ref, rid, conclusion in pulls:
        w.f.pull(n, w.lib_head, w.base, ref=ref)
        w.ci_run(rid, branch=ref, prs=(n,), conclusion=conclusion)
        w.ci_job(rid, conclusion)
    certify.run_reconcile(w.gate(), "workflow_dispatch", {})
    assert must(w.f.status_of(w.lib_head))["state"] == "failure"


def test_a_ci_run_on_an_rc_tag_never_stands_in_for_the_candidate_run():
    w = HeavyWorld()
    w.f.pull(7, w.head, w.base)  # the release PR bumps app (require-rc true)
    w.candidate_ok()
    w.gate_job(50, name=HEAVY, evidence=False)
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    ci = w.ci_run(400, sha=w.head, event="push", branch="v1.1.0-rc.1", prs=())
    certify.run_reconcile(w.gate(), "workflow_run", {"workflow_run": ci})
    assert must(w.f.status_of(w.head))["state"] == "success"


def test_without_a_heavy_tier_require_rc_false_passes_as_before():
    w = HeavyWorld()
    g = World.gate(w)
    v = w.verdict(certify.Target("pr", 7, w.base, w.lib_head), g)
    assert (v.row, v.description) == ("V5", "require-rc false: lib")


def test_a_mixed_release_needs_the_certificate_and_the_heavy_run():
    w = HeavyWorld()
    both = w.f.commit("both-bump", files(app="1.1.0", lib="0.2.0"))
    w.f.pull(7, both, w.base)
    w.rc(commit=both)
    w.staged()
    w.gate_job(50)
    w.gate_job(50, name=HEAVY, evidence=False)
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    t = certify.Target("pr", 7, w.base, both)
    assert w.verdict(t).row == "V6"  # certified app; lib's heavy run has not started
    w.ci_run(300, sha=both)
    w.ci_job(300, "success")
    v = w.verdict(t)
    assert (v.row, v.description) == ("V5", "certified v1.1.0-rc.1; require-rc false: lib; heavy passed in run 300")


# --- require-rc false: the queue head --------------------------------------------------------------


def queue_entry(pos: int, pr: int, head: str, base: str) -> dict[str, Any]:
    return {"position": pos, "headCommit": {"oid": head}, "baseCommit": {"oid": base}, "pullRequest": {"number": pr}}


def test_v12_a_queue_head_with_the_release_pr_tree_uses_its_heavy_run():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    group = w.f.commit("group", files(lib="0.2.0"), tree=w.f.trees[w.lib_head])
    w.f.queue = [queue_entry(1, 7, group, w.base)]
    v = w.verdict(certify.Target("queue", 7, w.base, group))
    assert (v.row, v.state) == ("V12/V5", "success")


def test_v12_a_queue_head_on_an_advanced_base_fails_until_the_release_pr_updates():
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success")
    group = w.f.commit("group-advanced", files(lib="0.2.0", extra={"src.rs": "new on main"}))
    w.f.queue = [queue_entry(1, 7, group, w.base)]
    v = w.verdict(certify.Target("queue", 7, w.base, group))
    assert (v.row, v.state) == ("V12/V7", "failure")
    assert "another tree" in v.description


# --- require-rc true: the heavy gate in certification ---------------------------------------------


def certify_app(w: HeavyWorld, heavy: str | None) -> certify.Candidate:
    w.candidate_ok()
    if heavy:
        w.gate_job(50, conclusion=heavy, name=HEAVY, evidence=False)
    g = w.gate()
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    return must(w.gate().candidate("v1.1.0-rc.1"))


def test_certification_requires_the_heavy_gate():
    cand = certify_app(HeavyWorld(), "success")
    assert cand.state == certify.A3


def test_a_failed_heavy_job_refuses_the_certificate():
    w = HeavyWorld()
    cand = certify_app(w, "failure")
    assert (cand.state, cand.reason) == (certify.A4, f"T3 row 5: gate {HEAVY} is failure in attempt 1")
    assert w.verdict().row == "V7"


def test_a_certificate_issued_before_the_heavy_tier_no_longer_counts():
    w = HeavyWorld()
    w.candidate_ok()
    g = World.gate(w)  # the families file without heavy
    g.issue(must(g.candidate("v1.1.0-rc.1")))
    assert must(World.gate(w).candidate("v1.1.0-rc.1")).state == certify.A3
    cand = must(w.gate().candidate("v1.1.0-rc.1"))
    assert (cand.state, cand.reason) == (certify.A4, f"the certificate records no passed {HEAVY}; cut a new candidate")


def test_a_candidate_run_without_the_heavy_job_is_refused():
    cand = certify_app(HeavyWorld(), None)
    assert (cand.state, cand.reason) == (certify.A4, f"T3 row 6: required gate {HEAVY} has no job")


# --- the families file ----------------------------------------------------------------------------


def test_the_heavy_gate_joins_candidates_only():
    fams = families.parse(HEAVY_FAMILIES)
    app = fams.component("app")
    assert [g.name for g in fams.required_gates(app, prerelease=True)] == ["gate / smoke", HEAVY]
    assert [g.name for g in fams.required_gates(app, prerelease=False)] == ["gate / smoke"]
    assert [g.name for g in families.parse(FAMILIES).required_gates(app, prerelease=True)] == ["gate / smoke"]


def test_a_listed_heavy_gate_is_not_added_twice():
    text = HEAVY_FAMILIES.replace(
        'required: [{id: smoke, name: "gate / smoke", evidence: true}]', f'required: [{{id: heavy, name: "{HEAVY}"}}]'
    )
    fams = families.parse(text)
    assert [g.name for g in fams.required_gates(fams.component("app"), prerelease=True)] == [HEAVY]


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ("heavy: yes\n", "heavy must be a mapping"),
        ("heavy: {job: x, workflow: ci.yml}\n", "heavy.workflow must be a file under .github/workflows/"),
        ("heavy: {job: x, jobs: y}\n", "unknown keys jobs"),
        ("heavy:\n", "heavy must be a mapping"),
        ("heavy: {fold-job: heavy / heavy-gate}\n", "heavy.fold-job must differ from heavy.job"),
    ],
)
def test_a_bad_heavy_section_is_refused(extra, match):
    with pytest.raises(CiwfError, match=match):
        families.parse(FAMILIES + extra)


def test_heavy_defaults():
    h = must(families.parse(FAMILIES + "heavy: {}\n").heavy)
    assert (h.job, h.workflow, h.fold_job) == (HEAVY, ".github/workflows/ci.yml", "ci-gate / verdict")


# --- review round 1 of #211: a dry run of ci-gate never stands in for the heavy gate ---------------

CI_GATE = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-gate.yml"


def heavy_step_name(dry_run: bool) -> str:
    steps = yaml.safe_load(CI_GATE.read_text(encoding="utf-8"))["jobs"]["verdict"]["steps"]
    step = next(s for s in steps if s.get("id") == "heavy")
    return str(render(step["name"], {"inputs.dry-run": dry_run}))


def test_the_authoritative_heavy_gate_step_has_the_name_rc_gate_reads():
    assert heavy_step_name(False) == certify.HEAVY_GATE_STEP


def test_v7_a_failed_heavy_dry_run_never_passes_rc_gate():
    # A dry run exits 0 with verdict=fail, so its step and its job both end success.
    w = HeavyWorld()
    w.ci_run(300)
    w.ci_job(300, "success", name=VERDICT, steps=((heavy_step_name(True), "success"), ("gate", "success")))
    v = w.lib_verdict()
    assert (v.row, v.state) == ("V7", "failure")
    assert f"heavy {HEAVY} did not run in run 300" in v.description


def test_a_job_only_heavy_section_naming_the_verdict_job_still_parses():
    h = must(families.parse(FAMILIES + 'heavy: {job: "ci-gate / verdict"}\n').heavy)
    assert (h.job, h.fold_job) == ("ci-gate / verdict", "")
