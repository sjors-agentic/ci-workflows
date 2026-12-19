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


# Every auditor supply-chain reports, in its results output (ciwf.supply_plan.AUDITORS).
SUPPLY_AUDITORS = ("osv-scanner", "dependency-review", "cargo-deny", "pip-audit", "govulncheck", "bundler-audit", "zizmor")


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
        "supply-actions-vulnerable": supply("fail", ["actions"], zizmor=("ran", "zizmor/dangerous-triggers")),
        "supply-actions-clean": supply("pass", ["actions"], zizmor=("ran", 0)),
        "supply-actions-online-vulnerable": supply("fail", ["actions"], zizmor=("ran", "zizmor/dangerous-triggers")),
        "supply-actions-online-clean": supply("pass", ["actions"], zizmor=("ran", 0)),
        "supply-exclude": supply("fail", [], **{"osv-scanner": ("ran", ID["rust"]), "cargo-deny": ("skipped",)}),
    },
    "dep-review": {"supply-dep-review": {"dependency_review_ran": True}},
    "merge-group": {"supply-merge-group-live": {"merge_group_planned": True}},
    "security": {
        "security-vulnerable": {"verdict": "fail", "fire": ["actionlint", "pins", "trivy", "checkov"]},
        "security-clean": {"verdict": "pass", "clean": ["actionlint", "pins", "trivy", "checkov"]},
        # Every switch off on the vulnerable fixture: nothing runs, so nothing fails.
        "security-switches-off": {"verdict": "empty", "off": ["actionlint", "pins", "trivy", "checkov"]},
    },
    # A report-only check that ran makes the verdict pass, never fail.
    "scorecard": {"security-scorecard": {"verdict": "pass"}},
    "secrets": {
        "secrets": {"verdict": "fail", "min_findings": 1},
        "secrets-clean": {"verdict": "pass", "findings": "0"},
    },
    "lint": {
        "lint-rust-bad": {"verdict": "fail", "failed": "cargo-fmt"},
        "lint-rust-clean": {"verdict": "pass"},
        "lint-python-bad": {"verdict": "fail", "failed": "ruff-check"},
        "lint-python-clean": {"verdict": "pass"},
        "lint-ts-bad": {"verdict": "fail", "failed": ["biome", "tsc"]},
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
    "runner": {
        "runner-light": {"runs-on": '"ubuntu-latest"', "self-hosted": "false", "fallback": "ubuntu-latest"},
        # Filled in by runner_expectations(): depends on the owner type and the run number.
        "runner-heavy-blacksmith": {},
        "runner-override": {"runs-on": '"ubuntu-24.04"', "self-hosted": "false", "fallback": "ubuntu-24.04"},
    },
    "pr-title": {"pr-title-accepted": {"verdict": "pass"}, "pr-title-rejected": {"verdict": "fail"}},
    "docs": {"docs": {"published": ""}},
    # cache-*-cold and cache-*-warm run the same call twice; warm needs cold. Only merge_group and
    # schedule save here (self-test has no push), so a hit is required on those events only.
    "cache": {
        "cache-off": {"verdict": "pass", "cache": {"enabled": False, "on": []}},
        "cache-lint-cold": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "js", "go", "rust"]}},
        "cache-lint-warm": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "js", "go", "rust"], "warm": True}},
        "cache-supply-cold": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "go", "cargo", "cargo-deny-db"]}},
        "cache-supply-warm": {
            "verdict": "pass",
            "cache": {"enabled": True, "on": ["uv", "go", "cargo", "cargo-deny-db"], "warm": True},
        },
    },
    "smoke": {
        "release-please-github-token": {"committer-name": "", "committer-email": ""},
        "release-please-app": {
            "committer-name": "github-actions[bot]",
            "committer-email": "41898282+github-actions[bot]@users.noreply.github.com",
        },
        "smoke-pages-deploy": {},
    },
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


def check_merge_group(out: dict) -> list[str]:
    # The live merge queue run: the base commit was found, and nothing errored.
    errs = []
    if out.get("mode-reason") == "merge_group base commit not found":
        errs.append("merge_group.base_sha was not in the checkout")
    results = json.loads(out.get("results") or "{}")
    mode, verdict = out.get("mode"), out.get("verdict")
    if mode == "no-op":
        if verdict != "skipped":
            errs.append(f"no-op run has verdict {verdict!r}, expected 'skipped'")
        if sorted(results) != sorted(SUPPLY_AUDITORS):
            errs.append(f"no-op results cover {sorted(results)}, expected every auditor")
        ran = [n for n, r in results.items() if r.get("status") != "skipped"]
        if ran:
            errs.append(f"no-op run did not skip {ran}")
    elif mode in ("diff", "full"):
        # The fixture is the clean Rust twin, and every audited file under it is a Cargo file. A
        # diff therefore changed Cargo.toml or Cargo.lock, and a full scan changed a workflow:
        # both run osv-scanner and cargo-deny, and both pass.
        if verdict != "pass":
            errs.append(f"{mode} run on the clean fixture has verdict {verdict!r}, expected 'pass'")
        for name in ("osv-scanner", "cargo-deny"):
            if results.get(name, {}).get("status") != "ran":
                errs.append(f"{name} status {results.get(name, {}).get('status')!r}, expected 'ran'")
    else:
        errs.append(f"mode {mode!r}, expected diff, full or no-op")
    return errs


