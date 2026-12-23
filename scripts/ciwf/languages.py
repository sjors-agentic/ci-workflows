"""The `languages` input: grammar, detection and resolution, shared by supply-chain, lint and security.

Grammar: `auto`, or a JSON array whose elements are `"auto"` (detect), `"<name>"` (force) or
`"!<name>"` (exclude). An array containing `auto` means detected + forced - excluded; an array
without it means exactly the forced names. Unknown names are an error. A name the calling
workflow does not use is dropped with a notice, so one list can be passed to all three.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ciwf import ecosystems, gha
from ciwf.gha import CiwfError


@dataclass(frozen=True)
class Spec:
    auto: bool
    forced: frozenset[str] = frozenset()
    excluded: frozenset[str] = frozenset()


@dataclass
class Resolution:
    languages: list[str]  # resolved and used by the workflow, in ecosystems.LANGUAGES order
    forced: set[str]  # forced names among `languages`
    notices: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(self.languages, separators=(",", ":"))


def parse(spec: str) -> Spec:
    text = (spec or "").strip()
    if text == "auto":
        return Spec(auto=True)
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        items = None
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise CiwfError(f"languages must be 'auto' or a JSON array of strings, for example '[\"auto\",\"!go\"]'; got '{text}'")
    auto, forced, excluded = False, set(), set()
    for item in items:
        if item == "auto":
            auto = True
            continue
        name = item.removeprefix("!")
        if name not in ecosystems.LANGUAGES:
            raise CiwfError(f"languages: unknown name '{name}'. Known: auto, {', '.join(ecosystems.LANGUAGES)}")
        (excluded if item.startswith("!") else forced).add(name)
    both = forced & excluded
    if both:
        raise CiwfError(f"languages: {', '.join(sorted(both))} both forced and excluded")
    if excluded and not auto:
        raise CiwfError('languages: an exclusion ("!name") needs "auto" in the same array')
    return Spec(auto=auto, forced=frozenset(forced), excluded=frozenset(excluded))


_K8S_TOP = re.compile(r"^(apiVersion|kind):", re.MULTILINE)


def is_k8s_manifest(text: str) -> bool:
    return {m.group(1) for m in _K8S_TOP.finditer(text)} == {"apiVersion", "kind"}


def detect(paths: Iterable[str], read: Callable[[str], str] | None = None) -> dict[str, list[str]]:
    """Root-relative tracked paths -> {language: matching paths}; vendored trees are skipped."""
    found: dict[str, list[str]] = {}
    for path in paths:
        if ecosystems.is_vendored(path):
            continue
        for lang, globs in ecosystems.DETECT.items():
            if ecosystems.matches_any(globs, path):
                found.setdefault(lang, []).append(path)
        if (
            read
            and path.endswith((".yml", ".yaml"))
            and path not in found.get("k8s", [])
            and not ecosystems.matches_any(ecosystems.DETECT["actions"], path)
        ):
            try:
                text = read(path)
            except OSError:
                continue
            if is_k8s_manifest(text):
                found.setdefault("k8s", []).append(path)
    return found


def resolve(spec: Spec, detected: Iterable[str], used: Iterable[str]) -> Resolution:
    used = set(used)
    chosen = (set(detected) if spec.auto else set()) | set(spec.forced)
    chosen -= set(spec.excluded)
    notices = [
        f"languages: '{name}' has no effect on this workflow; ignored" for name in sorted((spec.forced | spec.excluded) - used)
    ]
    ordered = [lang for lang in ecosystems.LANGUAGES if lang in chosen and lang in used]
    return Resolution(languages=ordered, forced=set(spec.forced) & used, notices=notices)


def list_files(root: str, excludes: list[str], cwd: str | None = None) -> list[str]:
    """Root-relative tracked paths under root, minus vendored trees and the caller's exclude-paths."""
    out = []
    for path in gha.tracked_files(root, cwd=cwd):
        if is_excluded(path, excludes):
            continue
        rel = gha.to_root(path, root)
        if rel is not None and not ecosystems.is_vendored(rel):
            out.append(rel)
    return out


def parse_excludes(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip() and not line.strip().startswith("#")]


def exclude_forms(glob: str) -> list[str]:
    """The patterns one exclude glob stands for: itself, and everything under it when it names a directory."""
    return [glob, glob.rstrip("/") + "/*"]


def check_excludes(excludes: list[str]) -> None:
    """Reject a glob the matcher cannot compile, naming it: at plan time, not inside an analyzer."""
    for glob in excludes:
        for form in exclude_forms(glob):
            try:
                re.compile(fnmatch.translate(form))
            except re.error as exc:
                raise CiwfError(f"exclude-paths: invalid glob '{glob}': {exc}") from exc


def is_excluded(path: str, excludes: list[str]) -> bool:
    """fnmatch globs against the repository-relative path; `*` crosses `/`, `dir/**` covers a tree."""
    return any(fnmatch.fnmatchcase(path, form) for g in excludes for form in exclude_forms(g))


def main() -> int:
    """CLI for lint.yml and security.yml: resolve and write `languages` plus one boolean per name."""
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    used = [u for u in gha.env("CIWF_USED").split(",") if u]
    excludes = parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", ""))
    spec = parse(gha.env("CIWF_LANGUAGES", "auto"))
    files = list_files(root, excludes)

    def read(rel: str) -> str:
        with open(gha.from_root(rel, root), encoding="utf-8", errors="replace") as f:
            return f.read(65536)

    found = detect(files, read)
    res = resolve(spec, found, used)
    for n in res.notices:
        gha.annotate("notice", n)
    empty = sorted(name for name in res.forced if not found.get(name))
    if empty:
        raise CiwfError(f"languages: forced {', '.join(empty)} but no matching files under '{root}'")
    outputs = {"languages": res.to_json()}
    outputs.update({lang: str(lang in res.languages).lower() for lang in used})
    gha.write_outputs(outputs)
    gha.write_summary(f"Languages: `{res.to_json()}` (root `{root}`)")
    print(f"languages: {res.to_json()}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
