"""release-certify: the release and merge-gate state machine T8 (design §6.11), with the
certification evidence T3 (§6.9) as its guard.

Two writers, both jobs of rc-gate.yml:

    python -m ciwf.certify pr         # W1: a non-release PR head gets V2 or V3
    python -m ciwf.certify reconcile  # W2: issue and revoke certificates, then judge every
                                      # release-PR head and merge-queue head (B7 steps 1-5)

Candidate state is read live from the release run's latest attempt (part A). A certificate is the
release App's check run `ciwf/candidate: <component>` with external_id `<run>/<attempt>`; it records
an issue, it is never the state. Reads go through `ro` (GITHUB_TOKEN); check runs and statuses are
written through `rw` (the release App token).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ciwf import families as fam_mod
from ciwf import gha, t2
from ciwf.changed_base import queue_base
from ciwf.families import Component, Families
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

CONTEXT = "release/rc-gate"
CERT_PREFIX = "ciwf/candidate: "
RUNNING = ("queued", "waiting", "in_progress", "requested", "pending")
MAX_DESC = 140

# T8 part A states
A1, A2, A3, A4, A5, NONE = "running", "awaiting", "certified", "refused", "failed", "none"


class Unresolved(Exception):
    """A read the verdict needs failed (V1)."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# --- repository reads --------------------------------------------------------------------------


@dataclass
class Repo:
    """Cached live reads of one repository, through the read token."""

    ro: Api
    trees: dict[str, str] = field(default_factory=dict)
    files: dict[tuple[str, str], bytes | None] = field(default_factory=dict)

    def tree(self, sha: str) -> str:
        if sha not in self.trees:
            self.trees[sha] = self.ro.get(f"/repos/{{repo}}/git/commits/{sha}")["tree"]["sha"]
        return self.trees[sha]

    def read(self, path: str, sha: str) -> bytes | None:
        key = (path, sha)
        if key not in self.files:
            try:
                self.files[key] = self.ro.raw(f"/repos/{{repo}}/contents/{path}", {"ref": sha})
            except ApiError as exc:
                if exc.status != 404:
                    raise
                self.files[key] = None
        return self.files[key]

    def merge_base(self, base: str, head: str) -> str:
        return self.ro.get(f"/repos/{{repo}}/compare/{base}...{head}")["merge_base_commit"]["sha"]

    def tag_commit(self, tag: str) -> str | None:
        ref = self.ro.get_or_none(f"/repos/{{repo}}/git/ref/tags/{tag}")
        if not ref:
            return None
        obj = ref["object"]
        while obj["type"] == "tag":
            obj = self.ro.get(f"/repos/{{repo}}/git/tags/{obj['sha']}")["object"]
        return obj["sha"]

    def tags_with_prefix(self, prefix: str) -> list[str]:
        refs = self.ro.paginate(f"/repos/{{repo}}/git/matching-refs/tags/{prefix}")
        return [r["ref"].removeprefix("refs/tags/") for r in refs]


# --- part A: candidates ------------------------------------------------------------------------


@dataclass
class Candidate:
    tag: str
    component: str
    version: str
    sha: str
    tree: str
    run: dict[str, Any] | None = None
    state: str = NONE
    cert: dict[str, Any] | None = None
    reason: str = ""

    @property
    def run_id(self) -> int | None:
        return self.run["id"] if self.run else None

    @property
    def attempt(self) -> int | None:
        return self.run["run_attempt"] if self.run else None