# Keyed on the UTC day: a warm run just after midnight restores yesterday's entry.
DAILY = ("cargo-deny-db", "ruby-advisory-db")


def check_cache(out: dict, exp: dict, event: str) -> list[str]:
    """exp: enabled, the caches that must be on, and warm (a second run that must hit)."""
    try:
        c = json.loads(out.get("cache") or "")
    except json.JSONDecodeError:
        return [f"cache output {out.get('cache')!r} is not JSON"]
    trusted = event in ("merge_group", "schedule")
    errs = []
    if c.get("enabled") is not exp["enabled"]:
        errs.append(f"cache enabled {c.get('enabled')!r}, expected {exp['enabled']}")
    if c.get("save") is not (trusted and exp["enabled"]):
        errs.append(f"cache save {c.get('save')!r} on {event}, expected {trusted and exp['enabled']}")
    caches = c.get("caches", {})
    for name, status in caches.items():
        want = {"hit", "partial"} if name in DAILY else {"hit"}
        if name not in exp["on"]:
            if exp["enabled"] is False and status != "off":
                errs.append(f"cache {name}: {status}, expected off")
        elif status == "off":
            errs.append(f"cache {name}: off, expected a restore")
        elif exp.get("warm") and trusted and status not in want:
            errs.append(f"cache {name}: {status} on the second {event} run, expected {' or '.join(sorted(want))}")
    errs += [f"cache {name}: missing from the report" for name in exp["on"] if name not in caches]
    return errs


def check(group: str, job: str, out: dict, exp: dict) -> list[str]:
    if group == "cache":
        print(f"{job}: cache {out.get('cache')}")
        errs = check_cache(out, exp["cache"], os.environ.get("EVENT", ""))
        return errs + (
            [] if out.get("verdict") == exp["verdict"] else [f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}"]
        )
    if group == "supply":
        return check_supply(out, exp)
    if group == "dep-review":
        r = json.loads(out.get("results") or "{}").get("dependency-review", {})
        return [] if r.get("status") == "ran" else [f"dependency-review status {r.get('status')!r} ({r.get('reason', '')})"]
    if group == "scorecard":
        r = json.loads(out.get("results") or "{}").get("scorecard", {})
        errs = []
        if r.get("status") != "ran" or not r.get("report_only"):
            errs.append(f"scorecard: status {r.get('status')!r} ({r.get('reason')}), expected a report-only run")
        if out.get("verdict") != exp["verdict"]:
            errs.append(f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}")
        return errs
    if group == "merge-group":
        return check_merge_group(out)
    errs = []
    if group == "security":
        results = json.loads(out.get("results") or "{}")
        for name in exp.get("fire", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or not r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')}, expected a finding")
        for name in exp.get("off", []):
            r = results.get(name, {})
            if (r.get("status"), r.get("reason")) != ("skipped", f"{name}: false"):
                errs.append(f"{name}: status {r.get('status')!r} ({r.get('reason')}), expected skipped by its switch")
        for name in exp.get("clean", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')} {r.get('ids')}, expected ran with 0")
    if group == "secrets" and "min_findings" in exp and int(out.get("findings") or 0) < exp["min_findings"]:
        errs.append(f"findings {out.get('findings')}, expected >= {exp['min_findings']}")
    if group == "lint" and "failed" in exp:
        results = json.loads(out.get("results") or "{}")
        for name in [exp["failed"]] if isinstance(exp["failed"], str) else exp["failed"]:
            r = results.get(name, {})
            if r.get("status") != "fail":
                errs.append(f"{name}: status {r.get('status')!r}, expected fail")
    for key, want in exp.items():
        if key in ("fire", "clean", "off", "min_findings", "failed"):
            continue
        if out.get(key, "") != want:
            errs.append(f"{key} {out.get(key)!r}, expected {want!r}")
    return errs


def runner_expectations() -> None:
    """blacksmith: 'true' picks Blacksmith only for an organization owner on an odd run number."""
    org = os.environ.get("OWNER_TYPE") == "Organization"
    odd = int(os.environ.get("RUN_NUMBER") or "0") % 2 == 1
    label = "blacksmith-4vcpu-ubuntu-2404" if org and odd else "ubuntu-latest"
    EXPECT["runner"]["runner-heavy-blacksmith"] = {"runs-on": json.dumps(label), "self-hosted": "false", "fallback": label}


def main() -> int:
    group = sys.argv[1]
    needs = json.loads(os.environ["NEEDS"])
    if group == "runner":
        runner_expectations()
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
