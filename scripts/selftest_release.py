"""The end-to-end release self-test (self-test-release.yml): a disposable fixture branch and release
PR, an RC cut, certification, and a stable promotion that stages a draft and never publishes it.

    python scripts/selftest_release.py setup     # base branch, release-PR branch and the PR
    python scripts/selftest_release.py wait      # the fixture release run on CIWF_TAG succeeds
    python scripts/selftest_release.py assert-before  # V7 on the release-PR head before any RC
    python scripts/selftest_release.py assert-rc      # certificate, V5, published immutable
                                                      # prerelease that refuses an upload and a
                                                      # tag move
    python scripts/selftest_release.py promote   # fast-forward the base branch, tag stable
    python scripts/selftest_release.py assert-stable  # draft staged, never published (the
                                                      # stable run passing proves provenance found
                                                      # the certified candidate)
    python scripts/selftest_release.py cleanup   # close the PR, delete releases, tags, branches

Every name carries the run id and attempt, so parallel runs never share a tag or branch.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))

from ciwf import gha
from ciwf.certify import CERT_PREFIX, CONTEXT
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

FIX = "fixtures/release"
PKG = f"{FIX}/pkg"
PREFIX = "ciwf-selftest-"
FIXTURE_WORKFLOW = "self-test-release-fixture.yml"
REFUSAL = "no certified candidate of selftest"


def names() -> dict[str, str]:
    run, attempt = gha.env("GITHUB_RUN_ID"), gha.env("GITHUB_RUN_ATTEMPT", "1")
    version = f"0.{attempt}.{run}"
    return {
        "version": version,
        "base": f"ciwf-selftest/base-{run}-{attempt}",
        "rp": f"ciwf-selftest/rp-{run}-{attempt}",
        "rc-prefix": f"{PREFIX}v{version}-rc.",
        "stable": f"{PREFIX}v{version}",
    }


def api(token_env: str = "CIWF_TOKEN") -> Api:
    return Api(gha.env(token_env), gha.env("GITHUB_REPOSITORY"))


def commit_with(a: Api, parent: str, changes: dict[str, str], message: str) -> str:
    base_tree = a.get(f"/repos/{{repo}}/git/commits/{parent}")["tree"]["sha"]
    entries = []
    for path, text in changes.items():
        blob = a.send(
            "POST", "/repos/{repo}/git/blobs", {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
        )
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    tree = a.send("POST", "/repos/{repo}/git/trees", {"base_tree": base_tree, "tree": entries})
    return a.send("POST", "/repos/{repo}/git/commits", {"message": message, "tree": tree["sha"], "parents": [parent]})["sha"]


def cmd_setup() -> int:
    a = api()
    n = names()
    head = gha.env("CIWF_HEAD_SHA") or gha.env("GITHUB_SHA")
    base = commit_with(
        a,
        head,
        {f"{FIX}/manifest.json": json.dumps({PKG: "0.0.0"}) + "\n", f"{PKG}/version.txt": "0.0.0\n"},
        "chore: self-test release fixture base",
    )
    a.send("POST", "/repos/{repo}/git/refs", {"ref": f"refs/heads/{n['base']}", "sha": base})
    rp = commit_with(
        a,
        base,
        {
            f"{FIX}/manifest.json": json.dumps({PKG: n["version"]}) + "\n",
            f"{PKG}/version.txt": n["version"] + "\n",
            f"{FIX}/base-branch": n["base"] + "\n",
        },
        f"chore(selftest): release {n['version']}",
    )
    a.send("POST", "/repos/{repo}/git/refs", {"ref": f"refs/heads/{n['rp']}", "sha": rp})
    pr = a.send(
        "POST",
        "/repos/{repo}/pulls",
        {
            "title": f"chore(selftest): release {n['version']}",
            "head": n["rp"],
            "base": n["base"],
            "body": "Disposable release-PR fixture of self-test-release.yml; it is closed and deleted by the same run.",
            "draft": False,
        },
    )
    out = {
        "pr": str(pr["number"]),
        "base-branch": n["base"],
        "base-sha": base,
        "head-sha": rp,
        "version": n["version"],
        "stable-tag": n["stable"],
    }
    gha.write_outputs(out)
    gha.write_summary(f"self-test release fixture: PR #{pr['number']} {n['rp']} -> {n['base']}, version {n['version']}")
    return 0


DENIED = "Resource not accessible by integration"


def write_allowed(a: Api, method: str, path: str, body: dict) -> bool:
    """True when the write succeeds, False on GitHub's explicit permission denial. Anything else
    (a rate limit, a 5xx, a transport error) is indeterminate and fails the probe."""
    try:
        a.send(method, path, body)
        return True
    except ApiError as exc:
        if exc.status == 403 and DENIED in str(exc) and "rate limit" not in str(exc).lower():
            return False
        raise CiwfError(f"the grant probe is indeterminate ({exc}); rerun the job") from None


def cmd_probe() -> int:
    """Try the two writes certification needs on the disposable fixture base commit, with an App
    token that carries every permission the installation has."""
    a = api()
    sha = gha.env("CIWF_BASE_SHA")
    checks = write_allowed(
        a,
        "POST",
        "/repos/{repo}/check-runs",
        {"name": "ciwf-selftest/probe", "head_sha": sha, "status": "completed", "conclusion": "neutral"},
    )
    statuses = write_allowed(
        a,
        "POST",
        f"/repos/{{repo}}/statuses/{sha}",
        {"state": "success", "context": "ciwf-selftest/probe", "description": "grant probe"},
    )
    certify = checks and statuses
    gha.write_outputs({"certify": "true" if certify else "false"})
    if not certify:
        gha.annotate(
            "warning",
            f"the release App lacks {'checks' if not checks else ''}{' and ' if not checks and not statuses else ''}{'statuses' if not statuses else ''} write; "
            "certification is not exercised (design §17, owner action)",
        )
    return 0


def cmd_wait() -> int:
    a = api()
    tag = gha.env("CIWF_TAG")
    deadline = time.monotonic() + float(gha.env("CIWF_WAIT_MINUTES", "20")) * 60
    sha = ""
    while time.monotonic() < deadline:
        ref = a.get_or_none(f"/repos/{{repo}}/git/ref/tags/{tag}")
        if ref:
            obj = ref["object"]
            while obj["type"] == "tag":
                obj = a.get(f"/repos/{{repo}}/git/tags/{obj['sha']}")["object"]
            sha = obj["sha"]
            runs = a.get(f"/repos/{{repo}}/actions/workflows/{FIXTURE_WORKFLOW}/runs", {"head_sha": sha, "event": "push"})[
                "workflow_runs"
            ]
            runs = [r for r in runs if r.get("head_branch") == tag]
            if runs and runs[0]["status"] == "completed":
                run = runs[0]
                gha.write_outputs({"run-id": str(run["id"]), "conclusion": run["conclusion"], "sha": sha})
                if gha.env("CIWF_EXPECT", "success") == "provenance-refusal":
                    return expect_refusal(a, run, tag)
                if run["conclusion"] != "success":
                    raise CiwfError(f"the fixture release run {run['html_url']} on {tag} ended {run['conclusion']}")
                gha.write_summary(f"fixture release run on `{tag}`: {run['html_url']} succeeded")
                return 0
        time.sleep(20)
    raise CiwfError(f"no completed fixture release run on {tag} within the wait")


def expect_refusal(a: Api, run: dict, tag: str) -> int:
    """The run on a stable tag with no certified candidate must fail in provenance, before any
    job that holds a secret, and stage nothing."""
    jobs = {j["name"]: j for j in a.paginate(f"/repos/{{repo}}/actions/runs/{run['id']}/jobs", key="jobs")}
    problems: list[str] = []
    expect(run["conclusion"] == "failure", f"the stable run ended {run['conclusion']}", problems)
    prov = jobs.get("fixture / provenance") or {}
    expect(prov.get("conclusion") == "failure", f"fixture / provenance is {prov.get('conclusion')}", problems)
    if prov.get("id"):
        # The refusal must be the missing certificate, not any other failure of the job.
        notes = a.get(f"/repos/{{repo}}/check-runs/{prov['id']}/annotations")
        reasons = [n.get("message", "") for n in notes if n.get("annotation_level") == "failure"]
        expect(
            any(r.startswith(REFUSAL) for r in reasons),
            f"provenance refused with '{REFUSAL}...' (annotations: {reasons})",
            problems,
        )
    stage = (jobs.get("fixture / stage") or {}).get("conclusion")
    expect(stage in (None, "skipped"), f"fixture / stage is {stage}", problems)
    drafts_api = api("CIWF_APP_TOKEN") if gha.env("CIWF_APP_TOKEN") else a
    expect(
        not [r for r in drafts_api.paginate("/repos/{repo}/releases") if r["tag_name"] == tag],
        f"no release, draft or published, exists for {tag}",
        problems,
    )
    return finish(problems)


def status(a: Api, sha: str) -> dict:
    combined = a.get(f"/repos/{{repo}}/commits/{sha}/status")
    found = next((s for s in combined.get("statuses", []) if s.get("context") == CONTEXT), None)
    if not found:
        raise CiwfError(f"{sha[:12]} has no {CONTEXT} status")
    return found


def expect(cond: bool, msg: str, problems: list[str]) -> None:
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        problems.append(msg)


def cmd_assert_before() -> int:
    a = api()
    s = status(a, gha.env("CIWF_HEAD_SHA"))
    problems: list[str] = []
    expect(s["state"] == "failure", f"V7 before any RC: state {s['state']}", problems)
    expect(s["description"] == "cut a candidate for selftest", f"V7 description: {s['description']!r}", problems)
    return finish(problems)


UPLOAD_REFUSAL = "Cannot upload assets to an immutable release"
TAG_REFUSAL = "Cannot update this protected ref"


def refused(write, expected: str) -> tuple[bool, str]:
    """(True, message) when GitHub answers the write with a 422 that carries `expected`, the
    refusal of an immutable release. A success or any other error (a rate limit, a missing grant,
    an invalid ref) is (False, message), so it can't pass as proof of immutability."""
    try:
        write()
    except ApiError as exc:
        return exc.status == 422 and expected in str(exc), f"{exc.status} {exc}"
    return False, "accepted"


