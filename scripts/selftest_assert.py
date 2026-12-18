"""Self-test assertions: `python3 scripts/selftest_assert.py <group>` with NEEDS=toJSON(needs).

Each expectation names a case job in self-test.yml and the outputs it must produce. A case job
that did not succeed fails its group, except a case listed in `optional` for that event.
"""

from __future__ import annotations

import json
import os
import sys

ID = {
    "rust": "RUSTSEC-2021-0003",
    "jinja2": "CVE-2019-10906",
    "requests": "CVE-2018-18074",
    "lodash": "GHSA-35jh-r3h4-6jhm",
    "go": "GO-2021-0113",
    "rack": "CVE-2022-30123",
}


def supply(verdict: str, languages: list[str], **auditors) -> dict:
    """auditors: name -> ("ran", id or 0) | ("skipped",) | ("error",) | ("ran", "targets=2")."""
    return {"verdict": verdict, "languages": languages, "auditors": auditors}


EXPECT: dict[str, dict[str, dict]] = {
    "supply": {
        "supply-rust-vulnerable": supply(
            "fail", ["rust"], **{"osv-scanner": ("ran", ID["rust"]), "cargo-deny": ("ran", ID["rust"])}
        ),
        "supply-rust-clean": supply("pass", ["rust"], **{"osv-scanner": ("ran", 0), "cargo-deny": ("ran", 0)}),
        "supply-python-vulnerable": supply(
            "fail", ["python"], **{"osv-scanner": ("ran", ID["requests"]), "pip-audit": ("ran", ID["jinja2"])}
        ),
        "supply-python-clean": supply("pass", ["python"], **{"osv-scanner": ("ran", 0), "pip-audit": ("ran", 0)}),
        "supply-ts-vulnerable": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-ts-clean": supply("pass", ["js"], **{"osv-scanner": ("ran", 0)}),
        "supply-go-vulnerable": supply("fail", ["go"], **{"osv-scanner": ("ran", ID["go"]), "govulncheck": ("ran", ID["go"])}),
        "supply-go-clean": supply("pass", ["go"], **{"osv-scanner": ("ran", 0), "govulncheck": ("ran", 0)}),
        "supply-ruby-vulnerable": supply(
            "fail", ["ruby"], **{"osv-scanner": ("ran", ID["rack"]), "bundler-audit": ("ran", ID["rack"])}
        ),
        "supply-waiver-expired": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-waiver-scoped": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-mixed-rust": supply("pass", ["rust"], **{"cargo-deny": ("ran", "targets=2")}),
        "supply-forced-empty": supply("error", ["go"], govulncheck=("error",)),
        "supply-exclude": supply("fail", [], **{"osv-scanner": ("ran", ID["rust"]), "cargo-deny": ("skipped",)}),
    },
    "dep-review": {"supply-dep-review": {"dependency_review_ran": True}},
    "security": {
        "security-vulnerable": {"verdict": "fail", "fire": ["actionlint", "zizmor", "pins", "trivy"]},
        "security-clean": {"verdict": "pass", "clean": ["actionlint", "zizmor", "pins", "trivy"]},
    },
    "secrets": {"secrets": {"verdict": "fail", "min_findings": 1}},
    "lint": {
        "lint-rust-bad": {"verdict": "fail", "failed": "cargo-fmt"},
        "lint-rust-clean": {"verdict": "pass"},
        "lint-python-bad": {"verdict": "fail", "failed": "ruff-check"},
        "lint-python-clean": {"verdict": "pass"},
        "lint-ts-bad": {"verdict": "fail", "failed": "tsc"},
        "lint-ts-clean": {"verdict": "pass"},
        "lint-go-bad": {"verdict": "fail", "failed": "go-vet"},
        "lint-go-clean": {"verdict": "pass"},
    },
    "gate": {
        "gate-pass": {"verdict": "pass"},
        "gate-unexpected-skip": {"verdict": "fail"},
        "gate-extra-key": {"verdict": "fail"},
        "gate-no-plan": {"verdict": "fail"},
    },
    "runner": {"runner": {"runs-on": '"ubuntu-latest"', "self-hosted": "false"}},
    "pr-title": {"pr-title-accepted": {"verdict": "pass"}, "pr-title-rejected": {"verdict": "fail"}},
    "docs": {"docs": {"published": ""}},
    "smoke": {"smoke-release-please": {}, "smoke-release-plz": {}, "smoke-pages-deploy": {}, "smoke-openwiki": {}},
}


def check_supply(out: dict, exp: dict) -> list[str]:
    errs = []
    results = json.loads(out.get("results") or "{}")
    if out.get("verdict") != exp["verdict"]:
        errs.append(f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}")
    if json.loads(out.get("languages") or "null") != exp["languages"]:
        errs.append(f"languages {out.get('languages')}, expected {json.dumps(exp['languages'])}")
    for name, want in exp["auditors"].items():
        r = results.get(name, {})
        if r.get("status") != want[0]:
            errs.append(f"{name}: status {r.get('status')!r}, expected {want[0]!r} ({r.get('reason', '')})")
            continue
        if len(want) < 2:
            continue
        if want[1] == 0 and r.get("count") != 0:
            errs.append(f"{name}: {r.get('count')} finding(s) {r.get('ids')}, expected none")
        elif isinstance(want[1], str) and want[1].startswith("targets="):
            if r.get("targets") != int(want[1].split("=")[1]):
                errs.append(f"{name}: {r.get('targets')} targets, expected {want[1]}")
        elif isinstance(want[1], str) and want[1] not in r.get("ids", []):
            errs.append(f"{name}: {want[1]} not in {r.get('ids')}")
    return errs


def check(group: str, job: str, out: dict, exp: dict) -> list[str]:
    if group == "supply":
        return check_supply(out, exp)
    if group == "dep-review":
        r = json.loads(out.get("results") or "{}").get("dependency-review", {})
        return [] if r.get("status") == "ran" else [f"dependency-review status {r.get('status')!r} ({r.get('reason', '')})"]
    errs = []
    if group == "security":
        results = json.loads(out.get("results") or "{}")
        for name in exp.get("fire", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or not r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')}, expected a finding")
        for name in exp.get("clean", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')} {r.get('ids')}, expected ran with 0")
    if group == "secrets" and int(out.get("findings") or 0) < exp["min_findings"]:
        errs.append(f"findings {out.get('findings')}, expected >= {exp['min_findings']}")
    if group == "lint" and "failed" in exp:
        r = json.loads(out.get("results") or "{}").get(exp["failed"], {})
        if r.get("status") != "fail":
            errs.append(f"{exp['failed']}: status {r.get('status')!r}, expected fail")
    for key, want in exp.items():
        if key in ("fire", "clean", "min_findings", "failed"):
            continue
        if out.get(key, "") != want:
            errs.append(f"{key} {out.get(key)!r}, expected {want!r}")
    return errs


def main() -> int:
    group = sys.argv[1]
    needs = json.loads(os.environ["NEEDS"])
    failures = 0
    for job, exp in EXPECT[group].items():
        n = needs.get(job)
        if n is None:
            print(f"::error::{job}: not in needs")
            failures += 1
            continue
        errs = [f"job result {n['result']}"] if n["result"] != "success" else check(group, job, n.get("outputs", {}), exp)
        for e in errs:
            print(f"::error title={job}::{e}")
        print(f"{'FAIL' if errs else 'ok  '} {job}")
        failures += bool(errs)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