@dataclass
class Gate:
    """Everything a W1 or W2 evaluation needs."""

    repo_name: str
    ro: Api
    rw: Api | None
    fams: Families
    config: dict[str, Any]
    bot_login: str
    app_slug: str
    default_branch: str
    summary: list[str] = field(default_factory=list)
    repo: Repo = field(init=False)
    candidates: dict[str, Candidate] = field(default_factory=dict)  # by tag

    def __post_init__(self) -> None:
        self.repo = Repo(self.ro)

    @property
    def workflow_file(self) -> str:
        return self.fams.release_workflow.rsplit("/", 1)[-1]

    # -- identity --

    def is_release_pr(self, pull: dict[str, Any]) -> bool:
        return self.fams.is_release_pr(self.repo_name, self.bot_login, pull)

    # -- runs and certificates --

    def runs_for_tag(self, tag: str, sha: str) -> list[dict[str, Any]]:
        runs = self.ro.get(
            f"/repos/{{repo}}/actions/workflows/{self.workflow_file}/runs",
            {"head_sha": sha, "event": "push", "per_page": 100},
        )["workflow_runs"]
        return sorted((r for r in runs if r.get("head_branch") == tag), key=lambda r: r["id"])

    def certificates(self, sha: str, component: str) -> list[dict[str, Any]]:
        runs = self.ro.paginate(
            f"/repos/{{repo}}/commits/{sha}/check-runs",
            {"check_name": CERT_PREFIX + component, "filter": "all"},
            key="check_runs",
        )
        return [c for c in runs if (c.get("app") or {}).get("slug") == self.app_slug]

    def candidate(self, tag: str, run: dict[str, Any] | None = None) -> Candidate | None:
        """The live part A state of the RC on `tag`, or None when the tag is not an RC tag."""
        if tag in self.candidates and run is None:
            return self.candidates[tag]
        parsed = self.fams.try_classify(tag)
        if not parsed or not parsed.prerelease:
            return None
        sha = self.repo.tag_commit(tag)
        if not sha:
            return None
        cand = Candidate(tag=tag, component=parsed.component, version=parsed.version, sha=sha, tree=self.repo.tree(sha))
        runs = self.runs_for_tag(tag, sha) if run is None else [run]
        if runs:
            # The run object reports its latest attempt (T3 row 2), so read it live.
            cand.run = self.ro.get(f"/repos/{{repo}}/actions/runs/{runs[-1]['id']}")
        self.refresh(cand)
        self.candidates[tag] = cand
        return cand

    def refresh(self, cand: Candidate) -> None:
        run = cand.run
        if not run:
            cand.state, cand.reason = NONE, "no release run"
            return
        if run["status"] in RUNNING:
            cand.state, cand.reason = A1, f"run {run['id']} attempt {run['run_attempt']} {run['status']}"
            return
        if run.get("conclusion") != "success":
            cand.state, cand.reason = A5, f"attempt {run['run_attempt']} {run.get('conclusion')}"
            return
        external = f"{run['id']}/{run['run_attempt']}"
        certs = [c for c in self.certificates(cand.sha, cand.component) if c.get("external_id") == external]
        if not certs:
            cand.state, cand.reason = A2, "awaiting certification"
            return
        cert = max(certs, key=lambda c: c["id"])
        cand.cert = cert
        if cert.get("conclusion") != "success":
            cand.state, cand.reason = A4, (cert.get("output") or {}).get("title") or "refused"
            return
        # T3 rows 1 and 4 are re-read at every evaluation; rows 5-8 are facts about completed
        # attempts that the certificate recorded, and row 2 above voids it on any newer attempt.
        problem = self.recheck(cand)
        if problem:
            cand.state, cand.reason = A4, problem
        else:
            cand.state, cand.reason = A3, f"certified {external}"

    def recheck(self, cand: Candidate) -> str:
        if self.repo.tag_commit(cand.tag) != cand.sha:
            return f"tag {cand.tag} moved"
        try:
            record = json.loads((cand.cert or {}).get("output", {}).get("text") or "{}")
        except ValueError:
            return "certificate record does not parse"
        release = self.ro.get_or_none(f"/repos/{{repo}}/releases/tags/{cand.tag}")
        if not release:
            return f"release {cand.tag} is gone"
        problem = release_problem(release, self.bot_login, self.fams.immutable_releases)
        if problem:
            return problem
        asset = next((a for a in release.get("assets", []) if a["name"] == "release-manifest.json"), None)
        if not asset or asset_sha256(self.ro, asset) != record.get("manifest_sha256"):
            return "release-manifest.json changed since certification"
        if self.fams.heavy:
            # A certificate issued before the families file declared the heavy tier lacks its gate.
            gates = {g.get("name"): g.get("conclusion") for g in record.get("gates") or []}
            if gates.get(self.fams.heavy.job) != "success":
                return f"the certificate records no passed {self.fams.heavy.job}; cut a new candidate"
        return asset_problem(self.ro, release, record.get("manifest", {}))

    # -- T3: issue and revoke (B7 step 1) --

    def evaluate_t3(self, cand: Candidate) -> tuple[str, dict[str, Any]]:
        """T3 rows 1-8 for the candidate's latest attempt L; '' and the row 9 record on a pass."""
        run = cand.run or {}
        rid, att = run["id"], run["run_attempt"]
        # Row 1: the run.
        if run.get("path") != self.fams.release_workflow or run.get("event") != "push":
            return (
                f"T3 row 1: run {rid} is {run.get('event')} of {run.get('path')}, not a push of {self.fams.release_workflow}",
                {},
            )
        if run.get("head_branch") != cand.tag or self.repo.tag_commit(cand.tag) != run.get("head_sha"):
            return f"T3 row 1: tag {cand.tag} does not resolve to {run.get('head_sha')}", {}
        # Row 2: L is the latest attempt and succeeded (checked by refresh), re-read now.
        live = self.ro.get(f"/repos/{{repo}}/actions/runs/{rid}")
        if live["run_attempt"] != att or live["status"] != "completed" or live.get("conclusion") != "success":
            return f"T3 row 2: attempt {att} is no longer the latest successful attempt", {}
        # Row 3: the staged manifest.
        release = self.ro.get_or_none(f"/repos/{{repo}}/releases/tags/{cand.tag}")
        if not release:
            return f"T3 row 3: no published release for {cand.tag}", {}
        problem = release_problem(release, self.bot_login, self.fams.immutable_releases)
        if problem:
            return f"T3 row 3: {problem}", {}
        asset = next((a for a in release.get("assets", []) if a["name"] == "release-manifest.json"), None)
        if not asset:
            return "T3 row 3: the release has no release-manifest.json", {}
        manifest_bytes = self.ro.download(f"/repos/{{repo}}/releases/assets/{asset['id']}")
        try:
            manifest = json.loads(manifest_bytes)
        except ValueError:
            return "T3 row 3: release-manifest.json does not parse", {}
        staged = manifest.get("staged_attempt")
        expect = {
            "tag": cand.tag,
            "component": cand.component,
            "version": cand.version,
            "sha": cand.sha,
            "tree": cand.tree,
            "run_id": rid,
        }
        wrong = [k for k, v in expect.items() if manifest.get(k) != v]
        if wrong or not isinstance(staged, int) or staged > att:
            return f"T3 row 3: manifest fields {', '.join(wrong) or 'staged_attempt'} do not match run {rid} attempt {att}", {}
        # Row 4: staged bytes unchanged.
        problem = asset_problem(self.ro, release, manifest)
        if problem:
            return problem, {}
        # Rows 5-8: the effective job per gate, and its evidence.
        jobs = list(self.ro.paginate(f"/repos/{{repo}}/actions/runs/{rid}/jobs", {"filter": "all"}, key="jobs"))
        comp = self.fams.component(cand.component)
        gates = []
        required_gates = self.fams.required_gates(comp, prerelease=True)
        for gate, required in [(g, True) for g in required_gates] + [(g, False) for g in comp.optional_gates]:
            job = effective_job(jobs, gate.name, att)
            if job is None:
                if required:
                    return f"T3 row 6: required gate {gate.name} has no job", {}
                continue
            if not required and job.get("conclusion") == "skipped":
                gates.append({"name": gate.name, "job_id": job["id"], "run_attempt": job["run_attempt"], "conclusion": "skipped"})
                continue
            if job.get("conclusion") != "success" or job.get("head_sha") != cand.sha:
                row = 5 if required else 8
                return f"T3 row {row}: gate {gate.name} is {job.get('conclusion')} in attempt {job['run_attempt']}", {}
            if gate.evidence:
                problem = self.evidence_problem(rid, gate, job, cand, sha256(manifest_bytes))
                if problem:
                    return problem, {}
            gates.append({"name": gate.name, "job_id": job["id"], "run_attempt": job["run_attempt"], "conclusion": "success"})
        record = {
            "manifest": manifest,
            "manifest_sha256": sha256(manifest_bytes),
            "certified_attempt": att,
            "staged_attempt": staged,
            "gates": gates,
        }
        return "", record

    def evidence_problem(self, rid: int, gate: fam_mod.Gate, job: dict[str, Any], cand: Candidate, manifest_sha: str) -> str:
        name = f"gate-evidence-{gate.id}-a{job['run_attempt']}"
        arts = self.ro.get(f"/repos/{{repo}}/actions/runs/{rid}/artifacts", {"name": name})["artifacts"]
        if not arts:
            return f"T3 row 7: gate {gate.name} uploaded no {name}"
        data = self.ro.download(f"/repos/{{repo}}/actions/artifacts/{arts[0]['id']}/zip", accept="application/vnd.github+json")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                ev = json.loads(z.read(z.namelist()[0]))
        except (zipfile.BadZipFile, IndexError, KeyError, ValueError):
            return f"T3 row 7: {name} does not hold gate evidence JSON"
        expect = {
            "gate": gate.id,
            "job_id": job["id"],
            "run_attempt": job["run_attempt"],
            "tag": cand.tag,
            "sha": cand.sha,
            "manifest_sha256": manifest_sha,
        }
        wrong = [k for k, v in expect.items() if ev.get(k) != v]
        return f"T3 row 7: {name} names another {', '.join(wrong)}" if wrong else ""

    def issue(self, cand: Candidate) -> None:
        """B7 step 1: A2 gets its certificate (A3) or a refusal (A4); A5 revokes an older one."""
        if cand.state == A2:
            problem, record = self.evaluate_t3(cand)
            title = f"certified {cand.tag} run {cand.run_id} attempt {cand.attempt}" if not problem else problem
            self.write_check(cand, "success" if not problem else "failure", title, canonical(record) if record else "")
            self.summary.append(
                f"- {'issued' if not problem else 'refused'} {CERT_PREFIX}{cand.component} {cand.run_id}/{cand.attempt}: {title}"
            )
            self.refresh(cand)
        elif cand.state == A5 and cand.run:
            certs = self.certificates(cand.sha, cand.component)
            older = [
                c
                for c in certs
                if c.get("conclusion") == "success" and str(c.get("external_id", "")).startswith(f"{cand.run_id}/")
            ]
            mine = f"{cand.run_id}/{cand.attempt}"
            if older and not any(c.get("external_id") == mine for c in certs):
                title = f"revoked: attempt {cand.attempt} {cand.run.get('conclusion')}"
                self.write_check(cand, "failure", title, "")
                self.summary.append(f"- revoked {CERT_PREFIX}{cand.component} {mine}: {title}")

    def write_check(self, cand: Candidate, conclusion: str, title: str, text: str) -> None:
        if self.rw is None:
            raise CiwfError("no release App token; pass app-client-id and app-private-key")
        body: dict[str, Any] = {
            "name": CERT_PREFIX + cand.component,
            "head_sha": cand.sha,
            "external_id": f"{cand.run_id}/{cand.attempt}",
            "status": "completed",
            "conclusion": conclusion,
            "output": {"title": title[:250], "summary": f"{cand.tag}: {title}"[:1000]},
        }
        if text:
            body["output"]["text"] = text
        try:
            self.rw.send("POST", "/repos/{repo}/check-runs", body)
        except ApiError as exc:
            if exc.status == 403:
                raise CiwfError(
                    "the release App cannot create check runs; grant it checks: write (design §6.9, §0 decision 7)"
                ) from None
            raise

    # -- RC tags of a version (B7 step 1b) --

    def heavy_result(self, sha: str, pull: dict[str, Any]) -> tuple[str, str]:
        """The heavy tier on a release-PR head, for a require-rc false component (V5-V7): the gate
        job `heavy.job` in the newest `pull_request` run of `heavy.workflow` for that PR on `sha`,
        read from the Actions API. A same-named job of another workflow, event, commit, branch or
        PR never counts. Returns (success|pending|failure, description)."""
        h = self.fams.heavy
        if h is None:
            return "success", ""
        wf = h.workflow.rsplit("/", 1)[-1]
        head_ref = (pull.get("head") or {}).get("ref", "")
        listed = self.ro.paginate(
            f"/repos/{{repo}}/actions/workflows/{wf}/runs",
            {"head_sha": sha, "event": "pull_request", "branch": head_ref},
            key="workflow_runs",
        )
        # Runs of this workflow, commit and branch; each names this PR, another PR, or none.
        same = [r for r in listed if self._heavy_run_of(r, sha, head_ref)]
        mine = [r for r in same if pull.get("number") in [p.get("number") for p in r.get("pull_requests") or []]]
        if not mine:
            return "pending", f"heavy: no {wf} run for #{pull.get('number')} on {sha[:12]} yet"
        rid = max(r["id"] for r in mine)
        if any(r["id"] > rid and not r.get("pull_requests") for r in same):
            # A newer run that names no PR may be this PR's; an older result never stands in for it.
            return "pending", f"heavy: a newer {wf} run on {sha[:12]} names no pull request"
        live = self.ro.get(f"/repos/{{repo}}/actions/runs/{rid}")
        latest = live["run_attempt"]
        jobs = list(self.ro.paginate(f"/repos/{{repo}}/actions/runs/{rid}/jobs", {"filter": "all"}, key="jobs"))
        job = effective_job(jobs, h.job, latest)
        fold = effective_job(jobs, h.fold_job, latest) if h.fold_job else None
        step = heavy_gate_step(fold)
        if (job is None or job.get("conclusion") == "skipped") and fold is not None and step is not None:
            # ci-gate.yml with heavy-gate true: its `heavy-gate` step runs only when the heavy job ran, so a
            # skipped step fails like a skipped gate job.
            if live["status"] != "completed" and (fold.get("run_attempt") != latest or fold.get("status") != "completed"):
                return "pending", f"heavy {h.fold_job} running in run {rid}"
            if step.get("conclusion") != "success":
                return "failure", f"heavy: step {HEAVY_GATE_STEP} of {h.fold_job} {step.get('conclusion')} in run {rid}"
            if fold.get("conclusion") != "success":
                return "failure", f"heavy {h.fold_job} {fold.get('conclusion')} in run {rid}"
            return "success", f"heavy passed in run {rid}"
        if live["status"] != "completed":
            # An older attempt's result never stands in while a newer attempt may rerun the job.
            if not job or job.get("run_attempt") != latest or job.get("status") != "completed":
                return "pending", f"heavy {h.job} running in run {rid}"
        elif job is None:
            return "failure", f"heavy {h.job} did not run in run {rid}; the release PR must run the heavy tier"
        if job.get("conclusion") != "success":
            return "failure", f"heavy {h.job} {job.get('conclusion')} in run {rid}"
        return "success", f"heavy passed in run {rid}"

    def _heavy_run_of(self, run: dict[str, Any], sha: str, head_ref: str) -> bool:
        """A pull_request run of heavy.workflow on the release PR's commit and same-repo branch.
        heavy_result then requires the run to name the PR, and waits when a newer run names none."""
        h = self.fams.heavy
        return (
            h is not None
            and run.get("path") == h.workflow
            and run.get("event") == "pull_request"
            and run.get("head_sha") == sha
            and run.get("head_branch") == head_ref
            and (run.get("head_repository") or {}).get("full_name") == self.repo_name
        )

    def candidates_for(self, comp: Component, version: str, tree: str) -> list[Candidate]:
        out = []
        for fam in comp.rc_families:
            for tag in self.repo.tags_with_prefix(f"{fam.ref_prefix}{version}-rc."):
                cand = self.candidate(tag)
                if cand and cand.component == comp.name and cand.version == version and cand.tree == tree:
                    out.append(cand)
        return out


