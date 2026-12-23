"""Expand build.yml's `targets` input into a job matrix (design §2.2, "build.yml"; §6.5).

    python -P -m ciwf.build_matrix expand

Reads CIWF_KIND, CIWF_TARGETS, CIWF_RUNS_ON, CIWF_TIMEOUT and CIWF_POOL_TIMEOUT. Writes `matrix`
(a JSON object for `strategy.matrix`) and `legs` (the number of legs).
"""

from __future__ import annotations

import json
import sys

from ciwf import gha
from ciwf.gha import CiwfError

KINDS = ("rust", "python", "js")

# slopvac's triples (design §6.5). The name rust-5 stays so callers keep working; Intel macOS is no longer built.
PRESETS: dict[str, list[dict[str, str]]] = {
    "rust-5": [
        {"target": "aarch64-apple-darwin", "os": "macos-latest"},
        {"target": "x86_64-unknown-linux-gnu", "os": "ubuntu-latest"},
        {"target": "aarch64-unknown-linux-gnu", "os": "ubuntu-24.04-arm"},
        {"target": "x86_64-unknown-linux-musl", "os": "ubuntu-latest"},
    ]
}

# Python and JS build once, for every platform (design §6.5).
ANY = [{"target": "any", "os": "ubuntu-latest"}]


def check_kind(kind: str) -> str:
    if kind == "tauri":
        raise CiwfError(
            "kind tauri is not built by build.yml: a Tauri app builds in its own caller jobs with setup-ci, "
            "version-stamp and the sign-* actions (design §6.5 and §2.2, rev 3); use kind rust, python or js here"
        )
    if kind not in KINDS:
        raise CiwfError(f"kind must be one of {', '.join(KINDS)}, not '{kind}'")
    return kind


def parse_targets(kind: str, targets: str) -> list[dict[str, str]]:
    text = targets.strip()
    if not text:
        if kind == "rust":
            raise CiwfError('kind rust needs targets: a JSON list of {"target", "os"} or the preset rust-5')
        return [dict(t) for t in ANY]
    if text in PRESETS:
        if kind != "rust":
            raise CiwfError(f"preset {text} is for kind rust")
        return [dict(t) for t in PRESETS[text]]
    if not text.startswith("["):
        raise CiwfError(f"targets must be a JSON list or one of {', '.join(PRESETS)}, not '{text}'")
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"targets is not valid JSON: {exc}") from exc
    legs = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("target"), str) or not item["target"]:
            raise CiwfError(f'every targets entry needs a "target" string, got {json.dumps(item)}')
        legs.append({"target": item["target"], "os": str(item.get("os") or "ubuntu-latest")})
    if not legs:
        raise CiwfError("targets is an empty list; list at least one {target, os}")
    if len({leg["target"] for leg in legs}) != len(legs):
        raise CiwfError("targets lists the same target twice; artifact names must be unique")
    return legs


def is_pool(runs_on: str) -> bool:
    """A runs-on JSON value that names self-hosted labels runs on the pool."""
    try:
        value = json.loads(runs_on)
    except json.JSONDecodeError:
        value = runs_on
    labels = value if isinstance(value, list) else [value]
    if isinstance(value, dict):
        labels = list(value.get("labels", [])) if isinstance(value.get("labels"), list) else [value.get("labels", "")]
    return "self-hosted" in [str(x) for x in labels]


def expand(kind: str, targets: str, runs_on: str, timeout: int, pool_timeout: int) -> dict:
    """The matrix. `runs-on` is a JSON text for fromJSON(): the caller's runs-on for ubuntu-latest legs,
    the hosted image name otherwise. A pool leg gets the longer timeout, since it waits for a slot."""
    check_kind(kind)
    include = []
    for leg in parse_targets(kind, targets):
        label = runs_on if leg["os"] == "ubuntu-latest" else json.dumps(leg["os"])
        include.append({**leg, "runs-on": label, "timeout": pool_timeout if is_pool(label) else timeout})
    return {"include": include}


def expand_cmd() -> int:
    runs_on = gha.env("CIWF_RUNS_ON", '"ubuntu-latest"')
    try:
        timeout, pool_timeout = int(gha.env("CIWF_TIMEOUT", "60")), int(gha.env("CIWF_POOL_TIMEOUT", "75"))
    except ValueError as exc:
        raise CiwfError("timeout-minutes and pool-timeout-minutes must be whole numbers") from exc
    matrix = expand(gha.env("CIWF_KIND"), gha.env("CIWF_TARGETS"), runs_on, timeout, pool_timeout)
    gha.write_outputs({"matrix": json.dumps(matrix), "legs": str(len(matrix["include"]))})
    return 0


def main() -> int:
    if sys.argv[1:] != ["expand"]:
        raise CiwfError("usage: python -m ciwf.build_matrix expand")
    return expand_cmd()


if __name__ == "__main__":
    gha.run_main(main)
