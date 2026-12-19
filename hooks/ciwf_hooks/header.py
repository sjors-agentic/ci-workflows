"""ciwf-header: managed workflows carry the managed-CI header, and no other workflow does.

A workflow is managed when `.config/ciwf/MANIFEST.json` lists it as synced or rendered. Line 1 must
equal HEADER byte for byte (design §17.3) and line 2 must name the template version. A workflow the
manifest does not list must not start with HEADER: a bespoke file must not claim to be managed.
"""

from __future__ import annotations

import re
from pathlib import Path

from ciwf_hooks import manifest as mf

HEADER = "# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in srobroek/ci-workflows."
LINE2 = re.compile(r"^# ciwf: template v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)? \(copier update to regenerate\)$")


def _workflows(root: Path) -> list[Path]:
    wf = root / ".github" / "workflows"
    return sorted(p for p in wf.glob("*") if p.suffix in (".yml", ".yaml") and p.is_file()) if wf.is_dir() else []


def check(root: Path) -> list[str]:
    manifest = mf.load(root)
    managed = manifest.managed() if manifest else set()
    errors = []
    for path in _workflows(root):
        rel = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        first = lines[0] if lines else ""
        second = lines[1] if len(lines) > 1 else ""
        if rel in managed:
            if first != HEADER:
                errors.append(f"{rel}:1: a managed workflow must start with exactly: {HEADER}")
            if not LINE2.match(second):
                errors.append(f"{rel}:2: line 2 must be '# ciwf: template vX.Y.Z (copier update to regenerate)'")
        elif first == HEADER or first.startswith("# Managed CI"):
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