# The step of ci-gate.yml's verdict job that judges the heavy tier when its heavy-gate input is true.
HEAVY_GATE_STEP = "heavy-gate"


def heavy_gate_step(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """The `heavy-gate` step of a ci-gate verdict job, or None when the job or the step is missing."""
    if job is None:
        return None
    return next((s for s in job.get("steps") or [] if s.get("name") == HEAVY_GATE_STEP), None)


def effective_job(jobs: list[dict[str, Any]], name: str, attempt: int) -> dict[str, Any] | None:
    """T3 row 5: the newest job of a gate up to the certified attempt."""
    mine = [j for j in jobs if j.get("name") == name and j.get("run_attempt", 0) <= attempt]
    if not mine:
        return None
    return max(mine, key=lambda j: (j.get("run_attempt", 0), j.get("completed_at") or ""))


def release_problem(release: dict[str, Any], bot_login: str, immutable: bool) -> str:
    """T3 row 3's release checks: published, by the release App, and immutable when the families
    file says the repository has immutable releases on."""
    if release.get("draft"):
        return f"release {release.get('tag_name')} is not published"
    if (release.get("author") or {}).get("login") != bot_login:
        return f"release {release.get('tag_name')} was not created by {bot_login}"
    if immutable and release.get("immutable") is not True:
        return f"release {release.get('tag_name')} is not immutable; turn on immutable releases, or set immutable-releases: false"
    return ""


def asset_sha256(ro: Api, asset: dict[str, Any]) -> str:
    digest = str(asset.get("digest") or "")
    if digest.startswith("sha256:"):
        return digest.removeprefix("sha256:")
    return sha256(ro.download(f"/repos/{{repo}}/releases/assets/{asset['id']}"))


def asset_problem(ro: Api, release: dict[str, Any], manifest: dict[str, Any]) -> str:
    """T3 row 4: the release holds exactly the manifest's assets, with the manifest's digests."""
    want = {a["name"]: a["sha256"] for a in manifest.get("assets", [])}
    have = {a["name"]: a for a in release.get("assets", []) if a["name"] != "release-manifest.json"}
    if set(want) != set(have):
        extra, missing = sorted(set(have) - set(want)), sorted(set(want) - set(have))
        return f"T3 row 4: assets differ from the manifest (extra {extra}, missing {missing})"
    for name, asset in have.items():
        if asset_sha256(ro, asset) != want[name]:
            return f"T3 row 4: asset {name} changed since staging"
    return ""


# --- parts C and D: targets and verdicts --------------------------------------------------------


@dataclass
class Target:
    kind: str  # pr or queue
    pr: int
    base_sha: str
    head_sha: str
    head_ref: str = ""
    retained: bool = False  # the B5 event head (rev 7)


@dataclass
class Verdict:
    state: str  # success, failure, pending
    description: str
    row: str


def _desc(text: str) -> str:
    return text if len(text) <= MAX_DESC else text[: MAX_DESC - 1] + "…"


class Judge:
    """T8 part C for one target. Every read failure becomes V1."""

    def __init__(self, gate: Gate, queue: list[dict[str, Any]] | None) -> None:
        self.g = gate
        self.queue = queue or []
        self.pulls: dict[int, dict[str, Any]] = {}
        self.affected_cache: dict[tuple[str, str], dict[str, list[str]]] = {}

    def pull(self, n: int) -> dict[str, Any]:
        if n not in self.pulls:
            self.pulls[n] = self.g.ro.get(f"/repos/{{repo}}/pulls/{n}")
        return self.pulls[n]

    def affected(self, before: str, after: str) -> dict[str, list[str]]:
        key = (before, after)
        if key not in self.affected_cache:
            try:
                self.affected_cache[key] = t2.affected(self.g.repo.read, self.g.fams, self.g.config, before, after)
            except t2.Unresolved as exc:
                raise Unresolved(str(exc)) from None
        return self.affected_cache[key]

    def pair(self, t: Target) -> tuple[str, str]:
        if t.kind == "pr":
            return self.g.repo.merge_base(t.base_sha, t.head_sha), t.head_sha
        return t.base_sha, t.head_sha

    def members(self, t: Target) -> list[dict[str, Any]] | None:
        entries = sorted(self.queue, key=lambda e: e["position"])
        idx = next((i for i, e in enumerate(entries) if e["headCommit"]["oid"] == t.head_sha), None)
        if idx is None:
            return None
        members = entries[: idx + 1]
        m = re.search(r"/pr-(\d+)-", t.head_ref or "")
        if t.head_ref and (not m or int(m.group(1)) != members[-1]["pullRequest"]["number"]):
            return None
        return members

    def verdict(self, t: Target) -> Verdict:
        try:
            return self._verdict(t)
        except (ApiError, Unresolved, CiwfError) as exc:
            return Verdict("failure", _desc(f"unresolved: {exc}"), "V1")

    def _verdict(self, t: Target) -> Verdict:
        if t.kind == "pr":
            pull = self.pull(t.pr)
            before, after = self.pair(t)
            if not self.g.is_release_pr(pull):
                changed = self.affected(before, after)
                if not changed:
                    return Verdict("success", "not a release PR", "V2")
                labels = next(iter(changed.values()))
                return Verdict("failure", _desc(f"release-owned field {labels[0]} changes only through the release PR"), "V3")
            return self.release(before, after, t.pr)
        members = self.members(t)
        if members is None:
            return Verdict("failure", "unresolved queue membership", "V8")
        release = [m for m in members if self.g.is_release_pr(self.pull(m["pullRequest"]["number"]))]
        if not release:
            # Against the base branch, not base_sha (the entry ahead): under HEADGREEN the entries ahead merge
            # on this head's verdict, so it covers their changes too.
            if self.affected(queue_base(self.g.ro, self.g.default_branch, t.head_sha), t.head_sha):
                return Verdict("failure", "release-owned field changed outside a release PR", "V10")
            return Verdict("success", "ordinary group", "V9")
        if len(members) > 1:
            return Verdict("failure", "queue the release PR alone", "V11")
        v = self.release(t.base_sha, t.head_sha, members[0]["pullRequest"]["number"])
        return Verdict(v.state, v.description, f"V12/{v.row}")

    def release(self, before: str, after: str, pr: int) -> Verdict:
        """V4-V7 for the pair. pr is the release PR whose heavy run counts: the target's own PR, or
        the queue head's one member, whose head tree must equal tree(after)."""
        changed = self.affected(before, after)
        if not changed:
            return Verdict("failure", "release PR changes no release-owned field", "V4")
        tree = self.g.repo.tree(after)
        ok, waiting, missing, free = [], [], [], []
        for name in sorted(changed):
            comp = self.g.fams.component(name)
            if not comp.require_rc:
                free.append(name)
                continue
            version = t2.version_at(self.g.repo.read, self.g.fams, comp, after)
            if not version:
                raise Unresolved(f"{comp.name} has no manifest version at {after[:12]}")
            cands = self.g.candidates_for(comp, version, tree)
            done = sorted((c for c in cands if c.state == A3), key=lambda c: c.tag)
            if done:
                ok.append(done[-1].tag)
                continue
            live = [c for c in cands if c.state in (A1, A2)]
            if live:
                c = live[-1]
                waiting.append(f"candidate {c.tag} " + ("running" if c.state == A1 else "awaiting certification"))
            else:
                missing.append(name)
        failures = [f"cut a candidate for {', '.join(missing)}"] if missing else []
        heavy_note = ""
        if free and self.g.fams.heavy:
            # require-rc false: the heavy tier on the release PR's head stands in for the RC run.
            pull = self.pull(pr)
            sha = pull["head"]["sha"]
            if self.g.repo.tree(sha) != tree:
                state, heavy_note = "failure", f"heavy ran on {sha[:12]}, another tree; wait for the release PR to update"
            else:
                state, heavy_note = self.g.heavy_result(sha, pull)
            if state == "failure":
                failures.append(heavy_note)
            elif state == "pending":
                waiting.append(heavy_note)
        if failures:
            return Verdict("failure", _desc("; ".join(failures)), "V7")
        if waiting:
            return Verdict("pending", _desc("; ".join(waiting)), "V6")
        parts = [f"certified {t}" for t in ok] + ([f"require-rc false: {', '.join(free)}"] if free else [])
        if heavy_note:
            parts.append(heavy_note)
        return Verdict("success", _desc("; ".join(parts)), "V5")


# --- posting -------------------------------------------------------------------------------------


def current_status(ro: Api, sha: str) -> dict[str, Any] | None:
    combined = ro.get(f"/repos/{{repo}}/commits/{sha}/status")
    return next((s for s in combined.get("statuses", []) if s.get("context") == CONTEXT), None)


def post(g: Gate, sha: str, v: Verdict) -> bool:
    """Post the status where it differs from the SHA's current one; True when posted."""
    cur = current_status(g.ro, sha)
    if cur and cur.get("state") == v.state and cur.get("description") == v.description:
        return False
    if g.rw is None:
        raise CiwfError("no release App token; pass app-client-id and app-private-key")
    g.rw.send("POST", f"/repos/{{repo}}/statuses/{sha}", {"state": v.state, "context": CONTEXT, "description": v.description})
    return True


# --- queue listing (B7 step 2) ---------------------------------------------------------------------

QUEUE_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) {
      entries(first: 100) { nodes { position headCommit { oid } baseCommit { oid } pullRequest { number } } }
    }
  }
}
"""


def list_queue(g: Gate) -> list[dict[str, Any]]:
    owner, name = g.repo_name.split("/", 1)
    data = g.ro.graphql(QUEUE_QUERY, {"owner": owner, "name": name, "branch": g.default_branch})
    mq = (data.get("repository") or {}).get("mergeQueue")
    return list(((mq or {}).get("entries") or {}).get("nodes") or [])


def queue_head_gone(g: Gate, t: Target) -> str:
    """Independent evidence that a retained queue head left the queue (rev 8): its ref is gone or
    moved, or its PR is merged or closed. A listing alone never decides it."""
    ref = g.ro.get_or_none(f"/repos/{{repo}}/git/ref/{t.head_ref.removeprefix('refs/')}") if t.head_ref else None
    if t.head_ref and ref is None:
        return f"ref {t.head_ref} deleted"
    if ref and ref["object"]["sha"] != t.head_sha:
        return f"ref {t.head_ref} moved"
    m = re.search(r"/pr-(\d+)-", t.head_ref or "")
    if m:
        pull = g.ro.get(f"/repos/{{repo}}/pulls/{m.group(1)}")
        if pull.get("merged_at") or pull.get("state") == "closed":
            return f"PR #{m.group(1)} {'merged' if pull.get('merged_at') else 'closed'}"
    return ""


# --- the two writers -------------------------------------------------------------------------------


def open_release_prs(g: Gate) -> list[dict[str, Any]]:
    pulls = g.ro.paginate("/repos/{repo}/pulls", {"state": "open", "base": g.default_branch})
    return [p for p in pulls if g.is_release_pr(p)]


def run_pr(g: Gate, event: dict[str, Any]) -> int:
    """W1 (B1): a non-release PR head gets V2 or V3. Release PRs and shared heads are W2's."""
    pull = event.get("pull_request") or {}
    if not pull:
        raise CiwfError("the pr job runs on pull_request or pull_request_target only")
    head = pull["head"]["sha"]
    if g.is_release_pr(pull):
        gha.annotate("notice", f"#{pull['number']} is a release PR; the reconcile job writes {CONTEXT} on it")
        return 0
    try:
        release_heads = {p["head"]["sha"] for p in open_release_prs(g)}
    except ApiError as exc:
        # W1 may write only a head that no release PR shares (B1). When that is unknown it writes
        # nothing: the PR's next event, or a reconcile, posts the status.
        raise CiwfError(
            f"cannot list the open release PRs ({exc}); {CONTEXT} is left unwritten on {head[:12]}; rerun the job"
        ) from None
    if head in release_heads:
        gha.annotate("notice", f"{head[:12]} is also a release-PR head; W1 does not write it")
        return 0
    judge = Judge(g, [])
    judge.pulls[pull["number"]] = pull
    v = judge.verdict(Target("pr", pull["number"], pull["base"]["sha"], head))
    posted = post(g, head, v)
    gha.write_summary(
        f"rc-gate pr: #{pull['number']} {head[:12]} {v.row} {v.state} `{v.description}` ({'posted' if posted else 'unchanged'})"
    )
    gha.write_outputs({"verdict": v.state})
    return 0


