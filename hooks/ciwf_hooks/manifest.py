"""`.config/ciwf/MANIFEST.json`: what the template wrote into a repository, and how to check it.

Format (docs/presets/README.md#manifest):

    {
      "ciwf": "v2.1.0",
      "files": [
        {"path": ".editorconfig", "mode": "synced", "sha256": "<hex>"},
        {"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "<hex>"},
        {"path": "Cargo.toml", "mode": "verified", "preset": "rust/lints.toml"},
        {"path": "rustfmt.toml", "mode": "local"}
      ]
    }

- synced and rendered with `sha256`: the file must be byte-identical;
- rendered with `shape`: a workflow whose `with:` inputs (of a job or a step) are parameters; everything else must match;
- verified: the repository owns the file, and it must hold every key of the named preset;
- local: the repository owns the file; nothing is checked.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import yaml

PATH = Path(".config/ciwf/MANIFEST.json")
MODES = ("synced", "rendered", "verified", "local")


class ManifestError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    path: str
    mode: str
    sha256: str = ""
    shape: str = ""
    preset: str = ""
    override: str = ""


@dataclass(frozen=True)
class Manifest:
    version: str
    entries: tuple[Entry, ...]

    def managed(self) -> set[str]:
        return {e.path for e in self.entries if e.mode in ("synced", "rendered")}


def load(root: Path) -> Manifest | None:
    path = root / PATH
    if not path.is_file() and not path.is_symlink():
        return None
    if not is_contained(root, PATH.as_posix()):
        raise ManifestError(f"{PATH} resolves outside the repository")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{PATH} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or not isinstance(data.get("ciwf"), str):
        raise ManifestError(f'{PATH} needs a "ciwf" version string and a "files" list')
    entries = []
    for i, raw in enumerate(data["files"]):
        if not isinstance(raw, dict) or not isinstance(raw.get("path"), str) or raw.get("mode") not in MODES:
            raise ManifestError(f"{PATH} files[{i}] needs a path and a mode ({', '.join(MODES)})")
        known = {k: raw[k] for k in ("sha256", "shape", "preset", "override") if isinstance(raw.get(k), str)}
        entry = Entry(path=raw["path"], mode=raw["mode"], **known)
        if not is_contained(root, entry.path):
            raise ManifestError(f"{PATH} files[{i}]: {entry.path!r} is not a path inside the repository")
        if entry.mode in ("synced", "rendered") and not (entry.sha256 or entry.shape):
            raise ManifestError(f"{PATH} {entry.path}: a {entry.mode} file needs sha256 or shape")
        if entry.mode == "synced" and entry.shape:
            raise ManifestError(f"{PATH} {entry.path}: only a rendered workflow may use shape")
        if entry.mode == "verified" and not entry.preset:
            raise ManifestError(f"{PATH} {entry.path}: a verified file needs a preset")
        entries.append(entry)
    return Manifest(version=data["ciwf"], entries=tuple(entries))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_contained(root: Path, rel: str) -> bool:
    """A relative path with no `..` that stays under root after symlinks resolve."""
    pure = Path(rel)
    if not rel or pure.is_absolute() or ".." in pure.parts:
        return False
    base = root.resolve()
    return (base / pure).resolve().is_relative_to(base)


_STR_TAG = "tag:yaml.org,2002:str"
_RESOLVER = yaml.resolver.Resolver()  # the tag implicit resolution gives a scalar; SafeLoader uses the same rules


def _node(node: yaml.Node):
    """A composed YAML node as plain data. A scalar becomes [plain or str, source text].

    A quoted or block scalar is a string under every YAML resolver. A plain scalar's type depends on
    the resolver, and PyYAML's differs from the Actions runner's (`0e0` is a number there, a string
    here), so the hash keeps a plain scalar's exact text instead of a resolved type: `false` against
    `"false"`, `0e0` against `"0e0"` and `on` against `yes` all differ.

    An explicit tag counts too: `!!str 0` hashes as a string and `!!int "0"` keeps its tag, so neither
    equals the plain `0`. PyYAML does not record that a tag was written, so the node's tag is compared
    with the one the resolver would pick for the same text and style."""
    if isinstance(node, yaml.MappingNode):
        return {str(k.value) if isinstance(k, yaml.ScalarNode) else json.dumps(_node(k)): _node(v) for k, v in node.value}
    if isinstance(node, yaml.SequenceNode):
        return [_node(v) for v in node.value]
    if isinstance(node, yaml.ScalarNode):
        plain = node.style is None
        implicit = _RESOLVER.resolve(yaml.ScalarNode, node.value, (plain, not plain))
        if node.tag != implicit:
            return ["str" if node.tag == _STR_TAG else node.tag, node.value]
        return ["plain" if plain else "str", node.value]
    raise ManifestError(f"unexpected YAML node {node.tag}")


def _strip_with(doc):
    """The workflow with its parameters emptied: `jobs.<id>.with` and `jobs.<id>.steps[*].with`.

    Only those two places hold parameters (reusable-workflow and action inputs). A job or a key
    named `with` anywhere else is job logic and stays in the hash.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return doc
    jobs = {}
    for job_id, job in doc["jobs"].items():
        if isinstance(job, dict):
            job = {k: v for k, v in job.items() if k != "with"}
            if isinstance(job.get("steps"), list):
                job["steps"] = [{k: v for k, v in s.items() if k != "with"} if isinstance(s, dict) else s for s in job["steps"]]
        jobs[job_id] = job
    return {**doc, "jobs": jobs}


def shape(path: Path) -> str:
    """sha256 of the workflow's job logic: its parsed YAML without the `with:` parameters.

    Every scalar keeps its resolved type and its spelling (`_node`). Comments, key order and
    layout do not count.
    """
    try:
        root = yaml.compose(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path} is not valid YAML: {exc}") from exc
    doc = _node(root) if root is not None else None
    canonical = json.dumps(_strip_with(doc), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def build(root: Path, version: str, specs: list[tuple[str, str, str]]) -> dict:
    """A manifest for the files as they are now. specs: (mode, path, preset-or-empty)."""
    files = []
    for mode, rel, preset in specs:
        if not is_contained(root, rel):
            raise ManifestError(f"{rel!r} is not a path inside the repository")
        entry: dict[str, str] = {"path": rel, "mode": mode}
        if mode == "synced":
            entry["sha256"] = sha256(root / rel)
        elif mode == "rendered":
            is_workflow = rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
            entry["shape" if is_workflow else "sha256"] = (shape if is_workflow else sha256)(root / rel)
        elif mode == "verified":
            entry["preset"] = preset
        files.append(entry)
    return {"ciwf": version, "files": files}
