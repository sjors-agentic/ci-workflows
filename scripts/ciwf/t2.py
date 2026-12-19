"""Table T2: the release-owned fields of each component (design §6.8), and which components a
pair of commits affects (T8 part D).

The field list is derived from the default branch's release-please config and manifest, so it has
one source: the manifest entry, every `extra-files` entry of the component, and the release type's
own version file. A component may add entries with `release-owned` in the families file. A field
that exists at neither commit is equal; a file that fails to parse makes the result unresolved.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml

from ciwf import jsonpath
from ciwf.families import Component, Families
from ciwf.gha import CiwfError

Reader = Callable[[str, str], "bytes | None"]  # (path, sha) -> file bytes, None when absent

TYPE_FILES = {
    "rust": ("Cargo.toml", "toml", "$.package.version"),
    "python": ("pyproject.toml", "toml", "$.project.version"),
    "node": ("package.json", "json", "$.version"),
    "simple": ("version.txt", "text", ""),
}
DEFAULT_RELEASE_TYPE = "node"
_TOKEN = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?")


class Unresolved(Exception):
    """A release-owned field could not be read (V1)."""


@dataclass(frozen=True)
class Field:
    file: str
    type: str  # json, toml, yaml, generic, text, manifest
    path: str  # jsonpath, or the manifest key

    @property
    def label(self) -> str:
        return f"{self.file}:{self.path}" if self.path else self.file


def _join(base: str, rel: str) -> str:
    if rel.startswith("/"):
        return rel.lstrip("/")
    return rel if base in ("", ".") else f"{base.rstrip('/')}/{rel}"


def fields(fams: Families, comp: Component, config: dict[str, Any]) -> list[Field]:
    """The T2 fields of `comp`, from the default-branch release-please config."""
    out = [Field(fams.manifest_file, "manifest", comp.path)]
    own = (config.get("packages") or {}).get(comp.path)
    if own is None:
        raise CiwfError(f"{fams.config_file} has no package '{comp.path}' for component {comp.name}; set the component's path")
    # release-please applies the top-level options to every package; a package's own option
    # replaces the default, and the release type defaults to node.
    pkg = {k: v for k, v in config.items() if k != "packages"} | own
    rtype = pkg.get("release-type", DEFAULT_RELEASE_TYPE)
    if rtype in TYPE_FILES:
        name, ftype, path = TYPE_FILES[rtype]
        out.append(Field(_join(comp.path, name), ftype, path))
    for entry in pkg.get("extra-files", []) or []:
        if isinstance(entry, str):
            out.append(Field(_join(comp.path, entry), "generic", ""))
            continue
        etype = entry.get("type", "generic")
        if etype == "xml":
            raise CiwfError(
                f"{entry.get('path')}: xml extra-files are not supported by rc-gate; list the field under release-owned instead"
            )
        out.append(Field(_join(comp.path, entry["path"]), etype, entry.get("jsonpath", "")))
    for extra in comp.release_owned:
        out.append(Field(extra["file"], extra["type"], extra["path"]))
    return out


def _parse(f: Field, data: bytes) -> Any:
    text = data.decode("utf-8")
    if f.type in ("json", "manifest"):
        return json.loads(text)
    if f.type == "toml":
        return tomllib.loads(text)
    if f.type == "yaml":
        return yaml.safe_load(text)
    return text


def value(f: Field, data: bytes | None) -> Any:
    """The field's value in one file version; None when the file or the field is absent."""
    if data is None:
        return None
    try:
        doc = _parse(f, data)
    except (ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Unresolved(f"{f.file} does not parse: {exc}") from None
    if f.type == "manifest":
        return doc.get(f.path) if isinstance(doc, dict) else None
    if f.type == "text":
        return doc.strip() or None
    if f.type == "generic":
        return generic_tokens(doc) or None
    if f.type == "toml" and f.path == "$.package.version" and isinstance(doc, dict) and "package" not in doc:
        # A virtual workspace root carries the version in [workspace.package].
        return (doc.get("workspace") or {}).get("package", {}).get("version")
    found = jsonpath.values(doc, f.path)
    if not found:
        return None
    return found[0] if len(found) == 1 else found


def generic_tokens(text: str) -> list[str]:
    """The version tokens release-please's generic updater rewrites: on annotated lines, and in
    x-release-please-start-version ... x-release-please-end blocks."""
    tokens: list[str] = []
    block = False
    for line in text.splitlines():
        if "x-release-please-start-version" in line:
            block = True
            continue
        if "x-release-please-end" in line:
            block = False
            continue
        if block or "x-release-please-version" in line:
            tokens.extend(_TOKEN.findall(line))
    return tokens


def component_values(read: Reader, sha: str, fs: list[Field]) -> dict[str, Any]:
    cache: dict[str, bytes | None] = {}
    out = {}
    for f in fs:
        if f.file not in cache:
            cache[f.file] = read(f.file, sha)
        out[f.label] = value(f, cache[f.file])
    return out


def diff(read: Reader, before: str, after: str, fs: list[Field]) -> list[str]:
    """Labels of the fields whose values differ between two commits."""
    a = component_values(read, before, fs)
    b = component_values(read, after, fs)
    return [k for k in a if a[k] != b[k]]


def affected(read: Reader, fams: Families, config: dict[str, Any], before: str, after: str) -> dict[str, list[str]]:
    """Component name -> its differing fields, for every component the pair affects."""
    out = {}
    for comp in fams.components:
        changed = diff(read, before, after, fields(fams, comp, config))
        if changed:
            out[comp.name] = changed
    return out


def version_at(read: Reader, fams: Families, comp: Component, sha: str) -> str | None:
    """The component's manifest version at a commit."""
    data = read(fams.manifest_file, sha)
    v = value(Field(fams.manifest_file, "manifest", comp.path), data)
    return str(v) if v is not None else None