def run_reconcile(g: Gate, event_name: str, event: dict[str, Any], run_id: str = "") -> int:
    """W2 (B2-B7)."""
    sleep = g.ro.sleep
    # Step 2a (read-only): targets.
    targets: list[Target] = []
    errors: list[str] = []
    # A listing that failed leaves its targets unknown, so they get no status below. A failure of
    # any other read leaves the target in the loops below, which post V1 (unresolved) on it.
    unlisted: list[str] = []
    try:
        for p in open_release_prs(g):
            targets.append(Target("pr", p["number"], p["base"]["sha"], p["head"]["sha"]))
    except ApiError as exc:
        errors.append(f"release PRs: {exc}")
        unlisted.append("release PRs")
    queue: list[dict[str, Any]] = []
    try:
        queue = list_queue(g)
    except ApiError as exc:
        errors.append(f"merge queue: {exc}")
        unlisted.append("merge queue")
    retained: Target | None = None
    if event_name == "merge_group":
        mg = event.get("merge_group") or {}
        retained = Target("queue", 0, mg["base_sha"], mg["head_sha"], mg.get("head_ref", ""), retained=True)
        for attempt in range(3):
            if any(e["headCommit"]["oid"] == retained.head_sha for e in queue):
                break
            if attempt < 2:
                sleep(10)
                try:
                    queue = list_queue(g)
                    if "merge queue" in unlisted:
                        unlisted.remove("merge queue")
                except ApiError as exc:
                    errors.append(f"merge queue: {exc}")
                    if "merge queue" not in unlisted:
                        unlisted.append("merge queue")
    for e in queue:
        if retained and e["headCommit"]["oid"] == retained.head_sha:
            continue
        targets.append(Target("queue", e["pullRequest"]["number"], e["baseCommit"]["oid"], e["headCommit"]["oid"]))
    if retained:
        gone = ""
        if not any(e["headCommit"]["oid"] == retained.head_sha for e in queue):
            try:
                gone = queue_head_gone(g, retained)
            except ApiError as exc:
                errors.append(f"queue head: {exc}")
        if gone:
            g.summary.append(f"- discarded: queue head gone ({gone}) {retained.head_sha[:12]}")
        else:
            targets.insert(0, retained)

    judge = Judge(g, queue)
    # Step 1: issue and revoke, for the candidate runs of the active targets and the event's run.
    event_runs = []
    if event_name == "workflow_run":
        event_runs.append(event["workflow_run"])
    elif run_id:
        event_runs.append(g.ro.get(f"/repos/{{repo}}/actions/runs/{run_id}"))
    # Only a push run of the release workflow is a candidate run; a run of another workflow (the
    # PR workflow that carries the heavy tier) only asks for the verdicts to be recomputed.
    event_runs = [r for r in event_runs if r.get("path") == g.fams.release_workflow and r.get("event") == "push"]
    for run in event_runs:
        try:
            cand = g.candidate(run.get("head_branch", ""), g.ro.get(f"/repos/{{repo}}/actions/runs/{run['id']}"))
            if cand:
                g.issue(cand)
        except ApiError as exc:
            errors.append(f"run {run.get('id')}: {exc}")
    for t in targets:
        try:
            before, after = judge.pair(t)
            changed = judge.affected(before, after)
            tree = g.repo.tree(after)
            for name in changed:
                comp = g.fams.component(name)
                if not comp.require_rc:
                    continue
                version = t2.version_at(g.repo.read, g.fams, comp, after)
                for cand in g.candidates_for(comp, version or "", tree) if version else []:
                    g.issue(cand)
        except (ApiError, Unresolved, CiwfError) as exc:
            # The verdict below reports the same read failure as V1.
            errors.append(f"{t.kind} {t.head_sha[:12]}: {exc}")
    # Steps 3-5: verdict, re-read, post. The status is per SHA, so targets that share a head get
    # one combined verdict: a failure or a pending verdict of one of them is never overwritten.
    rows = []
    kept: dict[str, list[tuple[Target, Verdict]]] = {}
    for t in targets:
        v = judge.verdict(t)
        keep, why = reread(g, t)
        if keep is None:
            v = Verdict("failure", _desc(f"unresolved: {why}"), "V1")
        elif not keep:
            rows.append(f"| {t.kind} | #{t.pr} | `{t.head_sha[:12]}` | {v.row} | discarded: {why} |")
            continue
        kept.setdefault(t.head_sha, []).append((t, v))
    for sha, pairs in kept.items():
        v = combine([v for _, v in pairs])
        posted = post(g, sha, v)
        for t, own in pairs:
            rows.append(
                f"| {t.kind} | #{t.pr} | `{sha[:12]}` | {own.row} {own.state} | {own.description}{'' if posted else ' (unchanged)'} |"
            )
    summary = ["### rc-gate reconcile", "", f"Event: `{event_name}`.", ""]
    if rows:
        summary += ["| Target | PR | Head | Verdict | Result |", "|---|---|---|---|---|", *rows, ""]
    else:
        summary.append("No release-PR or merge-queue targets.\n")
    summary += g.summary + [f"- read error: {e}" for e in errors]
    if unlisted:
        summary.append(f"- unlisted, so possibly without a status: {', '.join(unlisted)}")
    gha.write_summary("\n".join(summary))
    # Read errors alone keep the exit 0: every target that was listed has its status (a failed
    # re-read or verdict read posts V1), and the summary names the error. A failed listing is
    # different: a release target missing from it ends with no status and nothing says so, so the
    # job fails and a rerun posts it.
    if unlisted:
        gha.annotate(
            "error", f"the reconcile could not list {', '.join(unlisted)}; targets there may have no status; rerun the job"
        )
        return 1
    return 0


