"""`ciwf-hook <name> [args]`: the entry point of every hook in .pre-commit-hooks.yaml."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ciwf_hooks import attribution, close_keywords, drift, header
from ciwf_hooks import manifest as mf

HOOKS = {
    "header": header.main,
    "close-keywords": close_keywords.main,
    "no-ai-attribution": attribution.main,
    "presets-drift": drift.main,
}


def write_manifest(argv: list[str]) -> int:
    """Write .config/ciwf/MANIFEST.json for the files as they are now (for the template's render)."""
    p = argparse.ArgumentParser(prog="ciwf-hook manifest")
    p.add_argument("--version", required=True, help="ci-workflows version, for example v2.1.0")
    for mode in ("synced", "rendered", "local"):
        p.add_argument(f"--{mode}", nargs="*", default=[], metavar="PATH")
    p.add_argument("--verified", nargs="*", default=[], metavar="PATH=PRESET", help="for example Cargo.toml=rust/lints.toml")
    args = p.parse_args(argv)
    specs = [(m, path, "") for m in ("synced", "rendered", "local") for path in getattr(args, m)]
    for item in args.verified:
        path, sep, preset = item.partition("=")
        if not sep:
            p.error(f"--verified takes PATH=PRESET, got {item}")
        specs.append(("verified", path, preset))
    root = Path.cwd()
    if not mf.is_contained(root, mf.PATH.as_posix()):
        print(f"ciwf-hook manifest: {mf.PATH} resolves outside the repository", file=sys.stderr)
        return 1
    try:
        data = mf.build(root, args.version, specs)
    except (OSError, mf.ManifestError) as exc:
        print(f"ciwf-hook manifest: {exc}", file=sys.stderr)
        return 1
    (root / mf.PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / mf.PATH).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "manifest":
        return write_manifest(argv[1:])
    if not argv or argv[0] not in HOOKS:
        print(f"usage: ciwf-hook {{{','.join([*HOOKS, 'manifest'])}}} [args]", file=sys.stderr)
        return 2
    return HOOKS[argv[0]](argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
