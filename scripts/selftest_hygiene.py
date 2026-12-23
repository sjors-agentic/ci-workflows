"""Assertions for self-test-hygiene.yml: `python3 scripts/selftest_hygiene.py` with NEEDS=toJSON(needs).

Every case calls hygiene.yml with `mode: full` on a fixture under fixtures/hygiene/. The `results` output
says which checks ran and how many findings each had; `verdict` and `failed` say what the enforced
checks did.
"""

from __future__ import annotations

import json
import os

CHECKS = ("shear", "vulture", "deptry", "knip", "deadcode", "jscpd", "complexity")
EXPECT = {
    # every check finds its planted problem; nothing is enforced, so the verdict is pass
    "hygiene-bad": {"verdict": "pass", "failed": "", "found": CHECKS},
    # everything enforced and dry-run: jscpd still never fails; complexity fails on a function missing from the baseline
    "hygiene-enforced": {"verdict": "fail", "failed": "shear,vulture,deptry,knip,deadcode,complexity", "found": CHECKS},
    "hygiene-clean": {"verdict": "pass", "failed": "", "found": ()},
    # the bad fixture with each tool's suppression (complexity: the baseline allows the function), or jscpd's
    # raised limit: the checks ran and found nothing
    "hygiene-control": {"verdict": "pass", "failed": "", "found": ()},
}


def check(job: str, out: dict, want: dict) -> list[str]:
    problems = []
    results = json.loads(out.get("results") or "{}")
    for name in CHECKS:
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
