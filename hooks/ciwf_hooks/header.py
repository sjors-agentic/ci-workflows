"""ciwf-header: managed workflows carry the managed-CI header, and no other workflow does.

A workflow is managed when `.config/ciwf/MANIFEST.json` lists it as synced or rendered. Line 1 must
equal HEADER byte for byte (design §17.3), and line 2 must name the manifest's version. A workflow
the manifest does not list must not start with HEADER: a bespoke file must not claim to be managed.
A repository without a manifest is not on the template: there is nothing to check a header against, so
every workflow passes.
"""

from __future__ import annotations

from pathlib import Path

from ciwf_hooks import manifest as mf

HEADER = "# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows."


def line2(version: str) -> str:
    return f"# ciwf: template {version} (copier update to regenerate)"


def _workflows(root: Path) -> list[Path]:
    wf = root / ".github" / "workflows"
    return sorted(p for p in wf.glob("*") if p.suffix in (".yml", ".yaml") and p.is_file()) if wf.is_dir() else []


def check(root: Path) -> list[str]:
    manifest = mf.load(root)
    if manifest is None:
        return []
    managed = manifest.managed()
    errors = []
    for path in _workflows(root):
        rel = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        first = lines[0] if lines else ""
        second = lines[1] if len(lines) > 1 else ""
        if rel in managed:
            if first != HEADER:
                errors.append(f"{rel}:1: a managed workflow must start with exactly: {HEADER}")
            want = line2(manifest.version)
            if second != want:
                errors.append(f"{rel}:2: line 2 must be exactly: {want}")
        elif first == HEADER:
            errors.append(
                f"{rel}:1: claims to be managed, but {mf.PATH} does not list it; remove the header or render it from the template"
            )
    return errors


def main(argv: list[str]) -> int:
    del argv  # always checks every workflow: a manifest change can flip any of them
    try:
        errors = check(Path.cwd())
    except mf.ManifestError as exc:
        errors = [str(exc)]
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0