def check_immutable(a: Api, rel: dict, tag: str, tag_sha: str, base: str, problems: list[str]) -> None:
    """The published RC is immutable: GitHub refuses a new asset and a tag move, and neither
    changes the release. A wrong success is reported; cleanup still deletes the release and tag."""
    expect(rel.get("immutable") is True, f"the RC release is immutable ({rel.get('immutable')!r})", problems)
    before = sorted(x["name"] for x in rel["assets"])
    upload = rel["upload_url"].split("{", 1)[0] + "?" + urllib.parse.urlencode({"name": "ciwf-immutable-probe.txt"})
    ok, why = refused(lambda: a.upload(upload, b"must be refused\n", "text/plain"), UPLOAD_REFUSAL)
    expect(ok, f"an asset upload to the published RC is refused ({why})", problems)
    ok, why = refused(lambda: a.send("PATCH", f"/repos/{{repo}}/git/refs/tags/{tag}", {"sha": base, "force": True}), TAG_REFUSAL)
    expect(ok, f"moving the RC tag is refused ({why})", problems)
    after = a.get(f"/repos/{{repo}}/releases/{rel['id']}")
    expect(sorted(x["name"] for x in after["assets"]) == before, "the RC assets are unchanged", problems)
    obj = a.get(f"/repos/{{repo}}/git/ref/tags/{tag}")["object"]
    while obj["type"] == "tag":
        obj = a.get(f"/repos/{{repo}}/git/tags/{obj['sha']}")["object"]
    expect(obj["sha"] == tag_sha, f"the RC tag still points at {tag_sha[:12]} ({obj['sha'][:12]})", problems)


