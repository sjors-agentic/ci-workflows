"""actions/route and plan.yml's inline routing: the select-runner decision for many keys in one job.

`select-runner.yml` routes one class of jobs in a job of its own. That job costs a hosted queue turn for
a decision that is a pure function of the run context (ciwf.runner), so a job that already runs can make
it. `CIWF_ROUTES` is a JSON object, job key to class: `light`, `heavy`, `hosted` or `hosted-heavy`. Each `light` or
`heavy` key is routed exactly as a select-runner.yml call with the same `job-key` would route it in the
same run attempt (same bucket, same fixed split, same trust rules, same fallback). `hosted` and `hosted-heavy` always give
the fallback label of the light or the heavy class: a caller keeps one key off the pool that way.

Outputs:

- `routes`: JSON object, key to a JSON-encoded runs-on value. Decode it twice in a caller:
  `runs-on: ${{ fromJSON(fromJSON(needs.plan.outputs.routes || '{}')['tests-1'] || '"ubuntu-latest"') }}`.
  The inner value is the string a select-runner.yml `runs-on` output holds, so `fromJSON` yields the
  same label or label list as before.
- `reasons`: JSON object, key to why.
- `pooled`: JSON list of the keys that took the pool.

A merge group that would take the pool reads the merge queue once for all keys, with GH_TOKEN. The job
needs `contents: read` and `pull-requests: read` for that; with less, every pool key of the merge group
takes its fallback (the same fail-closed answer select-runner.yml gives).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from ciwf import gha, runner
from ciwf.gha import CiwfError

HOSTED = {"hosted": "light", "hosted-heavy": "heavy"}  # the class whose fallback label a hosted key takes
CLASSES = (*runner.CLASSES, *HOSTED)


def parse_routes(raw: str) -> dict[str, str]:
    """The route spec: a JSON object of non-empty key to class. Anything else is the caller's mistake."""
    try:
        spec = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise CiwfError(f"routes must be a JSON object of key to light, heavy, hosted or hosted-heavy: {exc}") from exc
    if not isinstance(spec, dict):
        raise CiwfError("routes must be a JSON object of key to light, heavy, hosted or hosted-heavy")
    for key, cls in spec.items():
        if not key.strip():
            raise CiwfError("a routes key must not be empty")
        if cls not in CLASSES:
            raise CiwfError(f"routes['{key}'] must be one of {', '.join(CLASSES)}, not {json.dumps(cls)}")
    return spec


def memoized(trust: Callable[[], tuple[bool, str]]) -> Callable[[], tuple[bool, str]]:
    """One merge-queue read per run, however many keys ask."""
    box: list[tuple[bool, str]] = []

    def once() -> tuple[bool, str]:
        if not box:
            box.append(trust())
        return box[0]

    return once


def route_all(
    ctx: runner.Context, spec: dict[str, str], trust: Callable[[], tuple[bool, str]] | None = None
) -> tuple[dict[str, runner.Decision], list[str]]:
    """(decision per key, share warnings). `trust` defaults to the real queue read, memoized."""
    once = memoized(trust or (lambda: runner.queue_trust(ctx)))
    out: dict[str, runner.Decision] = {}
    warnings: list[str] = []
    for key, cls in spec.items():
        if cls in HOSTED:
            out[key] = runner.hosted(ctx, HOSTED[cls], key)
            continue
        decision, warning = runner.decide(ctx, cls, key, trust=once)
        out[key] = decision
        if warning and warning not in warnings:
            warnings.append(warning)
    return out, warnings


def encode(decisions: dict[str, runner.Decision]) -> dict[str, Any]:
    return {
        "routes": {k: d.runs_on for k, d in decisions.items()},
        "reasons": {k: d.reason for k, d in decisions.items()},
        "pooled": [k for k, d in decisions.items() if d.pooled],
    }


def main() -> int:
    ctx = runner.Context.from_env()
    spec = parse_routes(os.environ.get("CIWF_ROUTES", ""))
    decisions, warnings = route_all(ctx, spec)
    for warning in warnings:
        gha.annotate("warning", f"route: {warning}")
    doc = encode(decisions)
    gha.write_outputs({name: json.dumps(value, separators=(",", ":")) for name, value in doc.items()})
    rows = [f"| {k} | {spec[k]} | `{d.runs_on}` | {d.reason} |" for k, d in decisions.items()]
    gha.write_summary("\n".join(["### route (best-effort)", "", "| Key | Class | runs-on | Why |", "|---|---|---|---|", *rows]))
    for k, d in decisions.items():
        print(f"{k}: {d.runs_on}: {d.reason}")
    if any(not d.pooled and d.route != "hosted" for d in decisions.values()):
        why = sorted({d.why for d in decisions.values() if not d.pooled and d.route != "hosted"})
        gha.annotate("notice", f"route: the fallback for some keys, because {'; '.join(why)}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
