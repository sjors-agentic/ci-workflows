"""Write a release version into the checkout, in place and without a commit (actions/version-stamp, design §6.4).

Every writer is a minimal text edit: the file keeps its formatting, comments and key order. JSON,
TOML and YAML files are read into a small tree whose scalars know their character span in the
text. A JSONPath picks scalars, and only those spans are replaced. Each edit is checked by parsing
the result again with the standard parser and reading the value back.

    python -P -m ciwf.stamp stamp
"""

from __future__ import annotations

import glob as globlib
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError

# X.Y.Z or X.Y.Z-rc.N, no leading zeros (design §6.4).
_NUM = r"(0|[1-9][0-9]*)"
VERSION_RE = re.compile(rf"^{_NUM}\.{_NUM}\.{_NUM}(?:-rc\.{_NUM})?$")


def parse_version(version: str) -> tuple[str, str | None]:
    """'1.2.3-rc.4' -> ('1.2.3', '4'); '1.2.3' -> ('1.2.3', None). Anything else is refused."""
    m = VERSION_RE.match(version)
    if not m:
        raise CiwfError(
            f"version '{version}' is not X.Y.Z or X.Y.Z-rc.N (numbers without leading zeros); "
            "pass for example 1.2.3 or 1.2.3-rc.4"
        )
    return f"{m.group(1)}.{m.group(2)}.{m.group(3)}", m.group(4)


def pep440(version: str) -> str:
    core, rc = parse_version(version)
    return core if rc is None else f"{core}rc{rc}"


def npm_dist_tag(version: str) -> str:
    return "latest" if parse_version(version)[1] is None else "next"


# ---------------------------------------------------------------------------------------------
# A tree of the parsed document. Scalars from text carry the span of their source characters.


@dataclass
class Node:
    kind: str  # map, seq or scalar
    value: Any = None  # dict[str, Node], list[Node] or the scalar
    span: tuple[int, int] | None = None
    style: str = ""  # the quote character of a text scalar, "" when plain


