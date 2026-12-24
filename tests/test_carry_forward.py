"""ciwf.carry_forward: ci-gate-carry.yml's carried verdict, against a fake Actions API (docs/ci-gate-carry.md)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from ciwf import carry_forward as cf
from ciwf import pr_title
from ciwf.ghapi import Api, ApiError

SHA = "a" * 40
REF = "feat/x"
REPO = "o/r"
GATE = "ci-gate / verdict"
OWN = 900
WORKFLOW = 77


class FakeApi(Api):
    """The endpoints the carry reads: this run, the workflow's runs, the jobs of a run attempt and the PR.
    `runs` may be a list of states: each lookup of the runs list takes the next state, so a test can let a
    run finish between polls. `jobs` holds every attempt's jobs; an attempt's endpoint returns its own. A
    re-read of a run returns the next entry of `rereads[id]`, or else that run as the last listing showed it."""

    def __init__(self, runs: list[dict[str, Any]] | list[list[dict[str, Any]]], jobs: dict[int, list[dict[str, Any]]],
                 fail: str = "", head: str = SHA, title: Any = "",
                 rereads: dict[int, list[dict[str, Any]]] | None = None) -> None:  # fmt: skip
        super().__init__("", REPO)
        nested = bool(runs) and isinstance(runs[0], list)
        self.states = cast("list[list[dict[str, Any]]]", runs if nested else [runs])
        self.jobs = jobs
        self.rereads = {k: list(v) for k, v in (rereads or {}).items()}
        self.fail = fail
        self.head = head
        # The live PR title at the re-read: "" is the event's own title, MISSING drops the key.
        self.title = title
        self.listed = 0
        self.params: list[dict[str, Any]] = []

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if self.fail == "own":
            raise ApiError("GET", path, 500, "boom")
        if path == "/repos/{repo}/pulls/7":
            if self.fail == "pull":
                raise ApiError("GET", path, 502, "bad gateway")
            live: dict[str, Any] = {"number": 7, "head": {"sha": self.head}, "title": self.title if self.title != "" else TITLE}
            if self.title is MISSING:
                del live["title"]
            return live
        if path == f"/repos/{{repo}}/actions/runs/{OWN}":
            return {"id": OWN, "run_number": 50, "workflow_id": WORKFLOW}
        m = re.fullmatch(r"/repos/\{repo\}/actions/runs/(\d+)", path)
        assert m, path
        rid = int(m[1])
        if self.rereads.get(rid):
            return self.rereads[rid].pop(0)
        last = self.states[max(0, min(self.listed, len(self.states)) - 1)]
        return next(r for r in last if r["id"] == rid)

    def paginate(self, path: str, params: dict[str, Any] | None = None, key: str | None = None):
        if path == f"/repos/{{repo}}/actions/workflows/{WORKFLOW}/runs":
            if self.fail == "runs":
                raise ApiError("GET", path, 502, "bad gateway")
            self.params.append(dict(params or {}))
            state = self.states[min(self.listed, len(self.states) - 1)]
            self.listed += 1
            return iter(state)
        m = re.fullmatch(r"/repos/\{repo\}/actions/runs/(\d+)/attempts/(\d+)/jobs", path)
        assert m and not params, path
        rid, attempt = int(m[1]), int(m[2])
        return iter([j for j in self.jobs.get(rid, []) if j.get("run_attempt", 1) == attempt])


def run(rid: int, number: int, status: str = "completed", *, prs: tuple[int, ...] = (7,), attempt: int = 1,
        head_repo: str = REPO, branch: str = REF, sha: str = SHA, event: str = "pull_request") -> dict[str, Any]:  # fmt: skip
    return {
        "id": rid, "run_number": number, "status": status, "run_attempt": attempt, "event": event, "head_sha": sha,
        "head_branch": branch, "head_repository": {"full_name": head_repo},
        "pull_requests": [{"number": n} for n in prs],
    }  # fmt: skip


def gate(conclusion: str = "success", *, carried: bool = False, attempt: int = 1, steps: bool = True, name: str = GATE):
    names = ["Set up job", cf.CARRY_STEP if carried else "gate"] if steps else []
    return {"name": name, "conclusion": conclusion, "run_attempt": attempt, "steps": [{"name": n} for n in names]}


def other(name: str = "plan", conclusion: str = "success", attempt: int = 1) -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "run_attempt": attempt, "steps": [{"name": "Set up job"}]}


TITLE = "feat(ci-gate): carry the verdict"
MISSING = object()
PR = {"number": 7, "title": TITLE, "draft": False, "head": {"sha": SHA, "ref": REF, "repo": {"full_name": REPO}}}
# pr-title on, with pr_title.check's defaults: what main() passes as title_rules.
RULES = {"types": pr_title.DEFAULT_TYPES, "scope_pattern": r"[a-z0-9._/-]+", "require_scope": False, "allow_breaking": True,
         "max_length": 0}  # fmt: skip


def carry(api: FakeApi, pr: dict[str, Any] = PR, *, wait: float = 600, poll: float = 30,
          title_rules: dict[str, Any] | None = None) -> tuple[cf.Carry, list[float]]:  # fmt: skip
    slept: list[float] = []
    now = [0.0]

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    got = cf.carry(api, OWN, pr, GATE, wait_seconds=wait, poll_seconds=poll, sleep=sleep, clock=lambda: now[0],
                   title_rules=title_rules)  # fmt: skip
    return got, slept


# --- the lookup ------------------------------------------------------------------------------------


def test_a_green_real_run_carries_its_verdict():
    api = FakeApi([run(10, 40)], {10: [gate("success")]})
    got, slept = carry(api)
    assert (got.verdict, got.run, slept) == ("pass", 10, [])
    assert "run 10" in got.reason
    assert api.params == [{"head_sha": SHA, "event": "pull_request", "branch": REF}]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out", None])
def test_a_real_run_whose_gate_did_not_succeed_fails(conclusion):
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate(conclusion)]}))
    assert (got.verdict, got.run) == ("fail", 10)
    assert "push" in got.reason and "re-run run 10" in got.reason


def test_no_real_run_fails_and_names_the_fix():
    got, _ = carry(FakeApi([], {}))
    assert (got.verdict, got.run) == ("fail", 0)
    assert "no real CI run" in got.reason and "Push a commit" in got.reason


def test_a_run_in_progress_is_waited_for_then_carried():
    api = FakeApi([[run(10, 40, "in_progress")], [run(10, 40, "queued")], [run(10, 40)]], {10: [gate("success")]})
    got, slept = carry(api)
    assert (got.verdict, got.run, slept) == ("pass", 10, [30, 30])


def test_a_run_still_in_progress_at_the_deadline_times_out():
    got, slept = carry(FakeApi([run(10, 40, "in_progress")], {}), wait=100, poll=30)
    assert (got.verdict, got.run) == ("fail", 10)
    assert slept == [30, 30, 30]
    assert "timed out waiting for run 10" in got.reason and "Re-run this job" in got.reason


def test_a_carried_run_is_skipped_for_the_real_run_before_it():
    api = FakeApi([run(12, 45), run(10, 40)], {12: [gate("success", carried=True)], 10: [gate("failure")]})
    got, _ = carry(api)
    assert (got.verdict, got.run) == ("fail", 10)


def test_only_carried_runs_is_no_real_run():
    got, _ = carry(FakeApi([run(12, 45)], {12: [gate("success", carried=True)]}))
    assert (got.verdict, got.run) == ("fail", 0)


def test_a_legacy_metadata_run_that_skipped_every_job_is_passed_over():
    # A legacy run that skipped every job reports the caller job `ci-gate`, never `ci-gate / verdict`.
    skipped = [gate("skipped", name="ci-gate", steps=False), other("plan", "skipped")]
    api = FakeApi([run(12, 45), run(10, 40)], {12: skipped, 10: [gate()]})
    got, _ = carry(api)
    assert (got.verdict, got.run) == ("pass", 10)


@pytest.mark.parametrize(
    "jobs",
    [
        [],  # cancelled while pending: no jobs at all
        [other("plan", "cancelled")],  # cancelled before the gate started
        [other("plan", "failure"), other("lint", "skipped")],
    ],
)
def test_a_real_run_cancelled_before_its_gate_fails_closed_over_an_older_green(jobs):
    api = FakeApi([run(12, 45), run(10, 40)], {12: jobs, 10: [gate()]})
    got, _ = carry(api)
    assert (got.verdict, got.run) == ("fail", 12)
    assert "has no ci-gate / verdict job" in got.reason and "re-run run 12" in got.reason


def test_a_gate_reported_success_with_no_steps_fails_closed():
    for job in (gate("success", steps=False), {"name": GATE, "conclusion": "success", "run_attempt": 1}):
        got, _ = carry(FakeApi([run(10, 40)], {10: [job]}))
        assert (got.verdict, got.run) == ("fail", 10)
        assert "no steps" in got.reason


def test_a_latest_attempt_without_the_gate_never_falls_back_to_an_older_attempt():
    jobs = {10: [gate("success", attempt=1), other("plan", "cancelled", attempt=2)]}
    got, _ = carry(FakeApi([run(10, 40, attempt=2)], jobs))
    assert (got.verdict, got.run) == ("fail", 10)
    assert "attempt 2" in got.reason


def test_an_older_carry_in_progress_is_waited_for_then_passed_over():
    states = [[run(12, 45, "in_progress"), run(10, 40)], [run(12, 45), run(10, 40)]]
    api = FakeApi(states, {12: [gate("failure", carried=True)], 10: [gate()]})
    got, slept = carry(api)
    assert (got.verdict, got.run, slept) == ("pass", 10, [30])


def test_a_rerun_that_starts_after_the_listing_is_waited_for_not_carried():
    # The listing shows attempt 1 completed and green; by the re-read, attempt 2 is in progress. Attempt 1's green
    # must not pass: the carry waits, and passes once attempt 2 completes green.
    states = [[run(10, 40, attempt=1)], [run(10, 40, "in_progress", attempt=2)], [run(10, 40, attempt=2)]]
    jobs = {10: [gate("success", attempt=1), gate("success", attempt=2)]}
    rereads = {10: [run(10, 40, "in_progress", attempt=2)]}
    got, slept = carry(FakeApi(states, jobs, rereads=rereads))
    assert (got.verdict, got.run, slept) == ("pass", 10, [30, 30])


def test_a_rerun_whose_new_attempt_fails_is_not_carried_green():
    states = [[run(10, 40, attempt=1)], [run(10, 40, attempt=2)]]
    jobs = {10: [gate("success", attempt=1), gate("failure", attempt=2)]}
    got, _ = carry(FakeApi(states, jobs, rereads={10: [run(10, 40, "in_progress", attempt=2)]}))
    assert (got.verdict, got.run) == ("fail", 10)


@pytest.mark.parametrize("attempt", [None, "2", 0, True, 1.0])
def test_a_missing_or_invalid_run_attempt_fails_closed(attempt):
    listed = run(10, 40)
    if attempt is None:
        del listed["run_attempt"]
    else:
        listed["run_attempt"] = attempt
    got, _ = carry(FakeApi([listed], {10: [gate()]}))
    assert (got.verdict, got.run) == ("fail", 10)
    assert "no valid run_attempt" in got.reason


def test_a_live_title_edited_to_a_bad_title_fails():
    # A title edit keeps the head, so the head check alone would carry a green for a title never checked.
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, title="Carry the verdict"), title_rules=RULES)
    assert (got.verdict, got.run) == ("fail", 10)
    assert got.reason.startswith('the PR title is now "Carry the verdict" and fails the check: title must look like')


def test_a_live_title_edited_to_a_good_title_passes_with_a_notice(capsys):
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, title="fix(ci-gate): check the live title"), title_rules=RULES)
    assert (got.verdict, got.run) == ("pass", 10)
    out = capsys.readouterr().out
    assert "::notice::" in out and TITLE in out and "fix(ci-gate): check the live title" in out


@pytest.mark.parametrize("title", [MISSING, 7, None])
def test_a_missing_or_non_string_live_title_fails_closed(title):
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, title=title), title_rules=RULES)
    assert (got.verdict, got.run) == ("fail", 10)
    assert "no title" in got.reason


def test_without_pr_title_the_live_title_is_not_checked():
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, title="Carry the verdict"))
    assert (got.verdict, got.run) == ("pass", 10)


def test_an_invalid_scope_pattern_fails_the_live_title_check_closed():
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}), title_rules={**RULES, "scope_pattern": "("})
    assert got.verdict == "fail" and "could not be checked" in got.reason


def test_a_moved_pr_head_fails_the_carry():
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, head="c" * 40))
    assert (got.verdict, got.run) == ("fail", 10)
    assert got.reason == f"the PR head moved to {'c' * 40}; that commit's own run gives the verdict"


def test_a_failed_pr_head_read_fails_closed():
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, fail="pull"))
    assert got.verdict == "fail" and "lookup failed" in got.reason


def test_a_gate_job_that_never_started_counts_as_real_and_fails_closed():
    api = FakeApi([run(12, 45), run(10, 40)], {12: [gate("cancelled", steps=False)], 10: [gate()]})
    got, _ = carry(api)
    assert (got.verdict, got.run) == ("fail", 12)


def test_a_newer_run_and_this_run_are_ignored():
    # A later pending carry is never waited on, and this run is not its own source.
    api = FakeApi([run(OWN, 50, "in_progress"), run(950, 51, "queued"), run(10, 40)], {10: [gate()]})
    got, slept = carry(api)
    assert (got.verdict, got.run, slept) == ("pass", 10, [])


@pytest.mark.parametrize(
    "other",
    [
        {"prs": (8,)},
        {"head_repo": "fork/r"},
        {"branch": "other"},
        {"sha": "b" * 40},
        {"event": "merge_group"},
    ],
)
def test_runs_of_another_pr_repo_branch_commit_or_event_are_ignored(other):
    api = FakeApi([run(11, 45, **other), run(10, 40)], {11: [gate("success")], 10: [gate("failure")]})
    got, _ = carry(api)
    assert (got.verdict, got.run) == ("fail", 10)


@pytest.mark.parametrize("head_repo", ["fork/r", REPO])
def test_a_run_that_names_no_pull_request_fails_closed(head_repo):
    # A fork PR's runs name no PR, and neither do a merged sibling PR's runs on the same branch and commit.
    pr = {**PR, "head": {"sha": SHA, "ref": REF, "repo": {"full_name": head_repo}}}
    got, _ = carry(FakeApi([run(11, 45, prs=(), head_repo=head_repo), run(10, 40, head_repo=head_repo)], {10: [gate()]}), pr)
    assert (got.verdict, got.run) == ("fail", 11)
    assert "names no PR (a fork PR or a merged sibling); push, or re-run the real run" in got.reason


def test_the_newest_attempt_of_the_gate_job_counts():
    jobs = {10: [gate("failure", attempt=1), gate("success", attempt=2)]}
    assert carry(FakeApi([run(10, 40, attempt=2)], jobs))[0].verdict == "pass"
    jobs = {10: [gate("success", attempt=1), gate("failure", attempt=2)]}
    assert carry(FakeApi([run(10, 40, attempt=2)], jobs))[0].verdict == "fail"


@pytest.mark.parametrize("where", ["own", "runs"])
def test_a_lookup_error_fails_closed(where):
    got, _ = carry(FakeApi([run(10, 40)], {10: [gate()]}, fail=where))
    assert (got.verdict, got.run) == ("fail", 0)
    assert "lookup failed" in got.reason and "Re-run this job" in got.reason


# --- the metadata-only self-check --------------------------------------------------------------------


def payload(action: str, **extra: Any) -> dict[str, Any]:
    pr = {"number": 7, "draft": False, "head": {"sha": SHA, "ref": REF, "repo": {"full_name": REPO}},
          "user": {"login": "someone"}}  # fmt: skip
    return {"action": action, "pull_request": pr, **extra}


def check(event: str, body: dict[str, Any], heavy: str = "ci:heavy", bot: str = "rel[bot]") -> str:
    return cf.not_metadata_only(event, body, bot_login=bot, release_pr_head_ref="", heavy_label=heavy)


@pytest.mark.parametrize(
    "body",
    [
        payload("edited", changes={"body": {"from": "old"}}),
        payload("edited"),
        payload("labeled", label={"name": "docs"}),
    ],
)
def test_a_body_edit_or_another_label_is_metadata_only(body):
    assert check("pull_request", body) == ""


def test_any_label_is_metadata_only_without_a_heavy_label():
    assert check("pull_request", payload("labeled", label={"name": "ci:heavy"}), heavy="") == ""


@pytest.mark.parametrize(
    ("event", "body", "why"),
    [
        ("pull_request", payload("synchronize"), "synchronize"),
        ("pull_request", payload("opened"), "opened"),
        ("pull_request", payload("edited", changes={"title": {"from": "x"}}), "title"),
        ("pull_request", payload("edited", changes={"base": {"ref": {"from": "dev"}}}), "base"),
        ("pull_request", payload("labeled", label={"name": "ci:heavy"}), "ci:heavy"),
        ("merge_group", payload("edited"), "merge_group"),
        ("pull_request", {"action": "edited"}, "no pull_request"),
        ("pull_request", payload("labeled"), "names no label"),
        ("pull_request", payload("labeled", label={"name": ""}), "names no label"),
        ("pull_request", payload("labeled", label={}), "names no label"),
    ],
)
def test_a_code_event_is_not_metadata_only(event, body, why):
    assert why in check(event, body)


def test_a_release_pr_is_not_metadata_only():
    body = payload("edited")
    body["pull_request"]["head"]["ref"] = "release-please--branches--main"
    body["pull_request"]["user"]["login"] = "rel[bot]"
    assert "release PR" in check("pull_request", body)


# --- main: the step ------------------------------------------------------------------------------------


@pytest.fixture
def step(tmp_path, monkeypatch):
    """Run main() with an event payload and inputs; returns (exit code, outputs)."""
    out = tmp_path / "out"

    def go(event: str, body: dict[str, Any], api: FakeApi | None = None, **env: str) -> tuple[int, dict[str, str]]:
        ev = tmp_path / "event.json"
        ev.write_text(json.dumps(body), encoding="utf-8")
        out.write_text("", encoding="utf-8")
        base = {
            "GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": str(ev), "GITHUB_OUTPUT": str(out),
            "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(OWN), "CIWF_GATE_JOB": GATE, "CIWF_HEAVY_LABEL": "ci:heavy",
            "CIWF_TIMEOUT_MINUTES": "60", "CIWF_TITLE_CHECK": "false", "CIWF_DRY_RUN": "false",
        }  # fmt: skip
        for k, v in {**base, **env}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        monkeypatch.setattr(cf, "Api", lambda *a, **k: api or FakeApi([], {}))
        code = cf.main()
        outputs = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines() if "=" in line)
        return code, outputs

    return go


def test_main_carries_a_green_verdict(step):
    code, out = step("pull_request", payload("edited"), FakeApi([run(10, 40)], {10: [gate()]}))
    assert (code, out["verdict"], out["carried-run"]) == (0, "pass", "10")


def test_main_fails_a_carry_on_synchronize_without_reading_runs(step):
    api = FakeApi([run(10, 40)], {10: [gate()]})
    code, out = step("pull_request", payload("synchronize"), api)
    assert (code, out["verdict"], api.listed) == (1, "fail", 0)
    assert "exact complement" in out["reason"]


def test_main_dry_run_reports_a_failure_and_exits_zero(step):
    code, out = step("pull_request", payload("edited"), FakeApi([], {}), CIWF_DRY_RUN="true")
    assert (code, out["verdict"]) == (0, "fail")
    assert "no real CI run" in out["reason"]


def test_main_fails_a_draft_pr(step):
    body = payload("edited")
    body["pull_request"]["draft"] = True
    code, out = step("pull_request", body, FakeApi([run(10, 40)], {10: [gate()]}))
    assert (code, out["verdict"]) == (1, "fail")
    assert "draft PR" in out["reason"]


@pytest.mark.parametrize(("verdict", "why"), [("fail", "fails the check"), ("", "did not finish")])
def test_main_fails_a_bad_or_missing_title_verdict(step, verdict, why):
    api = FakeApi([run(10, 40)], {10: [gate()]})
    code, out = step("pull_request", payload("edited"), api, CIWF_TITLE_CHECK="true", CIWF_TITLE_VERDICT=verdict)
    assert (code, out["verdict"]) == (1, "fail")
    assert why in out["reason"]


def test_main_passes_a_good_title_and_a_green_carry(step):
    api = FakeApi([run(10, 40)], {10: [gate()]})
    code, out = step("pull_request", payload("edited"), api, CIWF_TITLE_CHECK="true", CIWF_TITLE_VERDICT="pass")
    assert (code, out["verdict"]) == (0, "pass")


def test_main_checks_the_live_title_with_the_pr_title_inputs(step):
    # The title step passed on the event title; by the re-read the title breaks the caller's max-length.
    api = FakeApi([run(10, 40)], {10: [gate()]}, title="feat(ci-gate): a title edited to be much longer")
    env = {"CIWF_TITLE_CHECK": "true", "CIWF_TITLE_VERDICT": "pass", "CIWF_MAX_LENGTH": "40"}
    code, out = step("pull_request", payload("edited"), api, **env)
    assert (code, out["verdict"]) == (1, "fail")
    assert "the limit is 40" in out["reason"]


def test_main_without_pr_title_ignores_a_bad_live_title(step):
    api = FakeApi([run(10, 40)], {10: [gate()]}, title="Carry the verdict")
    code, out = step("pull_request", payload("edited"), api, CIWF_TITLE_CHECK="false")
    assert (code, out["verdict"]) == (0, "pass")


def test_main_refuses_a_bad_pr_title_max_length(step):
    env = {"CIWF_TITLE_CHECK": "true", "CIWF_TITLE_VERDICT": "pass", "CIWF_MAX_LENGTH": "ten"}
    code, out = step("pull_request", payload("edited"), FakeApi([run(10, 40)], {10: [gate()]}), **env)
    assert (code, out["verdict"]) == (1, "fail")
    assert "pr-title inputs are invalid" in out["reason"]


@pytest.mark.parametrize(("env", "why"), [({"CIWF_TIMEOUT_MINUTES": "2"}, "at least 3"), ({"CIWF_GATE_JOB": " "}, "gate-job")])
def test_main_refuses_bad_inputs(step, env, why):
    code, out = step("pull_request", payload("edited"), FakeApi([run(10, 40)], {10: [gate()]}), **env)
    assert (code, out["verdict"]) == (1, "fail")
    assert why in out["reason"]


# --- self-test-carry.yml's gate job ----------------------------------------------------------------------

SELF_TEST = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "self-test-carry.yml"


def self_test_gate(needs: dict[str, Any], carry_event: bool) -> subprocess.CompletedProcess[str]:
    script = yaml.safe_load(SELF_TEST.read_text(encoding="utf-8"))["jobs"]["self-test-carry"]["steps"][0]["run"]
    env = {**os.environ, "NEEDS": json.dumps(needs), "CARRY": "true" if carry_event else "false"}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)


def job(result: str, **outputs: str) -> dict[str, Any]:
    return {"result": result, "outputs": outputs}


REAL_NEEDS = {
    "probe": job("success"), "skipped-gate": job("skipped"), "ci-gate": job("success", verdict="pass"),
    "ci-gate-carry": job("skipped"), "carry-none": job("skipped"), "carry-failed": job("skipped"),
}  # fmt: skip
CARRY_NEEDS = {
    "probe": job("skipped"), "skipped-gate": job("skipped"), "ci-gate": job("skipped"),
    "ci-gate-carry": job("success", verdict="pass", **{"carried-run": "123"}),
    "carry-none": job("success", verdict="fail", reason="run 5 for abc has no no-such / verdict job in attempt 1"),
    "carry-failed": job("success", verdict="fail", reason="the newest real run 5 for abc ended skipped-gate skipped. Fix it"),
}  # fmt: skip


@pytest.mark.parametrize(("needs", "carry_event"), [(REAL_NEEDS, False), (CARRY_NEEDS, True)])
def test_the_self_test_gate_passes_the_expected_cases(needs, carry_event):
    got = self_test_gate(needs, carry_event)
    assert got.returncode == 0, got.stdout + got.stderr


@pytest.mark.parametrize(
    ("needs", "carry_event", "error"),
    [
        (REAL_NEEDS, True, "ci-gate: result success, want skipped"),
        (CARRY_NEEDS, False, "probe: result skipped, want success"),
        ({**CARRY_NEEDS, "ci-gate-carry": job("success", verdict="pass")}, True, "carried-run"),
        ({**CARRY_NEEDS, "carry-none": job("success", verdict="pass")}, True, "carry-none: verdict"),
        ({**CARRY_NEEDS, "carry-failed": job("success", verdict="fail", reason="no real CI run")}, True, "lacks"),
    ],
)
def test_the_self_test_gate_fails_a_wrong_case(needs, carry_event, error):
    got = self_test_gate(needs, carry_event)
    assert got.returncode == 1
    assert error in got.stdout