def cmd_assert_rc() -> int:
    a = api()
    tag, sha, head = gha.env("CIWF_TAG"), gha.env("CIWF_TAG_SHA"), gha.env("CIWF_HEAD_SHA")
    problems: list[str] = []
    expect(sha == head, "the RC tag is on the release-PR head", problems)
    rel = a.get_or_none(f"/repos/{{repo}}/releases/tags/{tag}")
    expect(bool(rel) and rel["prerelease"] and not rel["draft"], "the RC release is a published prerelease", problems)
    if rel:
        names_ = sorted(x["name"] for x in rel["assets"])
        v = tag.removeprefix(PREFIX + "v")
        want = sorted(["SHA256SUMS", "release-manifest.json", f"ciwf-selftest-{v}.tar.gz", f"ciwf-selftest-{v}.tar.gz.spdx.json"])
        expect(names_ == want, f"RC assets {names_}", problems)
        # The write probes need contents: write, so they use the release App token.
        check_immutable(api("CIWF_APP_TOKEN"), rel, tag, sha, gha.env("CIWF_BASE_SHA"), problems)
    if gha.env("CIWF_CERTIFY") != "true":
        gha.annotate(
            "warning",
            "certification not exercised: the release App token cannot get checks: write and statuses: write (design §17, owner action)",
        )
        return finish(problems)
    checks = a.get(f"/repos/{{repo}}/commits/{sha}/check-runs", {"check_name": CERT_PREFIX + "selftest"})["check_runs"]
    ok = [c for c in checks if c.get("conclusion") == "success" and c.get("external_id") == f"{gha.env('CIWF_RUN')}/1"]
    expect(bool(ok), f"certificate {CERT_PREFIX}selftest for run {gha.env('CIWF_RUN')}/1 is success", problems)
    s = status(a, head)
    expect(
        s["state"] == "success" and s["description"] == f"certified {tag}",
        f"V5 on the release-PR head: {s['state']} {s['description']!r}",
        problems,
    )
    return finish(problems)