def from_data(obj: Any) -> Node:
    """A tree with no spans, built from what a standard parser returned."""
    if isinstance(obj, dict):
        return Node("map", {str(k): from_data(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return Node("seq", [from_data(v) for v in obj])
    return Node("scalar", obj)


_WS = " \t\r\n"


def json_tree(text: str) -> Node:
    pos = 0

    def skip(i: int) -> int:
        while i < len(text) and text[i] in _WS:
            i += 1
        return i

    def string(i: int) -> tuple[str, int]:
        j = i + 1
        while j < len(text) and text[j] != '"':
            j += 2 if text[j] == "\\" else 1
        if j >= len(text):
            raise CiwfError("invalid JSON: unterminated string")
        return json.loads(text[i : j + 1]), j + 1

    def value(i: int) -> tuple[Node, int]:
        i = skip(i)
        if i >= len(text):
            raise CiwfError("invalid JSON: unexpected end")
        c = text[i]
        if c == "{":
            items: dict[str, Node] = {}
            i = skip(i + 1)
            if text[i : i + 1] == "}":
                return Node("map", items), i + 1
            while True:
                i = skip(i)
                if text[i : i + 1] != '"':
                    raise CiwfError("invalid JSON: expected a key")
                key, i = string(i)
                i = skip(i)
                if text[i : i + 1] != ":":
                    raise CiwfError("invalid JSON: expected ':'")
                items[key], i = value(i + 1)
                i = skip(i)
                if text[i : i + 1] == ",":
                    i += 1
                    continue
                if text[i : i + 1] == "}":
                    return Node("map", items), i + 1
                raise CiwfError("invalid JSON: expected ',' or '}'")
        if c == "[":
            seq: list[Node] = []
            i = skip(i + 1)
            if text[i : i + 1] == "]":
                return Node("seq", seq), i + 1
            while True:
                node, i = value(i)
                seq.append(node)
                i = skip(i)
                if text[i : i + 1] == ",":
                    i += 1
                    continue
                if text[i : i + 1] == "]":
                    return Node("seq", seq), i + 1
                raise CiwfError("invalid JSON: expected ',' or ']'")
        if c == '"':
            s, j = string(i)
            return Node("scalar", s, (i, j), '"'), j
        m = re.compile(r"[^,\]}\s]+").match(text, i)
        if not m:
            raise CiwfError("invalid JSON: unexpected character")
        return Node("scalar", json.loads(m.group()), (i, m.end())), m.end()

    root, pos = value(pos)
    if skip(pos) != len(text):
        raise CiwfError("invalid JSON: trailing characters")
    return root


def yaml_tree(text: str) -> Node:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - the runner's Python decides
        raise CiwfError("YAML extra files need PyYAML on the runner's Python; run `pip install pyyaml` first") from exc

    def conv(n) -> Node:
        if isinstance(n, yaml.MappingNode):
            return Node("map", {str(k.value): conv(v) for k, v in n.value if isinstance(k, yaml.ScalarNode)})
        if isinstance(n, yaml.SequenceNode):
            return Node("seq", [conv(v) for v in n.value])
        return Node("scalar", n.value, (n.start_mark.index, n.end_mark.index), n.style or "")

    try:
        root = yaml.compose(text)
    except yaml.YAMLError as exc:
        raise CiwfError(f"invalid YAML: {exc}") from exc
    if root is None:
        raise CiwfError("invalid YAML: the document is empty")
    return conv(root)


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def toml_tree(text: str) -> Node:
    """Tables, arrays of tables and key = value statements. Strings keep their span; numbers, arrays and
    inline tables are read with tomllib and have none (design §6.4: only string versions are written)."""
    root = Node("map", {})
    current = root
    pos = 0
    n = len(text)

    def skip_blank(i: int) -> int:
        while i < n:
            if text[i] in _WS:
                i += 1
            elif text[i] == "#":
                while i < n and text[i] != "\n":
                    i += 1
            else:
                break
        return i

    def key(i: int) -> tuple[list[str], int]:
        parts: list[str] = []
        while True:
            while i < n and text[i] in " \t":
                i += 1
            if text[i : i + 1] == '"':
                j = i + 1
                while j < n and text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                parts.append(json.loads(text[i : j + 1]))
                i = j + 1
            elif text[i : i + 1] == "'":
                j = text.index("'", i + 1)
                parts.append(text[i + 1 : j])
                i = j + 1
            else:
                m = _BARE_KEY.match(text, i)
                if not m:
                    raise CiwfError(f"invalid TOML near offset {i}")
                parts.append(m.group())
                i = m.end()
            while i < n and text[i] in " \t":
                i += 1
            if text[i : i + 1] == ".":
                i += 1
                continue
            return parts, i

    def descend(base: Node, parts: list[str]) -> Node:
        node = base
        for p in parts:
            nxt = node.value.setdefault(p, Node("map", {}))
            if nxt.kind == "seq":
                nxt = nxt.value[-1]
            node = nxt
        return node

    def scan_value(i: int) -> int:
        for q in ('"""', "'''"):
            if text.startswith(q, i):
                j = i + 3
                while True:
                    j = text.index(q, j)
                    if q == '"""' and text[j - 1] == "\\" and text[j - 2 : j] != "\\\\":
                        j += 1
                        continue
                    j += 3
                    while text[j : j + 1] == q[0]:
                        j += 1
                    return j
        if text[i] in "\"'":
            j = i + 1
            while j < n and text[j] != text[i]:
                j += 2 if text[i] == '"' and text[j] == "\\" else 1
            return j + 1
        depth = 0
        j = i
        while j < n:
            c = text[j]
            if c in "\"'":
                j = scan_value(j)
                continue
            if c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
            elif c == "#":
                if depth == 0:
                    break
                while j < n and text[j] != "\n":
                    j += 1
                continue
            elif c == "\n" and depth <= 0:
                break
            j += 1
        while text[j - 1] in " \t\r":
            j -= 1
        return j

    while True:
        pos = skip_blank(pos)
        if pos >= n:
            return root
        if text.startswith("[[", pos):
            parts, end = key(pos + 2)
            if text[end : end + 2] != "]]":
                raise CiwfError(f"invalid TOML table header near offset {pos}")
            parent = descend(root, parts[:-1])
            seq = parent.value.setdefault(parts[-1], Node("seq", []))
            current = Node("map", {})
            seq.value.append(current)
            pos = end + 2
        elif text[pos] == "[":
            parts, end = key(pos + 1)
            if text[end : end + 1] != "]":
                raise CiwfError(f"invalid TOML table header near offset {pos}")
            current = descend(root, parts)
            pos = end + 1
        else:
            parts, end = key(pos)
            while text[end : end + 1] in (" ", "\t"):
                end += 1
            if text[end : end + 1] != "=":
                raise CiwfError(f"invalid TOML: expected '=' near offset {end}")
            start = end + 1
            while text[start : start + 1] in (" ", "\t"):
                start += 1
            stop = scan_value(start)
            raw = text[start:stop]
            parsed = tomllib.loads("v = " + raw)["v"]
            table = descend(current, parts[:-1])
            if isinstance(parsed, str):
                table.value[parts[-1]] = Node("scalar", parsed, (start, stop), raw[0])
            else:
                table.value[parts[-1]] = from_data(parsed)
            pos = stop


# ---------------------------------------------------------------------------------------------
# The JSONPath subset of release-please extra-files: $.a.b, $['a'], $.a[0] and $.a[?(@.k=='v')].


Step = tuple  # ('key', name) | ('idx', n) | ('filter', [keys], value) | ('all',)

_FILTER = re.compile(r"\[\?\(@((?:\.[^.=\s)]+)+)\s*==\s*(?:'([^']*)'|\"([^\"]*)\")\)\]")


def parse_path(path: str) -> list[Step]:
    if not path.startswith("$"):
        raise CiwfError(f"jsonpath '{path}' must start with $")
    steps: list[Step] = []
    i = 1
    while i < len(path):
        if path[i] == ".":
            m = re.compile(r"\.([^.\[\s]+)").match(path, i)
            if not m:
                raise CiwfError(f"jsonpath '{path}': expected a name after '.' at {i}")
            steps.append(("all",) if m.group(1) == "*" else ("key", m.group(1)))
            i = m.end()
        elif m := _FILTER.match(path, i):
            steps.append(("filter", m.group(1).lstrip(".").split("."), m.group(2) if m.group(2) is not None else m.group(3)))
            i = m.end()
        elif m := re.compile(r"\[(\d+)\]").match(path, i):
            steps.append(("idx", int(m.group(1))))
            i = m.end()
        elif m := re.compile(r"\[(?:'([^']*)'|\"([^\"]*)\")\]").match(path, i):
            steps.append(("key", m.group(1) if m.group(1) is not None else m.group(2)))
            i = m.end()
        elif path.startswith("[*]", i):
            steps.append(("all",))
            i += 3
        else:
            raise CiwfError(
                f"jsonpath '{path}': unsupported syntax at {i}; supported: $.a.b, $['a'], $.a[0], $.a[?(@.name=='x')].version"
            )
    return steps


def _get(node: Node, keys: list[str]) -> Node | None:
    for k in keys:
        if node.kind != "map" or k not in node.value:
            return None
        node = node.value[k]
    return node


def select(root: Node, steps: list[Step]) -> list[Node]:
    found = [root]
    for step in steps:
        nxt: list[Node] = []
        for node in found:
            if (
                step[0] == "key"
                and node.kind == "map"
                and step[1] in node.value
                or step[0] == "idx"
                and node.kind == "seq"
                and step[1] < len(node.value)
            ):
                nxt.append(node.value[step[1]])
            elif step[0] == "all" and node.kind in ("map", "seq"):
                nxt.extend(node.value.values() if node.kind == "map" else node.value)
            elif step[0] == "filter" and node.kind == "seq":
                for item in node.value:
                    hit = _get(item, step[1])
                    if hit is not None and hit.kind == "scalar" and str(hit.value) == step[2]:
                        nxt.append(item)
        found = nxt
    return found


# ---------------------------------------------------------------------------------------------
# In-place edits.

FORMATS = {".json": "json", ".toml": "toml", ".yaml": "yaml", ".yml": "yaml"}


def tree_of(text: str, fmt: str) -> Node:
    return {"json": json_tree, "toml": toml_tree, "yaml": yaml_tree}[fmt](text)


def data_tree(text: str, fmt: str) -> Node:
    """The same document through the standard parser, for the read-back check."""
    try:
        if fmt == "json":
            return from_data(json.loads(text))
        if fmt == "toml":
            return from_data(tomllib.loads(text))
        import yaml

        return from_data(yaml.safe_load(text))
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise CiwfError(f"the edit produced an invalid {fmt} file: {exc}") from exc


def render_scalar(fmt: str, old: Node, new: str) -> str:
    if fmt == "json":
        return json.dumps(new)
    if fmt == "toml":
        return f"'{new}'" if old.style == "'" else f'"{new}"'
    if old.style in ("'", '"'):
        return f"{old.style}{new}{old.style}"
    if old.style in ("|", ">"):
        raise CiwfError("a block scalar cannot be stamped; point the jsonpath at a plain or quoted value")
    return new if isinstance(old.value, str) else f'"{new}"'


def edit_values(text: str, fmt: str, steps: list[Step], new: str) -> tuple[str, int]:
    """Replace every scalar the path selects. Returns the new text and how many scalars matched."""
    hits = [n for n in select(tree_of(text, fmt), steps) if n.kind == "scalar"]
    if not hits:
        return text, 0
    if any(h.span is None for h in hits):
        raise CiwfError("the jsonpath selects a value this writer cannot edit in place (an array or inline table member)")
    out = text
    for h in sorted(hits, key=lambda h: h.span[0], reverse=True):  # type: ignore[index]
        a, b = h.span  # type: ignore[misc]
        out = out[:a] + render_scalar(fmt, h, new) + out[b:]
    back = [n.value for n in select(data_tree(out, fmt), steps) if n.kind == "scalar"]
    if len(back) != len(hits) or any(v != new for v in back):
        raise CiwfError(f"read-back after the edit does not hold {new}; the file is unchanged")
    return out, len(hits)


def lock_versions(text: str, names: set[str], new: str) -> tuple[str, int]:
    """Cargo.lock: set the version of each [[package]] in names that has no source (a local crate)."""
    seq = toml_tree(text).value.get("package")
    spans = []
    for item in seq.value if seq else []:
        v = item.value
        if "source" not in v and v.get("name") and v["name"].value in names and "version" in v and v["version"].span:
            spans.append(v["version"])
    out = text
    for node in sorted(spans, key=lambda s: s.span[0], reverse=True):  # type: ignore[index]
        a, b = node.span  # type: ignore[misc]
        out = out[:a] + render_scalar("toml", node, new) + out[b:]
    back = [
        i.value["version"].value
        for i in (toml_tree(out).value["package"].value if spans else [])
        if "source" not in i.value and i.value["name"].value in names
    ]
    if any(v != new for v in back):
        raise CiwfError(f"read-back of Cargo.lock does not hold {new}; the file is unchanged")
    tomllib.loads(out)
    return out, len(spans)


# ---------------------------------------------------------------------------------------------
# The built-in file set.


@dataclass
class Stamper:
    root: Path
    version: str
    pep: str
    pep_mode: str = "auto"
    changed: list[str] = field(default_factory=list)

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def apply(self, rel: str, steps: list[Step], value: str | None = None, required: bool = False) -> int:
        path = self.root / rel
        if not path.is_file():
            if required:
                raise CiwfError(f"extra file '{rel}' does not exist under the working directory; fix the path in `extra`")
            return 0
        fmt = FORMATS.get(path.suffix.lower())
        if fmt is None:
            raise CiwfError(f"extra file '{rel}' is not .json, .toml, .yaml or .yml; use stamp-command for other formats")
        text = path.read_bytes().decode("utf-8")
        new_text, count = edit_values(text, fmt, steps, value or self.version)
        if required and count == 0:
            raise CiwfError(f"extra entry '{rel}' matched nothing; check the jsonpath against the file")
        self._write(rel, text, new_text)
        return count

    def _write(self, rel: str, old: str, new: str) -> None:
        if new != old:
            (self.root / rel).write_bytes(new.encode("utf-8"))
        if rel not in self.changed and new != old:
            self.changed.append(rel)

    def cargo(self) -> None:
        manifest = self.root / "Cargo.toml"
        if not manifest.is_file():
            return
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        ws = data.get("workspace", {})
        names: set[str] = set()
        if "version" in ws.get("package", {}):
            self.apply("Cargo.toml", parse_path("$.workspace.package.version"))
        pkg = data.get("package", {})
        if isinstance(pkg.get("version"), str):
            self.apply("Cargo.toml", parse_path("$.package.version"))
        if pkg.get("name") and "version" in pkg:
            names.add(pkg["name"])
        excluded = {os.path.normpath(p) for p in ws.get("exclude", [])}
        for pattern in ws.get("members", []):
            for found in sorted(globlib.glob(str(self.root / pattern), recursive=True)):
                member = Path(found)
                rel_dir = os.path.normpath(member.relative_to(self.root))
                if rel_dir in excluded or not (member / "Cargo.toml").is_file():
                    continue
                mdata = tomllib.loads((member / "Cargo.toml").read_text(encoding="utf-8"))
                mpkg = mdata.get("package", {})
                version = mpkg.get("version")
                if isinstance(version, str):
                    self.apply(self.rel(member / "Cargo.toml"), parse_path("$.package.version"))
                if isinstance(version, str) or (isinstance(version, dict) and version.get("workspace") is True):
                    names.add(mpkg["name"])
        lock = self.root / "Cargo.lock"
        if lock.is_file() and names:
            text = lock.read_bytes().decode("utf-8")
            new_text, _ = lock_versions(text, names, self.version)
            self._write("Cargo.lock", text, new_text)

    def pyproject(self) -> None:
        path = self.root / "pyproject.toml"
        if not path.is_file():
            return
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
        if "version" in project and "version" not in project.get("dynamic", []):
            self.apply("pyproject.toml", parse_path("$.project.version"), self.pep if self.pep_mode == "auto" else self.version)

    def json_files(self) -> None:
        self.apply("package.json", parse_path("$.version")) if (self.root / "package.json").is_file() else None
        for rel in ("tauri.conf.json", "src-tauri/tauri.conf.json"):
            path = self.root / rel
            if not path.is_file():
                continue
            top = json.loads(path.read_text(encoding="utf-8"))
            if "version" in top:
                self.apply(rel, parse_path("$.version"))
            elif "version" in top.get("package", {}):  # Tauri v1
                self.apply(rel, parse_path("$.package.version"))

    def auto(self) -> None:
        self.cargo()
        self.pyproject()
        self.json_files()


def parse_extra(extra: str) -> list[tuple[str, str]]:
    """Lines of '<file>:<jsonpath>' -> [(file, jsonpath)]. Blank lines and # comments are skipped."""
    entries = []
    for line in extra.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        idx = line.find(":$")
        if idx <= 0:
            raise CiwfError(f"extra entry '{line}' must look like <file>:<jsonpath>, for example package.json:$.version")
        entries.append((line[:idx].strip(), line[idx + 1 :].strip()))
    return entries


def changed_in_git(root: Path) -> set[str]:
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=no", "--", "."],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return set()
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True, check=False
    ).stdout.strip()
    base = os.path.relpath(root, top) if top else "."
    files = set()
    for entry in out.split("\0"):
        if len(entry) > 3:
            p = entry[3:]
            files.add(p if base == "." else os.path.relpath(p, base).replace(os.sep, "/"))
    return files


def stamp() -> int:
    version = gha.env("CIWF_VERSION")
    parse_version(version)
    pep = pep440(version)
    files_mode = gha.env("CIWF_FILES", "auto")
    pep_mode = gha.env("CIWF_PEP440_MODE", "auto")
    command = os.environ.get("CIWF_STAMP_COMMAND", "").strip()
    if files_mode not in ("auto", "none"):
        raise CiwfError(f"files must be auto or none, not '{files_mode}'")
    if pep_mode not in ("auto", "off"):
        raise CiwfError(f"pep440 must be auto or off, not '{pep_mode}'")
    root = Path(gha.env("CIWF_WORKDIR", ".")).resolve()
    if not root.is_dir():
        raise CiwfError(f"working-directory '{root}' does not exist")
    extra = parse_extra(os.environ.get("CIWF_EXTRA", ""))
    changed: list[str]
    if command:
        if extra:
            gha.annotate("warning", "stamp-command is set, so `extra` is not applied; the command owns every file")
        before = changed_in_git(root)
        env = {**os.environ, "CIWF_VERSION": version, "CIWF_PEP440": pep}
        rc = subprocess.run(["bash", "-c", command], cwd=root, env=env, check=False).returncode
        if rc != 0:
            raise CiwfError(f"stamp-command exited {rc}; fix the command (it receives CIWF_VERSION and CIWF_PEP440)")
        changed = sorted(changed_in_git(root) | before)
    else:
        s = Stamper(root, version, pep, pep_mode)
        if files_mode == "auto":
            s.auto()
        for rel, path in extra:
            s.apply(rel, parse_path(path), required=True)
        changed = s.changed
        if not changed:
            gha.annotate("notice", "version-stamp changed no file (every file already holds this version, or none was found)")
    for f in changed:
        print(f"stamped {f}")
    gha.write_outputs({"version": version, "pep440": pep, "npm-dist-tag": npm_dist_tag(version), "files": json.dumps(changed)})
    return 0


COMMANDS = {"stamp": stamp}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.stamp {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
