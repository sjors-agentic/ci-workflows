"""actions/contracts: the contract gates for each kind found or named (design §15, docs/contracts.md).

`python -m ciwf.contracts` runs in the caller's checkout at the head commit. It:

1. resolves the base (`base-sha: auto`: the PR or merge-group base, else the last stable tag) and
   fetches it at depth 1; a base it cannot fetch fails the run, never a comparison with itself;
2. recomputes the contracts plan from the manifest at both commits (ciwf.contracts_plan) and fails
   `plan-mismatch` when the digest differs from plan's `contracts-plan-digest`;
3. runs the gates of every selected kind, applying the allow-file to breaking findings;
4. fails `required-not-run: <kind>` when a required kind did not run;
5. writes `verdict`, `results` (per kind: status, gates, base and head paths, findings), `required`,
   `ran` and `cel-engines`, and a step summary.

With `cel-engine` set it runs only that engine's supported-profile suite (the cel-engines cell).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import shlex
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field

from ciwf import contract_lint as cl
from ciwf import contracts_plan as cp
from ciwf import gha
from ciwf import schema_compat as sc
from ciwf.gha import CiwfError

CEL_RECIPES = {
    "drift": "rules-drift",
    "check": "rules-check",
    "bundle": "rules-bundle",
    "suite": "rules-suite",
    "conformance": "rules-conformance",
    "cli-tests": "rules-cli-tests",
}
DEFAULT_LINT_EXCLUDE = ["empty_object_as_true"]  # the TypeSpec seal {"not": {}} is the required form
FINDINGS_CAP = 50
PRESETS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "presets"))
TOOL_SPECS = {
    "jsonschema": ("aqua:sourcemeta/jsonschema", "CIWF_JSONSCHEMA_VERSION", "jsonschema"),
    "oasdiff": ("github:oasdiff/oasdiff", "CIWF_OASDIFF_VERSION", "oasdiff"),
    "buf": ("aqua:bufbuild/buf", "CIWF_BUF_VERSION", "buf"),
    "node": ("node", "CIWF_NODE_VERSION", "node"),
    "just": ("aqua:casey/just", "CIWF_JUST_VERSION", "just"),
    "cosign": ("aqua:sigstore/cosign", "CIWF_COSIGN_VERSION", "cosign"),
    "slsa-verifier": ("aqua:slsa-framework/slsa-verifier", "CIWF_SLSA_VERIFIER_VERSION", "slsa-verifier"),
}


# --- inputs ---------------------------------------------------------------------------------------


def list_input(raw: str, name: str) -> list[str] | None:
    """A JSON list, or comma/newline separated. Empty: None (fall back to the manifest)."""
    raw = raw.strip()
    if not raw:
        return None
    if raw.startswith("["):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CiwfError(f"{name} is not a JSON list: {exc}") from exc
        return cp.str_list(value, name) if value else []
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def map_input(raw: str, name: str) -> dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"{name} is not a JSON object: {exc}") from exc
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise CiwfError(f"{name} must be a JSON object of strings")
    return value


@dataclass
class Inputs:
    kinds: list[str] | None  # None: auto
    base_sha: str
    head_sha: str
    plan_digest: str
    required: list[str]
    lanes_file: str
    exclude: list[str] | None
    allow_file: str
    paths: dict[str, list[str] | None]
    generated: dict[str, list[str] | None]
    generate: dict[str, str]
    meta_only: list[str] | None
    lint_exclude: list[str] | None
    redocly_config: str
    oasdiff_severity: str
    openapi_docs: str
    docs_output: str
    conformance: str
    openrpc: list[str] | None
    mcp: list[str] | None
    jsonrpc_test: str
    cel_recipes: dict[str, str]
    cel_engines: list[str] | None
    cel_engine: str
    cel_expr_version: str
    tsp_version: str
    mutations: bool
    enforce: bool

    @classmethod
    def from_env(cls) -> Inputs:
        e = gha.env
        kinds_raw = e("CIWF_KINDS", "auto")
        kinds = None if kinds_raw in ("", "auto") else list_input(kinds_raw, "kinds")
        for k in kinds or []:
            if k not in cp.KINDS:
                raise CiwfError(f"kinds: unknown kind {k}; known: {', '.join(cp.KINDS)}")
        required = list_input(e("CIWF_REQUIRED"), "required") or []
        for k in required:
            if k not in cp.KINDS:
                raise CiwfError(f"required: unknown kind {k}")
        return cls(
            kinds=kinds,
            base_sha=e("CIWF_BASE_SHA", "auto"),
            head_sha=e("CIWF_HEAD_SHA"),
            plan_digest=e("CIWF_PLAN_DIGEST"),
            required=required,
            lanes_file=e("CIWF_LANES_FILE", ".github/ci-lanes.yml"),
            exclude=list_input(e("CIWF_EXCLUDE"), "exclude"),
            allow_file=e("CIWF_ALLOW_FILE", "contracts/breaking-allow.yml"),
            paths={
                "typespec": list_input(e("CIWF_TYPESPEC_PROJECTS"), "typespec-projects"),
                "jsonschema": list_input(e("CIWF_JSONSCHEMA_PATHS"), "jsonschema-paths"),
                "openapi": list_input(e("CIWF_OPENAPI_PATHS"), "openapi-paths"),
                "proto": list_input(e("CIWF_BUF_MODULES"), "buf-modules"),
            },
            generated={
                "typespec": list_input(e("CIWF_GENERATED_DIRS"), "generated-dirs"),
                "proto": list_input(e("CIWF_BUF_GENERATED_DIRS"), "buf-generated-dirs"),
            },
            generate=map_input(e("CIWF_GENERATE_COMMAND"), "generate-command"),
            meta_only=list_input(e("CIWF_JSONSCHEMA_META_ONLY"), "jsonschema-meta-only"),
            lint_exclude=list_input(e("CIWF_JSONSCHEMA_LINT_EXCLUDE"), "jsonschema-lint-exclude"),
            redocly_config=e("CIWF_REDOCLY_CONFIG"),
            oasdiff_severity=e("CIWF_OASDIFF_SEVERITY"),
            openapi_docs=e("CIWF_OPENAPI_DOCS"),
            docs_output=e("CIWF_DOCS_OUTPUT"),
            conformance=e("CIWF_CONFORMANCE_COMMAND"),
            openrpc=list_input(e("CIWF_OPENRPC_PATHS"), "openrpc-paths"),
            mcp=list_input(e("CIWF_MCP_SNAPSHOTS"), "mcp-snapshots"),
            jsonrpc_test=e("CIWF_JSONRPC_TEST_COMMAND"),
            cel_recipes=map_input(e("CIWF_CEL_RECIPES"), "cel-recipes"),
            cel_engines=list_input(e("CIWF_CEL_ENGINES"), "cel-engines"),
            cel_engine=e("CIWF_CEL_ENGINE"),
            cel_expr_version=e("CIWF_CEL_EXPR_VERSION"),
            tsp_version=e("CIWF_TSP_VERSION", "1.18.0"),
            mutations=gha.env_bool("CIWF_MUTATIONS", True),
            enforce=gha.env_bool("CIWF_ENFORCE", True),
        )


# --- base resolution ------------------------------------------------------------------------------


def stable_tag(cwd: str) -> str:
    """The commit of the highest vX.Y.Z tag on origin, or "" when there is none."""
    out = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", "origin", "v*"], cwd=cwd, capture_output=True, text=True, check=False
    )
    best: tuple[tuple[int, ...], str] | None = None
    for line in out.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/v")
        parts = name.split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            key = tuple(int(p) for p in parts)
            if best is None or key > best[0]:
                best = (key, sha)
    if best is None:
        return ""
    peeled = subprocess.run(
        ["git", "ls-remote", "origin", f"refs/tags/v{'.'.join(map(str, best[0]))}^{{}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return (peeled.stdout.split("\t")[0] or best[1]).strip()


def auto_base(event: str, payload: dict, cwd: str) -> tuple[str, str]:
    """(sha, why). A release-please PR, a schedule and a dispatch compare with the released baseline."""
    pr = payload.get("pull_request") or {}
    if event in ("pull_request", "pull_request_target") and not str((pr.get("head") or {}).get("ref", "")).startswith(
        "release-please--"
    ):
        return str((pr.get("base") or {}).get("sha", "")), "the PR base"
    if event == "merge_group":
        return str((payload.get("merge_group") or {}).get("base_sha", "")), "the merge-group base"
    if event == "push" and payload.get("before") and payload["before"] != cp.ZERO_SHA and not payload.get("forced"):
        return str(payload["before"]), "the commit before the push"
    return stable_tag(cwd), "the last stable tag"


def ensure_commit(sha: str, cwd: str) -> None:
    probe = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=cwd, capture_output=True, check=False)
    if probe.returncode:
        fetch = subprocess.run(
            ["git", "fetch", "-q", "--no-tags", "--depth", "1", "origin", sha],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if fetch.returncode:
            raise CiwfError(f"base commit {sha} could not be fetched: {fetch.stderr.strip()[-300:]}")


# --- tools ----------------------------------------------------------------------------------------


class Tools:
    """Pinned binaries through mise, resolved from a scratch directory so the caller's mise config
    does not change their versions."""

    def __init__(self, scratch: str) -> None:
        self.scratch = scratch
        self.cache: dict[str, str] = {}

    def version(self, key: str) -> str:
        return gha.env(TOOL_SPECS[key][1])

    def path(self, key: str) -> str:
        if key in self.cache:
            return self.cache[key]
        spec, _, binary = TOOL_SPECS[key]
        version = self.version(key)
        if not version:
            raise CiwfError(f"no pin for {key} ({TOOL_SPECS[key][1]})")
        full = f"{spec}@{version}"
        proc = subprocess.run(
            ["mise", "exec", full, "--", "sh", "-c", f"command -v {binary}"],
            cwd=self.scratch,
            capture_output=True,
            text=True,
            check=False,
        )
        found = proc.stdout.strip().splitlines()
        if proc.returncode or not found:
            raise CiwfError(f"mise could not install {full}: {proc.stderr.strip()[-400:]}")
        self.cache[key] = found[-1]
        return found[-1]

    def npx_bin(self) -> str:
        return os.path.join(os.path.dirname(self.path("node")), "npx")

    def npx(self, package: str, version: str) -> list[str]:
        return [self.npx_bin(), "--yes", f"{package}@{version}"]

    def node_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = os.path.dirname(self.path("node")) + os.pathsep + env.get("PATH", "")
        return env


# --- results --------------------------------------------------------------------------------------


@dataclass
class KindResult:
    status: str = "not run"
    gates: dict[str, str] = field(default_factory=dict)
    base_paths: list[str] = field(default_factory=list)
    head_paths: list[str] = field(default_factory=list)
    findings: list[dict] = field(default_factory=list)
    allowed: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def gate(self, name: str, status: str) -> None:
        """Keep the worst status per gate: error > fail > pass > skip."""
        rank = {"skip": 0, "n/a": 0, "pass": 1, "fail": 2, "error": 3}
        if rank.get(status, 3) >= rank.get(self.gates.get(name, "skip"), 0):
            self.gates[name] = status

    def fail(self, gate: str, path: str, rule: str, message: str) -> None:
        self.gate(gate, "fail")
        self.findings.append({"gate": gate, "path": path, "rule": rule, "message": message})

    def check(self, rc: int, gate: str, path: str, rule: str, message: str) -> None:
        """A gate that passes on exit status 0."""
        if rc:
            self.fail(gate, path, rule, message)
        else:
            self.gate(gate, "pass")

    def finish(self) -> None:
        values = set(self.gates.values())
        self.status = "error" if "error" in values else "fail" if "fail" in values else "pass"

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "gates": self.gates,
            "base_paths": self.base_paths,
            "head_paths": self.head_paths,
            "findings": self.findings[:FINDINGS_CAP],
            "findings_total": len(self.findings),
            "allowed": self.allowed,
            "notes": self.notes,
        }


# --- the run --------------------------------------------------------------------------------------


def load_any(data: bytes | str | None, where: str):
    if data is None:
        return None
    import yaml

    try:
        return yaml.safe_load(data)
    except yaml.YAMLError as exc:
        raise CiwfError(f"{where}: not valid JSON or YAML: {exc}") from exc


def dirs_with(files: list[str], name: str, excl: list[str]) -> list[str]:
    out = []
    for p in files:
        if (p == name or p.endswith("/" + name)) and not cp.matches(p, excl):
            out.append(os.path.dirname(p) or ".")
    return sorted(set(out))


@dataclass
class Pair:
    status: str
    base: str
    head: str


class Run:
    def __init__(self, inp: Inputs, cwd: str, scratch: str, plan: cp.Plan, allow: cl.Allow, tools: Tools) -> None:
        self.inp, self.cwd, self.scratch, self.plan, self.allow, self.tools = inp, cwd, scratch, plan, allow, tools
        self.specs = cp.kind_specs(plan.head_doc) if plan.head_doc.get("contracts", {}).get("kinds") is not None else {}
        self.base_specs = cp.kind_specs(plan.base_doc) if plan.base_doc.get("contracts", {}).get("kinds") is not None else {}

    # --- config lookups

    def spec(self, kind: str, key: str, default=None):
        value = (self.specs.get(kind) or {}).get(key)
        return default if value in (None, "", []) else value

    def text(self, kind: str, key: str, default: str = "") -> str:
        value = self.spec(kind, key)
        if value is None:
            return default
        if not isinstance(value, str):
            raise CiwfError(f"contracts.kinds.{kind}.{key} must be a string")
        return value

    def globs(self, kind: str) -> list[str]:
        override = self.inp.paths.get(kind)
        if override is not None:
            return override
        return self.plan.manifest.get(kind, {}).get("paths", []) or cp.DEFAULTS.get(kind, {}).get("paths", [])

    def sub_globs(self, kind: str, override: list[str] | None, key: str) -> list[str]:
        if override is not None:
            return override
        vals = []
        for specs in (self.base_specs, self.specs):
            v = (specs.get(kind) or {}).get(key)
            vals += [g for g in cp.str_list(v, f"contracts.kinds.{kind}.{key}") if g not in vals] if v else []
        return vals

    def files(self, globs: list[str], which: str) -> list[str]:
        files = self.plan.head_files if which == "head" else self.plan.base_files
        return sorted(p for p in files if cp.matches(p, globs) and not cp.matches(p, self.plan.exclude))

    def pairs(self, globs: list[str]) -> list[Pair]:
        def hit(p: str) -> bool:
            return bool(p) and cp.matches(p, globs) and not cp.matches(p, self.plan.exclude)

        out = []
        for c in self.plan.changes:
            ob, nb = hit(c.old), hit(c.new)
            if c.status == "R":
                if ob and nb and self.allow.rename(c.old) == c.new:
                    out.append(Pair("R", c.old, c.new))
                else:
                    out += [Pair("D", c.old, "")] if ob else []
                    out += [Pair("A", "", c.new)] if nb else []
            elif c.status == "M" and ob:
                out.append(Pair("M", c.old, c.new))
            elif c.status == "D" and ob:
                out.append(Pair("D", c.old, ""))
            elif c.status == "A" and nb:
                out.append(Pair("A", "", c.new))
        return out

    # --- helpers

    def sh(self, cmd: list[str] | str, *, cwd: str | None = None, env=None, capture: bool = False) -> tuple[int, str]:
        shown = cmd if isinstance(cmd, str) else shlex.join(cmd)
        where = cwd or self.cwd
        print(f"::group::{shown}" + (f" (in {os.path.relpath(where, self.cwd)})" if where != self.cwd else ""), flush=True)
        try:
            proc = subprocess.run(
                cmd if isinstance(cmd, list) else ["bash", "-euo", "pipefail", "-c", cmd],
                cwd=where,
                env=env,
                text=True,
                capture_output=capture,
                check=False,
            )
            rc, out = proc.returncode, (proc.stdout or "") + (proc.stderr or "") if capture else ""
        except FileNotFoundError as exc:
            rc, out = 127, str(exc)
        if capture and out:
            print(out[-20000:], flush=True)
        print("::endgroup::", flush=True)
        print(f"exit {rc}", flush=True)
        return rc, out

    def base_text(self, path: str) -> bytes | None:
        return cp.show(self.plan.base, path, self.cwd) if self.plan.base and path else None

    def head_text(self, path: str) -> bytes | None:
        try:
            with open(os.path.join(self.cwd, path), "rb") as f:
                return f.read()
        except OSError:
            return None

    def base_file(self, path: str) -> str:
        """The base version of path, written under the scratch directory."""
        data = self.base_text(path) or b""
        out = os.path.join(self.scratch, "base", path)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as f:
            f.write(data)
        return out

    def apply_allow(self, r: KindResult, gate: str, path: str, findings: list[sc.Finding], operation: str = "") -> None:
        for f in findings:
            e = self.allow.match(path, f.rule, f.pointer, operation)
            if e:
                r.allowed.append(
                    {
                        "gate": gate,
                        "path": path,
                        "rule": f.rule,
                        "pointer": f.pointer,
                        "reason": e["reason"],
                        "version": e.get("version", ""),
                    }
                )
            else:
                r.fail(gate, path, f.rule, f"{f.pointer}: {f.message}")
        r.gate(gate, "pass")

    def drift(self, r: KindResult, kind: str, dirs: list[str], command: str) -> None:
        """Gate 3: regenerate, then `git status --porcelain` on the generated directories."""
        if command:
            rc, _ = self.sh(command)
            if rc:
                r.fail("drift", "", "generate-failed", f"generate-command exited {rc}")
                return
        if not dirs:
            r.fail(
                "drift",
                "",
                "no-generated-dirs",
                f"{kind}: name the generated directories (generated-dirs or contracts.kinds.{kind}.generated)",
            )
            return
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", *dirs], cwd=self.cwd, capture_output=True, text=True, check=False
        )
        dirty = [line for line in proc.stdout.splitlines() if line.strip()]
        for line in dirty:
            r.fail(
                "drift",
                line[3:],
                "generated-drift",
                f"generated output differs from the commit ({line[:2].strip()}); regenerate and commit it",
            )
        r.gate("drift", "error" if proc.returncode else "pass")

    def check_version(self, r: KindResult, gate: str, cmd: list[str], want: str, *, cwd: str | None = None, env=None) -> bool:
        rc, out = self.sh([*cmd, "--version"], cwd=cwd, env=env, capture=True)
        got = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if rc or want not in got.split() and got.removeprefix("v") != want and want not in got:
            r.fail(gate, "", "tool-version", f"{shlex.join(cmd)} --version printed {got!r}, expected {want}")
            return False
        return True

    # --- kinds

    def run_jsonschema(self, r: KindResult) -> None:
        globs = self.globs("jsonschema")
        meta = self.sub_globs("jsonschema", self.inp.meta_only, "meta-only")
        published = self.files(globs, "head")
        meta_files = [p for p in self.files(meta, "head") if p not in published]
        r.head_paths, r.base_paths = published + meta_files, self.files(globs + meta, "base")
        js = self.tools.path("jsonschema")
        if not self.check_version(r, "metaschema", [js], self.tools.version("jsonschema")):
            return
        targets = published + meta_files
        if targets:
            rc, _ = self.sh([js, "metaschema", *targets])
            r.gate("metaschema", "fail" if rc else "pass")
            if rc:
                r.findings.append(
                    {
                        "gate": "metaschema",
                        "path": "",
                        "rule": "metaschema",
                        "message": "jsonschema metaschema failed; see the log",
                    }
                )
            excl = (
                self.inp.lint_exclude
                if self.inp.lint_exclude is not None
                else self.spec("jsonschema", "lint-exclude", DEFAULT_LINT_EXCLUDE)
            )
            rc, _ = self.sh(
                [js, "lint", *[a for x in cp.str_list(excl, "lint-exclude") for a in ("-x", x)], *targets]
                if excl
                else [js, "lint", *targets]
            )
            r.gate("lint", "fail" if rc else "pass")
            if rc:
                r.findings.append({"gate": "lint", "path": "", "rule": "lint", "message": "jsonschema lint failed; see the log"})
        for path in published:
            doc = load_any(self.head_text(path), path)
            for msg in cl.pattern_findings(iter([("", doc)])) if isinstance(doc, dict) else []:
                r.fail("pattern-lint", path, "pattern-dialect", msg)
            r.gate("pattern-lint", "pass")
        self.compat_pairs(r, globs, "jsonschema")
        docs_out = self.inp.docs_output or self.text("jsonschema", "docs-output", "")
        gen = self.inp.generate.get("jsonschema") or self.text("jsonschema", "generate", "")
        gen_dirs = self.sub_globs("jsonschema", None, "generated") + ([docs_out] if docs_out else [])
        if gen or gen_dirs:
            self.drift(r, "jsonschema", gen_dirs, gen)
        if docs_out and not os.path.exists(os.path.join(self.cwd, docs_out)):
            r.fail("docs", docs_out, "docs-missing", "docs-output does not exist after generation (gate 9)")
        if self.inp.mutations:
            self.schema_mutations(r, published, sc.compare)

    def compat_pairs(self, r: KindResult, globs: list[str], kind: str) -> None:
        cmp = {"jsonschema": sc.compare, "openapi": sc.compare_openapi}[kind]
        for pair in self.pairs(globs):
            if pair.status == "A":
                continue
            base = load_any(self.base_text(pair.base), f"{pair.base} at the base")
            head = load_any(self.head_text(pair.head), pair.head) if pair.head else None
            target = pair.base
            self.apply_allow(r, "compat", target, cmp(base, head))
            if kind == "jsonschema" and head is not None and "draft-07" in str((base or {}).get("$schema", "")):
                self.json_schema_diff(r, pair)
        r.gate("compat", "pass")

    def json_schema_diff(self, r: KindResult, pair: Pair) -> None:
        cmd = [
            *self.tools.npx("json-schema-diff", gha.env("CIWF_JSON_SCHEMA_DIFF_VERSION")),
            self.base_file(pair.base),
            pair.head,
        ]
        rc, out = self.sh(cmd, env=self.tools.node_env(), capture=True)
        if rc or "unsupported" in out.lower():
            e = self.allow.match(pair.base, "json-schema-diff")
            if e:
                r.allowed.append(
                    {"gate": "json-schema-diff", "path": pair.base, "rule": "json-schema-diff", "reason": e["reason"]}
                )
            else:
                r.fail(
                    "json-schema-diff",
                    pair.base,
                    "json-schema-diff",
                    "json-schema-diff found a removed difference or an unsupported keyword",
                )
        r.gate("json-schema-diff", "pass")

    def schema_mutations(self, r: KindResult, paths: list[str], cmp) -> None:
        for path in paths:
            doc = load_any(self.head_text(path), path)
            for m in sc.SCHEMA_MUTATIONS:
                mutated = sc.mutate(doc, m)
                if mutated is None:
                    continue
                if not cmp(doc, mutated):
                    r.fail("mutations", path, m, f"mutation {m} passed the compat gate")
        r.gate("mutations", "pass")

    def run_openapi(self, r: KindResult) -> None:
        globs = self.globs("openapi")
        head = self.files(globs, "head")
        r.head_paths, r.base_paths = head, self.files(globs, "base")
        config = self.inp.redocly_config or self.text("openapi", "redocly-config", "redocly.yaml")
        severity = self.inp.oasdiff_severity or self.text("openapi", "severity", "oasdiff-severity.txt")
        if not os.path.isfile(os.path.join(self.cwd, severity)):
            shipped = os.path.join(PRESETS, "contracts", "oasdiff-severity.txt")
            r.notes.append(f"{severity} not found; using ciwf's presets/contracts/oasdiff-severity.txt")
            severity = os.path.abspath(shipped)
        docs = self.inp.openapi_docs or self.text("openapi", "docs", "")
        redocly = self.tools.npx("@redocly/cli", gha.env("CIWF_REDOCLY_VERSION"))
        env = self.tools.node_env()
        oasdiff = self.tools.path("oasdiff")
        if not self.check_version(r, "oasdiff", [oasdiff], self.tools.version("oasdiff")):
            return
        for path in head:
            doc = load_any(self.head_text(path), path)
            if not os.path.isfile(os.path.join(self.cwd, config)):
                r.fail("redocly", config, "no-redocly-config", "gate 4 needs a committed redocly.yaml (redocly-config)")
            else:
                rc, _ = self.sh([*redocly, "lint", path, "--config", config], env=env)
                r.check(rc, "redocly", path, "redocly-lint", "redocly lint failed; see the log")
            for msg in cl.status_key_findings(doc) if isinstance(doc, dict) else []:
                r.fail("status-keys", path, "status-key", msg)
            r.gate("status-keys", "pass")
            for msg in cl.pattern_findings(cl.openapi_schema_roots(doc)) if isinstance(doc, dict) else []:
                r.fail("pattern-lint", path, "pattern-dialect", msg)
            r.gate("pattern-lint", "pass")
            self.build_docs(r, path, docs, len(head), redocly, env)
        for pair in self.pairs(globs):
            if pair.status == "A":
                continue
            if not pair.head:
                self.apply_allow(r, "oasdiff", pair.base, [sc.Finding("schema-removed", "/", "the OpenAPI document was removed")])
                continue
            self.oasdiff(r, oasdiff, self.base_file(pair.base), pair.head, severity, pair.base)
        self.compat_pairs(r, globs, "openapi")
        gen = self.inp.generate.get("openapi") or self.text("openapi", "generate", "")
        gen_dirs = self.sub_globs("openapi", None, "generated")
        if gen or gen_dirs:
            self.drift(r, "openapi", gen_dirs, gen)
        if self.inp.mutations:
            self.http_mutations(r, head, oasdiff, severity)

    def build_docs(self, r: KindResult, path: str, docs: str, count: int, redocly: list[str], env) -> None:
        """Gate 5, required for every HTTP contract (design §15.2, rev 3)."""
        if not docs:
            e = self.allow.match(path, "docs-exempt")
            if e:
                r.allowed.append({"gate": "build-docs", "path": path, "rule": "docs-exempt", "reason": e["reason"]})
                return
            r.fail(
                "build-docs",
                path,
                "no-docs-output",
                "gate 5 is required: set openapi-docs (a {stem} placeholder serves several documents)",
            )
            return
        if count > 1 and "{stem}" not in docs:
            r.fail("build-docs", path, "docs-output-ambiguous", "several OpenAPI documents need {stem} in openapi-docs")
            return
        out = docs.replace("{stem}", os.path.splitext(os.path.basename(path))[0])
        rc, _ = self.sh([*redocly, "build-docs", path, "-o", out], env=env)
        if rc:
            r.fail("build-docs", path, "build-docs", "redocly build-docs failed; see the log")
            return
        tracked = subprocess.run(
            ["git", "status", "--porcelain", "--", out], cwd=self.cwd, capture_output=True, text=True, check=False
        )
        in_git = (
            subprocess.run(["git", "ls-files", "--error-unmatch", out], cwd=self.cwd, capture_output=True, check=False).returncode
            == 0
        )
        if in_git and tracked.stdout.strip():
            r.fail(
                "build-docs",
                out,
                "generated-drift",
                "the committed API docs differ from redocly build-docs; regenerate and commit them",
            )
        r.gate("build-docs", "pass")

    def oasdiff(self, r: KindResult, oasdiff: str, base: str, head: str, severity: str, target: str) -> None:
        rc, out = self.sh([oasdiff, "breaking", base, head, "--severity-levels", severity, "--format", "json"], capture=True)
        try:
            start = out.index("[") if "[" in out else -1
            items = json.loads(out[start:]) if start >= 0 else []
        except json.JSONDecodeError:
            items = None
        if rc or items is None:
            r.fail("oasdiff", target, "oasdiff-error", f"oasdiff exited {rc} without a JSON report")
            return
        for it in items:
            if it.get("level", 0) < 3:
                continue
            op = f"{it.get('operation', '')} {it.get('path', '')}".strip()
            e = self.allow.match(target, it.get("id", ""), "", op)
            if e:
                r.allowed.append(
                    {"gate": "oasdiff", "path": target, "rule": it.get("id"), "operation": op, "reason": e["reason"]}
                )
            else:
                r.fail("oasdiff", target, it.get("id", "breaking"), f"{op}: {it.get('text', '')}")
        r.gate("oasdiff", "pass")

    def http_mutations(self, r: KindResult, paths: list[str], oasdiff: str, severity: str) -> None:
        for path in paths:
            doc = load_any(self.head_text(path), path)
            if not isinstance(doc, dict):
                continue
            src = os.path.join(self.scratch, "mutations", path + ".json")
            os.makedirs(os.path.dirname(src), exist_ok=True)
            with open(src, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            for m in cl.HTTP_MUTATIONS:
                mutated = cl.mutate_http(doc, m)
                if mutated is None:
                    r.notes.append(f"{path}: mutation {m} found nothing to mutate")
                    continue
                if m == "sealed-add-optional":
                    caught = bool(sc.compare_openapi(doc, mutated))
                else:
                    dst = src.removesuffix(".json") + f".{m}.json"
                    with open(dst, "w", encoding="utf-8") as f:
                        json.dump(mutated, f)
                    rc, _ = self.sh(
                        [oasdiff, "breaking", src, dst, "--severity-levels", severity, "--fail-on", "ERR"], capture=True
                    )
                    if rc not in (0, 1):
                        r.fail("mutations", path, "oasdiff-error", f"oasdiff exited {rc} on mutation {m}; see the log")
                        continue
                    caught = rc == 1
                if not caught:
                    r.fail("mutations", path, m, f"mutation {m} passed the breaking-change gates")
        r.gate("mutations", "pass")

    def run_typespec(self, r: KindResult) -> None:
        projects = (
            self.inp.paths["typespec"]
            or self.spec("typespec", "projects")
            or dirs_with(self.plan.head_files, "tspconfig.yaml", self.plan.exclude)
        )
        projects = cp.str_list(projects, "typespec-projects") if projects else []
        r.head_paths = self.files(self.plan.manifest.get("typespec", {}).get("paths") or cp.DEFAULTS["typespec"]["paths"], "head")
        r.base_paths = self.files(self.plan.manifest.get("typespec", {}).get("paths") or cp.DEFAULTS["typespec"]["paths"], "base")
        if not projects:
            r.fail("compile", "", "no-project", "no TypeSpec project (a directory with tspconfig.yaml); set typespec-projects")
            return
        for proj in projects:
            where = os.path.join(self.cwd, proj)
            # The repository's own @typespec/compiler, run with the pinned Node.
            tsp, env = [self.tools.npx_bin(), "--no-install", "tsp"], self.tools.node_env()
            if not self.check_version(r, "compile", tsp, self.inp.tsp_version, cwd=where, env=env):
                continue
            rc, _ = self.sh([*tsp, "format", "--check", "**/*.tsp"], cwd=where, env=env)
            r.check(rc, "format", proj, "tsp-format", "tsp format --check found unformatted files")
            rc, _ = self.sh([*tsp, "compile", ".", "--warn-as-error"], cwd=where, env=env)
            r.check(rc, "compile", proj, "tsp-compile", "tsp compile --warn-as-error failed")
            conformance = self.inp.conformance or self.text("typespec", "conformance", "")
            if conformance:
                rc, _ = self.sh(conformance)
                r.check(rc, "conformance", proj, "conformance", f"conformance-command exited {rc}")
            elif e := self.allow.match(proj, "conformance-exempt"):
                r.allowed.append({"gate": "conformance", "path": proj, "rule": "conformance-exempt", "reason": e["reason"]})
                r.gate("conformance", "skip")
            else:
                r.fail(
                    "conformance",
                    proj,
                    "no-conformance",
                    "gate 10 is required: set conformance-command, or record conformance-exempt in the allow-file",
                )
        gen = self.inp.generate.get("typespec") or self.text("typespec", "generate", "")
        dirs = self.inp.generated["typespec"] or self.sub_globs("typespec", None, "generated")
        self.drift(r, "typespec", dirs, gen)

    def run_proto(self, r: KindResult) -> None:
        modules = (
            self.inp.paths["proto"]
            or self.spec("proto", "modules")
            or dirs_with(self.plan.head_files, "buf.yaml", self.plan.exclude)
        )
        modules = cp.str_list(modules, "buf-modules") if modules else []
        globs = self.plan.manifest.get("proto", {}).get("paths") or cp.DEFAULTS["proto"]["paths"]
        r.head_paths, r.base_paths = self.files(globs, "head"), self.files(globs, "base")
        base_modules = dirs_with(self.plan.base_files, "buf.yaml", self.plan.exclude)
        removed = [m for m in base_modules if m not in modules]
        for m in removed:
            self.apply_allow(r, "buf-breaking", m, [sc.Finding("schema-removed", "/", f"buf module {m} was removed")])
        if not modules and not removed:
            r.fail("buf-lint", "", "no-module", "no buf module (a directory with buf.yaml); set buf-modules")
            return
        buf = self.tools.path("buf")
        if not self.check_version(r, "buf-lint", [buf], self.tools.version("buf")):
            return
        top = cp.git_out("rev-parse", "--show-toplevel", cwd=self.cwd).strip()
        for mod in modules:
            where = os.path.join(self.cwd, mod)
            rc, _ = self.sh([buf, "format", "-d", "--exit-code"], cwd=where)
            r.check(rc, "buf-format", mod, "buf-format", "buf format found a diff")
            rc, _ = self.sh([buf, "lint"], cwd=where)
            r.check(rc, "buf-lint", mod, "buf-lint", "buf lint found issues")
            if self.plan.base and mod in base_modules:
                sub = os.path.relpath(where, top).replace(os.sep, "/")
                against = f"{os.path.join(top, '.git')}#ref={self.plan.base}" + ("" if sub == "." else f",subdir={sub}")
                rc, out = self.sh([buf, "breaking", "--against", against, "--error-format", "json"], cwd=where, capture=True)
                self.buf_findings(r, mod, rc, out)
            elif not self.plan.base:
                r.gate("buf-breaking", "skip")
                r.notes.append("buf breaking: no base on this event")
        gen = self.inp.generate.get("proto") or self.text("proto", "generate", "")
        dirs = self.inp.generated["proto"] or self.sub_globs("proto", None, "generated")
        if gen or dirs:
            cmds = (
                [gen]
                if gen
                else [
                    shlex.join([buf, "generate"]) + f" --template {shlex.quote(os.path.join(m, 'buf.gen.yaml'))} {shlex.quote(m)}"
                    for m in modules
                    if os.path.isfile(os.path.join(self.cwd, m, "buf.gen.yaml"))
                ]
            )
            for c in cmds[:-1]:
                rc, _ = self.sh(c)
                if rc:
                    r.fail("drift", "", "generate-failed", f"{c} exited {rc}")
            self.drift(r, "proto", dirs, cmds[-1] if cmds else "")

    def buf_findings(self, r: KindResult, mod: str, rc: int, out: str) -> None:
        if rc == 0:
            r.gate("buf-breaking", "pass")
            return
        found = False
        for line in out.splitlines():
            try:
                it = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(it, dict) or "type" not in it:
                continue
            found = True
            f = sc.Finding(it["type"], f"{it.get('path', '')}:{it.get('start_line', '')}", it.get("message", ""))
            self.apply_allow(r, "buf-breaking", mod, [f])
        if not found:
            r.fail("buf-breaking", mod, "buf-breaking-error", f"buf breaking exited {rc} without findings; see the log")

    def run_jsonrpc(self, r: KindResult) -> None:
        openrpc = self.sub_globs("jsonrpc", self.inp.openrpc, "openrpc")
        mcp = self.sub_globs("jsonrpc", self.inp.mcp, "mcp")
        test = self.inp.jsonrpc_test or self.text("jsonrpc", "test", "")
        if not (openrpc or mcp or test):
            openrpc = self.plan.manifest.get("jsonrpc", {}).get("paths", [])
        r.head_paths = self.files(openrpc + mcp, "head")
        r.base_paths = self.files(openrpc + mcp, "base")
        ran = False
        if openrpc:
            ran = True
            meta, dialect = openrpc_meta(self.scratch)
            js = self.tools.path("jsonschema")
            for path in self.files(openrpc, "head"):
                rc, _ = self.sh([js, "validate", "--resolve", dialect, meta, path])
                r.check(rc, "openrpc-meta", path, "openrpc-meta", "not a valid OpenRPC document")
            for pair in self.pairs(openrpc):
                if pair.status != "A":
                    base = load_any(self.base_text(pair.base), pair.base)
                    head = load_any(self.head_text(pair.head), pair.head) if pair.head else None
                    self.apply_allow(r, "compat", pair.base, cl.compare_openrpc(base, head))
        if mcp:
            ran = True
            for pair in self.pairs(mcp):
                if pair.status != "A":
                    base = load_any(self.base_text(pair.base), pair.base)
                    head = load_any(self.head_text(pair.head), pair.head) if pair.head else None
                    self.apply_allow(r, "mcp-snapshot", pair.base, cl.compare_mcp(base, head))
            r.gate("mcp-snapshot", "pass")
        if test:
            ran = True
            rc, _ = self.sh(test)
            r.check(rc, "stdio", "", "jsonrpc-test", f"jsonrpc-test-command exited {rc}")
        if not ran:
            r.fail("openrpc-meta", "", "nothing-to-check", "jsonrpc: set openrpc-paths, mcp-snapshots or jsonrpc-test-command")

    def cel_engines(self) -> list[str]:
        if self.inp.cel_engines is not None:
            return self.inp.cel_engines
        v = self.spec("cel", "engines", [])
        return cp.str_list(v, "contracts.kinds.cel.engines") if v else []

    def recipes(self) -> dict[str, str]:
        out = dict(CEL_RECIPES)
        manifest = self.spec("cel", "recipes", {})
        if not isinstance(manifest, dict):
            raise CiwfError("contracts.kinds.cel.recipes must be a mapping")
        out.update({k: str(v) for k, v in manifest.items()})
        out.update(self.inp.cel_recipes)
        unknown = set(out) - set(CEL_RECIPES)
        if unknown:
            raise CiwfError(f"cel-recipes: unknown steps {', '.join(sorted(unknown))}; known: {', '.join(CEL_RECIPES)}")
        return out

    def just(self) -> str:
        found = subprocess.run(["sh", "-c", "command -v just"], capture_output=True, text=True, check=False).stdout.strip()
        return found or self.tools.path("just")

    def run_cel(self, r: KindResult) -> None:
        recipes, just = self.recipes(), self.just()
        globs = self.plan.manifest.get("cel", {}).get("paths", [])
        r.head_paths, r.base_paths = self.files(globs, "head"), self.files(globs, "base")
        if self.inp.cel_engine:
            rc, _ = self.sh([just, recipes["suite"], self.inp.cel_engine]) if recipes["suite"] else (0, "")
            gate = f"suite:{self.inp.cel_engine}"
            r.check(rc, gate, "", "engine-suite", f"{recipes['suite']} {self.inp.cel_engine} exited {rc}")
            return
        if not self.cel_engines():
            r.fail(
                "engines",
                "",
                "no-engines",
                "cel: list the engines (cel-engines or contracts.kinds.cel.engines); a missing engine fails",
            )
        for step in ("drift", "check", "bundle", "conformance"):
            if not recipes[step]:
                r.gate(step, "skip")
                continue
            rc, _ = self.sh([just, recipes[step]])
            r.check(rc, step, "", f"cel-{step}", f"just {recipes[step]} exited {rc}")
        if recipes["cli-tests"]:
            env = dict(os.environ)
            if self.inp.cel_expr_version:
                try:
                    bindir = install_cel_expr(self.inp.cel_expr_version, self.tools, self.scratch)
                except CiwfError as exc:
                    r.fail("cli-tests", "", "cel-expr-verify", str(exc))
                    return
                env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
            rc, _ = self.sh([just, recipes["cli-tests"]], env=env)
            r.check(rc, "cli-tests", "", "cel-cli-tests", f"just {recipes['cli-tests']} exited {rc}")


def openrpc_meta(scratch: str) -> tuple[str, str]:
    """(meta-schema, its dialect) as draft-07 copies in scratch. The vendored files declare
    `https://meta.json-schema.tools/`, a draft-07 superset that Sourcemeta cannot resolve; the
    copies change only `$schema`, and the vendored files stay as published."""
    out = []
    for name in ("openrpc-meta-schema.json", "json-schema-tools-meta-schema.json"):
        with open(os.path.join(PRESETS, "schemas", name), encoding="utf-8") as f:
            doc = json.load(f)
        doc["$schema"] = "http://json-schema.org/draft-07/schema#"
        dst = os.path.join(scratch, "draft-07-" + name)
        with open(dst, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        out.append(dst)
    return out[0], out[1]


# --- cel-expr (business-rules-ci, install-cel-expr) ------------------------------------------------


def install_cel_expr(version: str, tools: Tools, scratch: str) -> str:
    """Download cel-expr, verify its checksum, cosign bundle and SLSA provenance, install it into a
    scratch bin directory and return that directory."""
    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    system = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system())
    if not machine or not system:
        raise CiwfError(f"cel-expr has no release for {platform.system()} {platform.machine()}")
    asset = f"cel-expr_{version}_{system}_{machine}.tar.gz"
    base = f"https://github.com/cel-expr/skills/releases/download/v{version}"
    work = os.path.join(scratch, "cel-expr")
    os.makedirs(work, exist_ok=True)
    for name in (asset, "checksums.txt", "checksums.txt.bundle", "multiple.intoto.jsonl"):
        try:
            urllib.request.urlretrieve(f"{base}/{name}", os.path.join(work, name))
        except OSError as exc:
            raise CiwfError(f"cel-expr download of {name} failed: {exc}") from exc
    identity = f"https://github.com/cel-expr/skills/.github/workflows/release.yml@refs/tags/v{version}"
    checks = [
        [tools.path("cosign"), "verify-blob", "checksums.txt", "--bundle", "checksums.txt.bundle", "--certificate-identity", identity,
         "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com"],
        [tools.path("slsa-verifier"), "verify-artifact", asset, "--provenance-path", "multiple.intoto.jsonl",
         "--source-uri", "github.com/cel-expr/skills", "--source-tag", f"v{version}"],
    ]  # fmt: skip
    for cmd in checks:
        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, check=False)
        if proc.returncode:
            raise CiwfError(f"cel-expr: {os.path.basename(cmd[0])} failed: {(proc.stderr or proc.stdout).strip()[-300:]}")
    import hashlib

    with open(os.path.join(work, asset), "rb") as f:
        got = hashlib.sha256(f.read()).hexdigest()
    with open(os.path.join(work, "checksums.txt"), encoding="utf-8") as f:
        want = next((line.split()[0] for line in f if line.strip().endswith(" " + asset)), "")
    if got != want:
        raise CiwfError(f"cel-expr: {asset} sha256 {got} does not match checksums.txt ({want or 'no line'})")
    bindir = os.path.join(work, "bin")
    os.makedirs(bindir, exist_ok=True)
    with tarfile.open(os.path.join(work, asset)) as tar:
        member = next((m for m in tar.getmembers() if os.path.basename(m.name) == "cel-expr" and m.isfile()), None)
        if member is None:
            raise CiwfError(f"cel-expr: {asset} has no cel-expr binary")
        member.name = "cel-expr"
        tar.extract(member, bindir, filter="data")
    os.chmod(os.path.join(bindir, "cel-expr"), 0o755)
    return bindir


# --- main -----------------------------------------------------------------------------------------


def summary(results: dict[str, dict], verdict: str, problems: list[str], base: str, why: str) -> str:
    lines = [f"### contracts: {verdict}", "", f"Base `{base[:12] or 'none'}` ({why}).", ""]
    lines += ["| Kind | Status | Gates | Base paths | Head paths |", "|---|---|---|---|---|"]
    for kind, r in results.items():
        gates = ", ".join(f"{g} {s}" for g, s in r["gates"].items())
        lines.append(f"| {kind} | {r['status']} | {gates} | {len(r['base_paths'])} | {len(r['head_paths'])} |")
    for p in problems:
        lines.append(f"\n**{p}**")
    for kind, r in results.items():
        for f in r["findings"]:
            lines.append(f"- `{kind}` {f['gate']} `{f['path'] or '-'}` {f['rule']}: {f['message']}")
        for a in r["allowed"]:
            lines.append(f"- `{kind}` allowed `{a['path']}` {a['rule']}: {a['reason']}")
    return "\n".join(lines)


def read_event() -> tuple[str, dict]:
    path = gha.env("GITHUB_EVENT_PATH")
    payload = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    return gha.env("GITHUB_EVENT_NAME"), payload


def main() -> int:
    inp = Inputs.from_env()
    cwd = os.path.abspath(gha.env("CIWF_WORKDIR") or os.environ.get("GITHUB_WORKSPACE") or os.getcwd())
    scratch = tempfile.mkdtemp(prefix="ciwf-contracts-", dir=os.environ.get("RUNNER_TEMP") or None)
    head_actual = cp.git_out("rev-parse", "HEAD", cwd=cwd).strip()
    head = inp.head_sha or head_actual
    if cp.verify_commit(head, cwd, "head") != head_actual:
        raise CiwfError(f"the checkout is at {head_actual[:12]}, not head-sha {head[:12]}; check out head-sha first")
    event, payload = read_event()
    if inp.base_sha in ("auto", ""):
        base, why = auto_base(event, payload, cwd)
        if not base:
            gha.annotate(
                "notice", f"contracts: no base on {event or 'this event'} ({why} not found); no breaking comparison runs"
            )
    else:
        base, why = inp.base_sha, "the base-sha input"
    if base:
        ensure_commit(base, cwd)
    plan = cp.compute(base, head, cwd, inp.lanes_file)
    if inp.exclude is not None:
        plan.exclude = inp.exclude
    problems: list[str] = []
    if inp.plan_digest and inp.plan_digest != plan.digest:
        problems.append(
            f"plan-mismatch: plan digest {inp.plan_digest[:12]}, recomputed {plan.digest[:12]} for {base[:12]}..{head[:12]}"
        )
    elif not inp.plan_digest:
        gha.annotate(
            "notice", "contracts: no plan-digest input; the plan is not cross-checked (pass plan's contracts-plan-digest)"
        )

    allow_path = os.path.join(cwd, inp.allow_file)
    allow_doc = load_any(open(allow_path, "rb").read(), inp.allow_file) if os.path.isfile(allow_path) else None  # noqa: SIM115
    allow = cl.load_allow(allow_doc, dt.datetime.now(dt.UTC).date())
    for note in allow.notes:
        gha.annotate("warning", note, file=inp.allow_file)
    problems += [f"allow-file: {e}" for e in allow.errors]

    run = Run(inp, cwd, scratch, plan, allow, Tools(scratch))
    if inp.cel_engine:
        kinds = ["cel"]
    elif inp.kinds is not None:
        kinds = inp.kinds
    else:
        kinds = sorted(set(plan.present) | set(inp.required), key=cp.KINDS.index)
    results: dict[str, dict] = {}
    if not problems or inp.cel_engine:
        for kind in kinds:
            r = KindResult()
            try:
                getattr(run, f"run_{kind}")(r)
            except (CiwfError, OSError, ValueError, subprocess.SubprocessError) as exc:
                # One kind's failure to run is reported as its error; the other kinds still run.
                r.gate("setup", "error")
                r.findings.append({"gate": "setup", "path": "", "rule": "error", "message": str(exc)})
            r.finish()
            results[kind] = r.as_dict()
    ran = [k for k, r in results.items() if r["status"] != "not run"]
    if not inp.cel_engine:
        problems += [f"required-not-run: {k}" for k in inp.required if k not in ran]
    verdict = "fail" if problems or any(r["status"] in ("fail", "error") for r in results.values()) else "pass"
    for p in problems:
        gha.annotate("error", p)
    for kind, r in results.items():
        for f in r["findings"]:
            gha.annotate("error", f"{kind} {f['gate']} {f['rule']}: {f['message']}", file=f["path"] or None)
    gha.write_outputs(
        {
            "verdict": verdict,
            "results": json.dumps(results, separators=(",", ":")),
            "required": json.dumps(inp.required),
            "ran": json.dumps(ran),
            "cel-engines": json.dumps(run.cel_engines() if "cel" in kinds and not inp.cel_engine else []),
            "problems": json.dumps(problems),
            "base-sha": base,
            "head-sha": head,
            "plan-digest": plan.digest,
        }
    )
    gha.write_summary(summary(results, verdict, problems, base, why))
    return 1 if verdict != "pass" and inp.enforce else 0


if __name__ == "__main__":
    gha.run_main(main)
