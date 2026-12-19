"""Gate 9 for the fixture: reference docs generated from the published JSON Schema bundle.

The fixture's own generator, run by generate-command; a real project pins and fixture-tests its
own generator (toolchain-api, Required CI gates, gate 9).
"""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
bundle = json.loads((HERE / "generated" / "schema" / "runs.schema.json").read_text(encoding="utf-8"))
lines = ["# Runs schema reference", ""]
for name, model in sorted(bundle["$defs"].items()):
    lines += [f"## {name}", "", model.get("description", ""), ""]
    for prop, spec in sorted((model.get("properties") or {}).items()):
        req = " (required)" if prop in (model.get("required") or []) else ""
        lines.append(f"- `{prop}`{req}: {spec.get('description', '')}")
    lines.append("")
out = HERE / "generated" / "docs" / "runs.md"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
