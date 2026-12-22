"""actions/changed-files: the final list, read from the files the tool wrote (actions/changed-files/README.md).

`python -m ciwf.changed_list` reads `all_changed_files.json` and `type_changed_files.json` from
`CIWF_OUTPUT_DIR` and writes `files`, `any-changed` and `count`.

The tool's `all_changed_files` holds added, copied, modified and renamed files. A path whose type changed,
such as a symlink replaced by a regular file, is a separate `type_changed_files` list. Both are files that
exist in the head, so the action lists their union. The lists come from files because a long list does not
fit in an environment variable.
"""

from __future__ import annotations

import json
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

LISTS = ("all_changed_files", "type_changed_files")


def merge(*lists: list[str]) -> list[str]:
    """The union of the lists, sorted, without duplicates."""
    return sorted(set().union(*lists))


def read_list(directory: Path, name: str) -> list[str]:
    path = directory / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise CiwfError(f"changed-files: the tool wrote no {path.name}: {err}") from err
    except ValueError as err:
        raise CiwfError(f"changed-files: {path.name} is not valid JSON: {err}") from err
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise CiwfError(f"changed-files: {path.name} is not a JSON array of strings")
    return data


def main() -> int:
    directory = Path(gha.env("CIWF_OUTPUT_DIR"))
    files = merge(*(read_list(directory, name) for name in LISTS))
    gha.write_outputs(
        {
            "files": json.dumps(files, ensure_ascii=False, separators=(",", ":")),
            "any-changed": "true" if files else "false",
            "count": str(len(files)),
        }
    )
    return 0


if __name__ == "__main__":
    gha.run_main(main)