def combine(verdicts: list[Verdict]) -> Verdict:
    """One status for the targets that share a SHA: the first failure, else the first pending
    verdict, else the first success."""
    for state in ("failure", "pending"):
        hit = next((v for v in verdicts if v.state == state), None)
        if hit:
            return hit
    return verdicts[0]


def reread(g: Gate, t: Target) -> tuple[bool | None, str]:
    """B7 step 4: discard a result whose target moved or left. None when the re-read itself
    failed: the verdict then becomes V1, never the result computed before it."""
    try:
        if t.kind == "pr":
            pull = g.ro.get(f"/repos/{{repo}}/pulls/{t.pr}")
            if pull.get("state") != "open" or pull["head"]["sha"] != t.head_sha:
                return False, "PR head moved or PR closed"
            return True, ""
        if t.retained:
            gone = queue_head_gone(g, t)
            return (not gone), gone
        if not any(e["headCommit"]["oid"] == t.head_sha for e in list_queue(g)):
            return False, "queue entry gone or rebuilt"
        return True, ""
    except ApiError as exc:
        return None, f"re-read of the target failed: {exc}"


# --- entry point -----------------------------------------------------------------------------------


def build_gate(make_api: Callable[[str], Api] | None = None) -> Gate:
    repo = gha.env("GITHUB_REPOSITORY")
    if not repo:
        raise CiwfError("GITHUB_REPOSITORY is unset")
    make_api = make_api or (lambda tok: Api(tok, repo))
    ro = make_api(gha.env("CIWF_READ_TOKEN"))
    app_token = gha.env("CIWF_APP_TOKEN")
    rw = make_api(app_token) if app_token else None
    default_branch = gha.env("CIWF_DEFAULT_BRANCH") or ro.get("/repos/{repo}")["default_branch"]
    ref = gha.env("CIWF_CONFIG_REF") or default_branch
    families_file = gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml")
    try:
        text = ro.raw(f"/repos/{{repo}}/contents/{families_file}", {"ref": ref}).decode("utf-8")
    except ApiError as exc:
        raise CiwfError(f"cannot read {families_file} at {ref}: {exc}") from None
    fams = fam_mod.parse(text, families_file)
    try:
        config = json.loads(ro.raw(f"/repos/{{repo}}/contents/{fams.config_file}", {"ref": ref}))
    except (ApiError, ValueError) as exc:
        raise CiwfError(f"cannot read {fams.config_file} at {ref}: {exc}") from None
    bot = gha.env("CIWF_BOT_LOGIN")
    if not bot:
        raise CiwfError("bot-login is empty; pass ${{ vars.RELEASE_APP_BOT_LOGIN }}")
    return Gate(
        repo_name=repo,
        ro=ro,
        rw=rw,
        fams=fams,
        config=config,
        bot_login=bot,
        app_slug=gha.env("CIWF_APP_SLUG") or bot.removesuffix("[bot]"),
        default_branch=gha.env("CIWF_BASE_BRANCH") or fams.base_branch or default_branch,
    )


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("pr", "reconcile"):
        raise CiwfError("usage: python -m ciwf.certify {pr,reconcile}")
    event_path = gha.env("GITHUB_EVENT_PATH")
    event: dict[str, Any] = {}
    if event_path:
        try:
            with open(event_path, encoding="utf-8") as f:
                event = json.load(f)
        except (OSError, ValueError) as exc:
            raise CiwfError(f"cannot read the event payload {event_path}: {exc}") from None
    g = build_gate()
    if sys.argv[1] == "pr":
        return run_pr(g, event)
    return run_reconcile(g, gha.env("GITHUB_EVENT_NAME"), event, gha.env("CIWF_RUN_ID"))


if __name__ == "__main__":
    gha.run_main(main)
