"""The cache report of lint.yml, security.yml and supply-chain.yml (docs/caching.md).

CIWF_PLAN holds the cache plan step's outputs as JSON. CIWF_CACHES maps each cache to
{"on": bool, "hit": the restore step's cache-hit output, "matched": its matched restore key}.
The `cache` output is {"enabled", "save", "pool", "caches": {name: hit|partial|miss|off}}:
hit is the exact key, partial a restore-keys match, miss nothing restored, off a skipped step.
"""

from __future__ import annotations

import json

from ciwf import gha


def status(entry: dict) -> str:
    if not entry.get("on"):
        return "off"
    if entry.get("hit") == "true":
        return "hit"
    return "partial" if entry.get("matched") else "miss"


def report(plan: dict, caches: dict[str, dict]) -> dict:
    return {
        "enabled": plan.get("enabled") == "true",
        "save": plan.get("save") == "true",
        "pool": plan.get("pool") == "true",
        "caches": {name: status(entry) for name, entry in caches.items()},
    }


def main() -> int:
    r = report(json.loads(gha.env("CIWF_PLAN", "{}") or "{}"), json.loads(gha.env("CIWF_CACHES", "{}")))
    gha.write_outputs({"cache": json.dumps(r, separators=(",", ":"))})
    lines = [f"### cache: save {str(r['save']).lower()}, pool {str(r['pool']).lower()}", "", "| Cache | Result |", "|---|---|"]
    lines += [f"| {name} | {s} |" for name, s in r["caches"].items()]
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    gha.run_main(main)
