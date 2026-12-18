"""Cargo workspace discovery shared by supply-chain (cargo-deny) and lint (fmt, clippy)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable


def cargo_workspaces(manifests: list[str], metadata: Callable[[str], dict], cwd: str) -> list[dict]:
    """Cargo.toml paths -> one entry per workspace root, found with `cargo metadata --no-deps`, not by
    directory ancestry: an independent nested project is its own workspace (review P2)."""
    seen: dict[str, dict] = {}
    for manifest in manifests:
        try:
            ws_root = metadata(manifest)["workspace_root"]
        except (KeyError, ValueError, subprocess.CalledProcessError) as exc:
            seen.setdefault(
                manifest, {"target": os.path.dirname(manifest) or ".", "error": f"cargo metadata failed for {manifest}: {exc}"}
            )
            continue
        rel = os.path.relpath(ws_root, cwd).replace(os.sep, "/")
        seen.setdefault(rel, {"target": rel, "locked": os.path.isfile(os.path.join(ws_root, "Cargo.lock"))})
    return list(seen.values())


def cargo_metadata(manifest: str) -> dict:
    out = subprocess.run(
        ["cargo", "metadata", "--no-deps", "--format-version", "1", "--manifest-path", manifest],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)
