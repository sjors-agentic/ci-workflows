"""Assertions for self-test-hygiene.yml: `python3 scripts/selftest_hygiene.py` with NEEDS=toJSON(needs).

Every case calls hygiene.yml with `mode: full` on a fixture under fixtures/hygiene/. The `results` output
says which checks ran and how many findings each had; `verdict` and `failed` say what the enforced
checks did.
"""

from __future__ import annotations

import json
import os

CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "lizard")
RATCHET_CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "complexity")
# The hygiene-* cases call hygiene.yml without `policy`, so they get the default, legacy: these are v3.5.2's
# expectations, unchanged, and prove a pin bump to v3.6 changes no result. The ratchet-* cases set `policy: ratchet`.
EXPECT = {
    # every check finds its planted problem; nothing is enforced, so the verdict is pass
    "hygiene-bad": {"verdict": "pass", "failed": "", "found": CHECKS},
    # everything enforced and dry-run: jscpd and lizard still never fail
    "hygiene-enforced": {"verdict": "fail", "failed": "shear,vulture,deptry,knip,deadcode", "found": CHECKS},
    "hygiene-clean": {"verdict": "pass", "failed": "", "found": ()},
    # the bad fixture with each tool's suppression, or a raised limit: the checks ran and found nothing
    "hygiene-control": {"verdict": "pass", "failed": "", "found": ()},
    # ratchet, everything enforced and dry-run: jscpd still never fails; complexity fails on the function the
    # fixture has no baseline entry for
    "ratchet-enforced": {
        "checks": RATCHET_CHECKS,
        "verdict": "fail",
        "failed": "shear,vulture,deptry,knip,deadcode,complexity",
        "found": RATCHET_CHECKS,
    },
    # ratchet on the control fixture: .ciwf/complexity-baseline.json allows the function, so complexity finds nothing
    "ratchet-control": {"checks": RATCHET_CHECKS, "verdict": "pass", "failed": "", "found": ()},
    # a workspace-root caller beside the .ci-workflows helper checkout, vulture over `.` enforced: v3.5.2 passed,
    # and the helper's code (130 lizard and 2 vulture findings when scanned) is not the caller's
    "hygiene-root": {"ran": ("vulture", "jscpd", "lizard"), "verdict": "pass", "failed": "", "found": ()},
}


def check(job: str, out: dict, want: dict) -> list[str]:
    problems = []
    results = json.loads(out.get("results") or "{}")
    checks = want.get("checks", CHECKS)
    if set(results) != set(checks):
        problems.append(f"results name {sorted(results)}, expected {sorted(checks)}")
    for name in want.get("ran", checks):
        r = results.get(name, {})
        if r.get("status") != "ran":
            problems.append(f"{name}: status {r.get('status')!r} ({r.get('reason')}), expected ran")
        elif (r.get("count", 0) > 0) != (name in want["found"]):
            problems.append(
                f"{name}: {r.get('count')} finding(s) {r.get('ids')}, expected {'some' if name in want['found'] else 'none'}"
            )
    for key in ("verdict", "failed"):
        if out.get(key, "") != want[key]:
            problems.append(f"{key} {out.get(key)!r}, expected {want[key]!r}")
    if out.get("mode") != "full":
        problems.append(f"mode {out.get('mode')!r}, expected 'full'")
    return problems


def main() -> int:
    needs = json.loads(os.environ["NEEDS"])
    failures = 0
    for job, want in EXPECT.items():
        n = needs.get(job)
        if n is None:
            problems = ["not in needs"]
        elif n["result"] != "success":
            problems = [f"job result {n['result']}"]
        else:
            problems = check(job, n.get("outputs", {}), want)
        for p in problems:
            print(f"::error title={job}::{p}")
        print(f"{'FAIL' if problems else 'ok  '} {job}")
        failures += bool(problems)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
