"""The JSONPath subset that release-please `extra-files` entries use.

Supported: `$`, `.name`, `['name']`, `[n]`, `[*]` and one-level filters `[?(@.a.b == 'x')]`.
`find` returns (container, key) locations so a writer can replace the value in place.
"""

from __future__ import annotations

import re
from typing import Any

from ciwf.gha import CiwfError

_TOKEN = re.compile(
    r"""\.(?P<name>[A-Za-z_][\w-]*)
      | \[\s*(?P<index>-?\d+)\s*\]
      | \[\s*'(?P<sq>[^']*)'\s*\]
      | \[\s*"(?P<dq>[^"]*)"\s*\]
      | \[\s*\*\s*\]
        (?P<star>)
      | \[\?\(\s*@(?P<fpath>(?:\.[A-Za-z_][\w-]*)+)\s*==\s*(?:'(?P<fsq>[^']*)'|"(?P<fdq>[^"]*)")\s*\)\]
    """,
    re.VERBOSE,
)


def parse(path: str) -> list[tuple[str, Any]]:
    path = path.strip()
    if not path.startswith("$"):
        raise CiwfError(f"jsonpath {path} must start with $")
    steps: list[tuple[str, Any]] = []
    pos = 1
    while pos < len(path):
        m = _TOKEN.match(path, pos)
        if not m:
            raise CiwfError(
                f"jsonpath {path}: unsupported syntax at '{path[pos:]}' (supported: .name, [n], ['name'], [*], [?(@.a=='x')])"
            )
        if m["name"] is not None:
            steps.append(("key", m["name"]))
        elif m["index"] is not None:
            steps.append(("index", int(m["index"])))
        elif m["sq"] is not None or m["dq"] is not None:
            steps.append(("key", m["sq"] if m["sq"] is not None else m["dq"]))
        elif m["star"] is not None:
            steps.append(("star", None))
        else:
            value = m["fsq"] if m["fsq"] is not None else m["fdq"]
            steps.append(("filter", (m["fpath"].strip(".").split("."), value)))
        pos = m.end()
    return steps


def _field(obj: Any, keys: list[str]) -> Any:
    for k in keys:
        if not isinstance(obj, dict) or k not in obj:
            return None
        obj = obj[k]
    return obj


def find(doc: Any, path: str) -> list[tuple[Any, Any]]:
    """Every (container, key) the path selects. The last step must be a key or an index."""
    steps = parse(path)
    if not steps:
        raise CiwfError(f"jsonpath {path} selects the whole document; name a field")
    current: list[Any] = [doc]
    for i, (kind, arg) in enumerate(steps):
        last = i == len(steps) - 1
        nxt: list[Any] = []
        locs: list[tuple[Any, Any]] = []
        for node in current:
            if (
                kind == "key"
                and isinstance(node, dict)
                and arg in node
                or kind == "index"
                and isinstance(node, list)
                and -len(node) <= arg < len(node)
            ):
                locs.append((node, arg))
            elif kind == "star":
                items = list(node.values()) if isinstance(node, dict) else node if isinstance(node, list) else []
                nxt.extend(items)
            elif kind == "filter":
                keys, value = arg
                items = node if isinstance(node, list) else list(node.values()) if isinstance(node, dict) else []
                nxt.extend(x for x in items if str(_field(x, keys)) == value)
        if kind in ("key", "index"):
            if last:
                return locs
            nxt = [c[k] for c, k in locs]
        elif last:
            raise CiwfError(f"jsonpath {path} must end in a field name or an index")
        current = nxt
    return []


def values(doc: Any, path: str) -> list[Any]:
    return [c[k] for c, k in find(doc, path)]