def cmd_promote() -> int:
    a = api()
    n = names()
    head = gha.env("CIWF_HEAD_SHA")
    a.send("PATCH", f"/repos/{{repo}}/git/refs/heads/{n['base']}", {"sha": head, "force": False})
    a.send("POST", "/repos/{repo}/git/refs", {"ref": f"refs/tags/{n['stable']}", "sha": head})
    gha.write_outputs({"tag": n["stable"]})
    return 0


def cmd_assert_stable() -> int:
    a = api()
    tag = gha.env("CIWF_TAG")
    problems: list[str] = []
    drafts = [r for r in a.paginate("/repos/{repo}/releases") if r["tag_name"] == tag]
    expect(len(drafts) == 1, f"one release for {tag}", problems)
    if drafts:
        expect(drafts[0]["draft"], "the stable release is staged as a draft and never published", problems)
        expect(
            "release-manifest.json" in {x["name"] for x in drafts[0]["assets"]}, "the draft holds release-manifest.json", problems
        )
    try:
        a.get(f"/repos/{{repo}}/releases/tags/{tag}")
        problems.append(f"{tag} is published")
    except ApiError as exc:
        expect(exc.status == 404, f"{tag} has no published release", problems)
    return finish(problems)


def cmd_cleanup() -> int:
    a = api()
    n = names()
    errors = []
    pr = gha.env("CIWF_PR")
    steps = []
    if pr:
        steps.append(("PATCH", f"/repos/{{repo}}/pulls/{pr}", {"state": "closed"}))
    for rel in a.paginate("/repos/{repo}/releases"):
        if rel["tag_name"].startswith(f"{PREFIX}v{n['version']}"):
            steps.append(("DELETE", f"/repos/{{repo}}/releases/{rel['id']}", None))
    for ref in a.paginate(f"/repos/{{repo}}/git/matching-refs/tags/{PREFIX}v{n['version']}"):
        steps.append(("DELETE", f"/repos/{{repo}}/git/{ref['ref']}", None))
    steps += [
        ("DELETE", f"/repos/{{repo}}/git/refs/heads/{n['rp']}", None),
        ("DELETE", f"/repos/{{repo}}/git/refs/heads/{n['base']}", None),
    ]
    for method, path, body in steps:
        try:
            a.send(method, path, body)
            print(f"{method} {path}")
        except ApiError as exc:
            if exc.status not in (404, 422):
                errors.append(str(exc))
    for e in errors:
        gha.annotate("warning", f"cleanup: {e}")
    return 1 if errors else 0


def finish(problems: list[str]) -> int:
    for p in problems:
        gha.annotate("error", p)
    return 1 if problems else 0


COMMANDS = {
    "setup": cmd_setup,
    "probe": cmd_probe,
    "wait": cmd_wait,
    "assert-before": cmd_assert_before,
    "assert-rc": cmd_assert_rc,
    "promote": cmd_promote,
    "assert-stable": cmd_assert_stable,
    "cleanup": cmd_cleanup,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: selftest_release.py {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
