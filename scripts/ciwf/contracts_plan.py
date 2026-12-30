"""The contracts plan (design §15.3): the manifest, the base/head path pairs and their digest.

`plan.yml` and `actions/contracts` both compute the plan from the same inputs: the `contracts`
section of `.github/ci-lanes.yml` read at the base and at the head commit, both trees, and
`git diff --name-status --find-renames <base> <head>`. The composite fails `plan-mismatch` when its
digest differs from the one `plan` exported, so it never checks a narrower set of paths than
`plan` selected.

The pair rule, the glob dialect, the defaults and the canonical JSON match `ciwf.plan`
(tests/test_contracts_plan.py checks the digests agree when that module is present).

    python -m ciwf.contracts_plan digest <base-sha> <head-sha>   # prints the digest (self-test)
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass

from ciwf.gha import CiwfError

KINDS = ("typespec", "jsonschema", "openapi", "proto", "jsonrpc", "cel")
EXCLUDE = ["specs/**", ".specify/**", "research/**", "archive/**", "**/fixtures/**", "**/node_modules/**"]
# Detection without a manifest entry (design §15.2, widened in rev 3). jsonrpc and cel have no
# default: a repository names their paths in the manifest or the composite's inputs.
DEFAULTS: dict[str, dict[str, list[str]]] = {
    "typespec": {"paths": ["**/*.tsp", "**/tspconfig.yaml"]},
    "jsonschema": {"paths": ["**/*.schema.json"]},
    "openapi": {"paths": ["**/openapi*.{json,yaml,yml}", "**/*.openapi.{json,yaml,yml}"]},
    "proto": {"paths": ["**/*.proto", "**/buf.yaml", "**/buf.gen.yaml"]},
}
PLAN_KEYS = ("paths", "inputs", "emits")
ZERO_SHA = "0" * 40


# --- globs ----------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=4096)
def glob_regex(glob: str) -> re.Pattern[str]:
    """Git-style glob: `**/` spans directories, `*` and `?` stay inside one, `{a,b}` alternates.
    A glob without a slash matches at the repository root only."""
    i, out = 0, ["^"]
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            end = glob.find("}", i)
            if end == -1:
                raise CiwfError(f"glob '{glob}' has an unclosed {{")
            out.append("(?:" + "|".join(re.escape(p) for p in glob[i + 1 : end].split(",")) + ")")
            i = end + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def matches(path: str, globs: list[str]) -> bool:
    """True when path matches a glob and no later `!glob` excludes it."""
    hit = False
    for g in globs:
        if g.startswith("!"):
            if hit and glob_regex(g[1:]).match(path):
                hit = False
        elif not hit and glob_regex(g).match(path):
            hit = True
    return hit


def str_list(value, where: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise CiwfError(f"{where} must be a string or a list of strings")
    return value


# --- the manifest ---------------------------------------------------------------------------------


def section(doc) -> dict:
    s = doc.get("contracts") if isinstance(doc, dict) else None
    return s if isinstance(s, dict) else {}


def kind_specs(doc) -> dict[str, dict]:
    """kind -> the raw manifest entry; the defaults when the lane file has no `contracts.kinds`."""
    kinds = section(doc).get("kinds")
    if kinds is None:
        return {k: dict(v) for k, v in DEFAULTS.items()}
    if not isinstance(kinds, dict):
        raise CiwfError("contracts.kinds must map a kind to {paths, inputs}")
    out = {}
    for kind, spec in kinds.items():
        if kind not in KINDS:
            raise CiwfError(f"contracts.kinds: unknown kind {kind}; known: {', '.join(KINDS)}")
        if spec is not None and not isinstance(spec, dict):
            raise CiwfError(f"contracts.kinds.{kind} must be a mapping")
        out[kind] = spec or {}
    return out


def manifest(doc, mode: str = "auto") -> dict[str, dict[str, list[str]]]:
    """kind -> {paths, inputs, emits}, the part of the manifest that decides the plan."""
    if mode == "none":
        return {}
    out = {}
    for kind, spec in kind_specs(doc).items():
        out[kind] = {key: str_list(spec[key], f"contracts.kinds.{kind}.{key}") if spec.get(key) else [] for key in PLAN_KEYS}
    return out


def exclude(doc) -> list[str]:
    s = section(doc)
    return str_list(s["exclude"], "contracts.exclude") if "exclude" in s else list(EXCLUDE)


def union(base: dict[str, dict], head: dict[str, dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for m in (base, head):
        for kind, spec in m.items():
            cur = out.setdefault(kind, {key: [] for key in PLAN_KEYS})
            for key in PLAN_KEYS:
                cur[key] += [g for g in spec[key] if g not in cur[key]]
    return out


# --- the plan -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    status: str  # A, M, D or R (a copy is read as A, a type change as M)
    old: str
    new: str

    def paths(self) -> list[str]:
        return [p for p in {self.old, self.new} if p]


def pairs(m: dict[str, dict], excl: list[str], changes: list[Change]) -> list[dict]:
    out = []
    for c in changes:
        for kind, spec in m.items():
            if any(not matches(p, excl) and matches(p, spec["paths"]) for p in c.paths()):
                out.append({"kind": kind, "status": c.status, "base_path": c.old, "head_path": c.new})
    return out


# plan's contracts-plan-digest for a merge group it planned without a queue base: the job resolves its own
# base and requires every kind that base..head holds (ciwf.contracts.required_kinds).
UNRESOLVED_DIGEST = "unresolved"


def digest(plan_pairs: list[dict]) -> str:
    canonical = json.dumps(sorted(plan_pairs, key=lambda d: json.dumps(d, sort_keys=True)), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def present(m: dict[str, dict], excl: list[str], files: list[str]) -> list[str]:
    return sorted(k for k, spec in m.items() if any(not matches(p, excl) and matches(p, spec["paths"]) for p in files))


# --- git ------------------------------------------------------------------------------------------


def git_out(*args: str, cwd: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def verify_commit(sha: str, cwd: str, what: str) -> str:
    try:
        return git_out("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", cwd=cwd).strip()
    except subprocess.CalledProcessError as exc:
        raise CiwfError(f"{what} commit {sha} is not available; fetch it (git fetch --depth 1 origin {sha})") from exc


def tree_files(sha: str, cwd: str) -> list[str]:
    return [p for p in git_out("ls-tree", "-r", "-z", "--name-only", sha, cwd=cwd).split("\0") if p]


def diff_changes(base: str, head: str, cwd: str) -> list[Change]:
    parts = git_out("diff", "--name-status", "-z", "--find-renames", base, head, cwd=cwd).split("\0")
    changes, i = [], 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            old, new = parts[i + 1], parts[i + 2]
            changes.append(Change("R", old, new) if status == "R" else Change("A", "", new))
            i += 3
        else:
            path = parts[i + 1]
            changes.append(
                Change(status if status in "AD" else "M", "" if status == "A" else path, "" if status == "D" else path)
            )
            i += 2
    return changes


def show(sha: str, path: str, cwd: str) -> bytes | None:
    proc = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=cwd, capture_output=True, check=False)
    return proc.stdout if proc.returncode == 0 else None


def load_doc(text: bytes | None, where: str):
    if text is None:
        return {}
    import yaml  # the composite runs with pyyaml; plan.yml converts with yq

    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise CiwfError(f"{where} is not valid YAML: {exc}") from exc


@dataclass
class Plan:
    base: str
    head: str
    base_doc: dict
    head_doc: dict
    manifest: dict[str, dict]
    exclude: list[str]
    changes: list[Change]
    base_files: list[str]
    head_files: list[str]
    pairs: list[dict]
    digest: str
    present: list[str]


def compute(base: str, head: str, cwd: str, lanes_file: str = ".github/ci-lanes.yml", mode: str = "auto") -> Plan:
    """The plan for base..head. base "" means no diff (no pairs; only the head tree)."""
    head = verify_commit(head, cwd, "head")
    base = verify_commit(base, cwd, "base") if base else ""
    head_doc = load_doc(show(head, lanes_file, cwd), f"{lanes_file} at {head[:12]}")
    base_doc = load_doc(show(base, lanes_file, cwd), f"{lanes_file} at {base[:12]}") if base else {}
    # A base commit without a manifest still has the default globs: adding the first manifest must
    # not hide a deletion of a schema the defaults selected.
    m = union(manifest(base_doc, mode) if base else {}, manifest(head_doc, mode))
    excl = exclude(head_doc)
    changes = diff_changes(base, head, cwd) if base else []
    base_files = tree_files(base, cwd) if base else []
    head_files = tree_files(head, cwd)
    p = pairs(m, excl, changes)
    return Plan(
        base,
        head,
        base_doc,
        head_doc,
        m,
        excl,
        changes,
        base_files,
        head_files,
        p,
        digest(p),
        present(m, excl, base_files + head_files),
    )


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "digest":
        print("usage: python -m ciwf.contracts_plan digest <base-sha> <head-sha>", file=sys.stderr)
        return 2
    print(compute(argv[1], argv[2], ".").digest)
    return 0


if __name__ == "__main__":
    from ciwf import gha

    gha.run_main(lambda: main(sys.argv[1:]))
