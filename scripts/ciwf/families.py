"""The tag-family table, `.github/release-families.yml` (design §6.8).

One strict full-match parser per family decides what a tag is. The push filter, ruleset and
environment patterns rendered from it are coarse filters that must admit every valid tag; `check`
proves that for each family's literal example. Everything that reads tags (classify,
release-candidate, release-provenance, rc-gate) goes through `Families.classify`.

    python -m ciwf.families check     # validate CIWF_FAMILIES_FILE; patterns and examples
    python -m ciwf.families classify  # CIWF_TAG -> outputs, or fail before any secret is used
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.globs import glob_match

N = r"(?:0|[1-9][0-9]*)"
RC_N = r"[1-9][0-9]*"
VERSION = rf"{N}\.{N}\.{N}"

RELEASE_KINDS = ("stable", "component", "crate")
RC_KINDS = ("rc", "rc-legacy")
OTHER_KINDS = ("plugin",)
KINDS = RELEASE_KINDS + RC_KINDS + OTHER_KINDS
# The RC channel each component may name per registry (design §8.5): the allowed values, the default first.
CHANNELS: dict[str, tuple[str, ...]] = {"pypi": ("none", "pypi-rc"), "npm": ("none", "next"), "crates": ("none",)}
SEMVER = re.compile(rf"^(?P<core>{VERSION})(?:-rc\.(?P<rc>{RC_N}))?$")


@dataclass(frozen=True)
class Family:
    component: str
    kind: str
    prefix: str
    parser: re.Pattern[str]
    example: str
    cut: bool
    push: str
    ruleset: str
    environment: str

    @property
    def is_rc(self) -> bool:
        return self.kind in RC_KINDS

    def tag(self, version: str, n: int | None = None) -> str:
        """The tag of `version` (and RC number `n`) in this family."""
        if self.kind == "rc":
            return f"{self.prefix}v{version}-rc.{n}"
        if self.kind == "rc-legacy":
            return f"rc/{self.prefix}v{version}-rc.{n}"
        return f"{self.prefix}v{version}"

    @property
    def ref_prefix(self) -> str:
        """The literal start of every tag in the family, for `git/matching-refs/tags/<prefix>`."""
        return ("rc/" if self.kind == "rc-legacy" else "") + self.prefix + "v"


@dataclass(frozen=True)
class Gate:
    id: str
    name: str
    evidence: bool


@dataclass(frozen=True)
class Component:
    name: str
    path: str
    require_rc: bool
    signing: str
    latest: bool
    families: tuple[Family, ...]
    required_gates: tuple[Gate, ...]
    optional_gates: tuple[Gate, ...]
    assets: str
    release_owned: tuple[dict[str, str], ...] = field(default=())
    channels: dict[str, str] = field(default_factory=lambda: {r: v[0] for r, v in CHANNELS.items()})

    def family(self, kind: str) -> Family | None:
        return next((f for f in self.families if f.kind == kind), None)

    def registry_targets(self, kind: str) -> dict[str, str]:
        """Where a tag of family `kind` publishes (design §8.3, §8.5): the PyPI environment, the npm
        dist-tag and whether crates.io takes it. A candidate goes only where the component names an
        RC channel; `none` means no publish."""
        if kind in RC_KINDS:
            return {
                "pypi-environment": self.channels["pypi"],
                "npm-dist-tag": self.channels["npm"],
                "crates": "none",
            }
        return {"pypi-environment": "pypi", "npm-dist-tag": "latest", "crates": "publish"}

    @property
    def rc_families(self) -> tuple[Family, ...]:
        return tuple(f for f in self.families if f.is_rc)

    @property
    def cut_family(self) -> Family | None:
        return next((f for f in self.rc_families if f.cut), None)


@dataclass(frozen=True)
class Parsed:
    tag: str
    component: str
    kind: str
    version: str
    rc: int | None

    @property
    def prerelease(self) -> bool:
        return self.kind in RC_KINDS

    def as_json(self) -> dict[str, Any]:
        return {"tag": self.tag, "component": self.component, "family": self.kind, "version": self.version, "rc": self.rc}


# The verdict job of ci-gate.yml, whose heavy-gate step stands in for heavy.job (docs/rc-gate.md#the-heavy-tier).
DEFAULT_FOLD_JOB = "ci-gate / verdict"


@dataclass(frozen=True)
class Heavy:
    """The repository's heavy tier, T3 (docs/test-tiers.md): `job` is the name of its gate job, as
    the Actions jobs API lists it in release.yml and in `workflow`, the PR workflow that runs the
    heavy tier on a release PR. `fold_job` is the ci-gate verdict job whose `heavy-gate` step stands
    in for `job` on a release PR when ci-gate.yml runs the heavy gate (`heavy-gate: true`)."""

    job: str
    workflow: str
    fold_job: str = DEFAULT_FOLD_JOB  # empty: no fold job

    @property
    def gate(self) -> Gate:
        return Gate(id="heavy", name=self.job, evidence=False)


@dataclass(frozen=True)
class Families:
    base_branch: str
    release_workflow: str
    config_file: str
    manifest_file: str
    release_head_ref: str
    immutable_releases: bool
    components: tuple[Component, ...]
    legacy: tuple[str, ...]
    heavy: Heavy | None = None

    def required_gates(self, comp: Component, prerelease: bool) -> tuple[Gate, ...]:
        """The gates a candidate run must pass (T3 rows 5-6): the component's own, and on a
        release candidate the heavy tier's gate, so a failed heavy job means no certificate."""
        gates = comp.required_gates
        if prerelease and self.heavy and all(g.name != self.heavy.job for g in gates):
            gates = (*gates, self.heavy.gate)
        return gates

    def component(self, name: str) -> Component:
        for c in self.components:
            if c.name == name:
                return c
        raise CiwfError(f"component '{name}' is not in the families file; add it under components")

    @property
    def all_families(self) -> list[Family]:
        return [f for c in self.components for f in c.families]

    def classify(self, tag: str) -> Parsed:
        """The one family whose parser fully matches `tag`; anything else is an error."""
        hits = []
        for fam in self.all_families:
            m = fam.parser.fullmatch(tag)
            if m:
                hits.append((fam, m))
        if not hits:
            legacy = next((p for p in self.legacy if tag.startswith(p)), None)
            if legacy:
                raise CiwfError(f"tag {tag} is a legacy tag ({legacy}*); legacy families get no new releases (design §6.8)")
            raise CiwfError(
                f"tag {tag} matches no tag family in the families file; delete it and create a tag in a listed family"
            )
        if len(hits) > 1:
            names = ", ".join(f"{f.component}/{f.kind}" for f, _ in hits)
            raise CiwfError(f"tag {tag} matches more than one family ({names}); make the parsers disjoint")
        fam, m = hits[0]
        if fam.kind in OTHER_KINDS:
            raise CiwfError(f"tag {tag} is a {fam.kind} tag, released by its own workflow, not by release.yml")
        groups = m.groupdict()
        rc = int(groups["rc"]) if groups.get("rc") else None
        if fam.is_rc and rc is None:
            raise CiwfError(f"family {fam.component}/{fam.kind} parser has no 'rc' group")
        return Parsed(tag=tag, component=fam.component, kind=fam.kind, version=groups["version"], rc=rc)

    def is_release_pr(self, repo: str, bot_login: str, pull: dict[str, Any]) -> bool:
        """The release-PR identity (T8 part C): a same-repo head, authored by the release App, on a
        release-please head ref. A fork PR is never a release PR."""
        head = pull.get("head") or {}
        return (
            (head.get("repo") or {}).get("full_name") == repo
            and (pull.get("user") or {}).get("login") == bot_login
            and glob_match(self.release_head_ref, head.get("ref", ""))
        )

    def try_classify(self, tag: str) -> Parsed | None:
        try:
            return self.classify(tag)
        except CiwfError:
            return None


# --- loading ---------------------------------------------------------------------------------


def _default_parser(kind: str, prefix: str) -> str:
    p = re.escape(prefix)
    if kind == "rc":
        return rf"^{p}v(?P<version>{VERSION})-rc\.(?P<rc>{RC_N})$"
    if kind == "rc-legacy":
        return rf"^rc/{p}v(?P<version>{VERSION})-rc\.(?P<rc>{RC_N})$"
    return rf"^{p}v(?P<version>{VERSION})$"


def _default_glob(kind: str, prefix: str) -> str:
    return ("rc/" if kind == "rc-legacy" else "") + f"{prefix}v[0-9]*"


def _example(kind: str, prefix: str) -> str:
    return {"rc": f"{prefix}v1.2.3-rc.4", "rc-legacy": f"rc/{prefix}v1.2.3-rc.4"}.get(kind, f"{prefix}v1.2.3")


def _gates(raw: Any, where: str) -> tuple[Gate, ...]:
    out = []
    for g in raw or []:
        if isinstance(g, str):
            g = {"id": g}
        if not isinstance(g, dict) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(g.get("id", ""))):
            raise CiwfError(f"{where}: each gate needs an id of lowercase letters, digits and dashes, not {g!r}")
        out.append(Gate(id=g["id"], name=str(g.get("name") or f"gate/{g['id']}"), evidence=bool(g.get("evidence", False))))
    return tuple(out)


def _channels(raw: Any, where: str) -> dict[str, str]:
    """`channels:` of a component: the RC channel per registry. Unset registries are `none`."""
    out = {registry: allowed[0] for registry, allowed in CHANNELS.items()}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise CiwfError(f"{where}.channels must be a mapping of registry to channel")
    for registry, value in raw.items():
        if registry not in CHANNELS:
            raise CiwfError(f"{where}.channels: unknown registry '{registry}'; use {', '.join(CHANNELS)}")
        if value is None or str(value) not in CHANNELS[registry]:
            allowed = ", ".join(CHANNELS[registry])
            raise CiwfError(f"{where}.channels.{registry} must be one of {allowed}, not '{value}'")
        out[registry] = str(value)
    return out


def parse(text: str, source: str = "release-families.yml") -> Families:
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise CiwfError(f"{source} is not valid YAML: {exc}") from None
    if not isinstance(data, dict) or data.get("version") != 1:
        raise CiwfError(f"{source}: set `version: 1` at the top")
    comps = []
    for i, c in enumerate(data.get("components") or []):
        where = f"{source}: components[{i}]"
        if not isinstance(c, dict) or not c.get("name"):
            raise CiwfError(f"{where} needs a name")
        name = str(c["name"])
        fams = []
        for j, f in enumerate(c.get("families") or []):
            kind = f.get("kind") if isinstance(f, dict) else None
            if kind not in KINDS:
                raise CiwfError(f"{where}.families[{j}]: kind must be one of {', '.join(KINDS)}")
            prefix = str(f.get("prefix", ""))
            explicit = f.get("parser")
            if explicit and not f.get("example"):
                raise CiwfError(f"{where}.families[{j}]: a custom parser needs a literal example")
            try:
                parser = re.compile(explicit or _default_parser(kind, prefix))
            except re.error as exc:
                raise CiwfError(f"{where}.families[{j}]: parser is not a valid regex: {exc}") from None
            if "version" not in parser.groupindex:
                raise CiwfError(f"{where}.families[{j}]: the parser needs a (?P<version>...) group")
            glob = str(f.get("push") or _default_glob(kind, prefix))
            fams.append(
                Family(
                    component=name,
                    kind=kind,
                    prefix=prefix,
                    parser=parser,
                    example=str(f.get("example") or _example(kind, prefix)),
                    cut=bool(f.get("cut", False)),
                    push="" if kind in OTHER_KINDS and not f.get("push") else glob,
                    ruleset=str(f.get("ruleset") or f"refs/tags/{glob}"),
                    environment=str(f.get("environment") or glob),
                )
            )
        if not fams:
            raise CiwfError(f"{where} lists no families")
        cuts = [f for f in fams if f.cut]
        if len(cuts) > 1 or any(not f.is_rc for f in cuts):
            raise CiwfError(f"{where}: mark at most one rc or rc-legacy family with cut: true")
        require_rc = c.get("require-rc", False)
        if not isinstance(require_rc, bool):
            raise CiwfError(f"{where}: require-rc must be true or false")
        if require_rc and not any(f.is_rc for f in fams):
            raise CiwfError(f"{where}: require-rc is true but the component has no rc family")
        signing = str(c.get("signing", "none"))
        if signing not in ("none", "required"):
            raise CiwfError(f"{where}: signing must be none or required")
        channels = _channels(c.get("channels"), where)
        gates = c.get("gates") or {}
        owned = tuple(
            {"file": str(o["file"]), "type": str(o.get("type", "json")), "path": str(o.get("path", ""))}
            for o in c.get("release-owned") or []
        )
        comps.append(
            Component(
                name=name,
                path=str(c.get("path", ".")),
                require_rc=require_rc,
                signing=signing,
                latest=bool(c.get("latest", str(c.get("path", ".")) == ".")),
                families=tuple(fams),
                required_gates=_gates(gates.get("required"), f"{where}.gates.required"),
                optional_gates=_gates(gates.get("optional"), f"{where}.gates.optional"),
                assets=str(c.get("assets") or f".github/release-assets/{name}.txt"),
                release_owned=owned,
                channels=channels,
            )
        )
    if not comps:
        raise CiwfError(f"{source} lists no components")
    if len({c.name for c in comps}) != len(comps):
        raise CiwfError(f"{source}: component names must be unique")
    pr = data.get("release-pr") or {}
    return Families(
        base_branch=str(data.get("base-branch", "main")),
        release_workflow=str(data.get("release-workflow", ".github/workflows/release.yml")),
        config_file=str(data.get("release-please-config", "release-please-config.json")),
        manifest_file=str(data.get("release-please-manifest", ".release-please-manifest.json")),
        release_head_ref=str(pr.get("head-ref", "release-please--*")),
        immutable_releases=data.get("immutable-releases", True) is not False,
        components=tuple(comps),
        legacy=tuple(str(x) for x in data.get("legacy") or []),
        heavy=_heavy(data["heavy"], source, comps) if "heavy" in data else None,
    )


def _heavy(raw: Any, source: str, comps: list[Component]) -> Heavy | None:
    """`heavy: {job, workflow, fold-job}` (docs/test-tiers.md); `{}` takes the defaults. Without the key
    the repository has no heavy tier. An empty `heavy:` is refused, so it never turns the gate off."""
    if not isinstance(raw, dict):
        raise CiwfError(f"{source}: heavy must be a mapping with job and workflow, or {{}} for the defaults")
    unknown = sorted(set(raw) - {"job", "workflow", "fold-job"})
    if unknown:
        raise CiwfError(f"{source}: heavy: unknown keys {', '.join(unknown)}; known: job, workflow, fold-job")
    job = str(raw.get("job") or "heavy / heavy-gate")
    fold_job = str(raw.get("fold-job") or "")
    if fold_job and fold_job == job:
        raise CiwfError(f"{source}: heavy.fold-job must differ from heavy.job, not both '{job}'")
    if not fold_job:
        # The default; a heavy.job that already names the verdict job (families files before fold-job) has no fold.
        fold_job = "" if job == DEFAULT_FOLD_JOB else DEFAULT_FOLD_JOB
    workflow = str(raw.get("workflow") or ".github/workflows/ci.yml")
    if not workflow.startswith(".github/workflows/") or not workflow.endswith((".yml", ".yaml")):
        raise CiwfError(f"{source}: heavy.workflow must be a file under .github/workflows/, not '{workflow}'")
    for c in comps:
        clash = [g for g in c.required_gates + c.optional_gates if g.id == "heavy" and g.name != job]
        if clash:
            raise CiwfError(f"{source}: component {c.name} has a gate id heavy named '{clash[0].name}'; heavy.job is '{job}'")
    return Heavy(job=job, workflow=workflow, fold_job=fold_job)


def load(path: str) -> Families:
    p = Path(path)
    if not p.is_file():
        raise CiwfError(f"families file {path} not found; add it (docs/release.md, 'The families file')")
    return parse(p.read_text(encoding="utf-8"), path)


# --- patterns --------------------------------------------------------------------------------


def check(fams: Families) -> list[str]:
    """Problems with the table: an example its own parser rejects, a pattern that misses it, or an
    example two parsers accept."""
    problems = []
    for fam in fams.all_families:
        label = f"{fam.component}/{fam.kind}"
        if not fam.parser.fullmatch(fam.example):
            problems.append(f"{label}: example {fam.example} does not match its parser")
        if fam.push and not glob_match(fam.push, fam.example):
            problems.append(f"{label}: push filter {fam.push} does not admit {fam.example}")
        if not glob_match(fam.ruleset, f"refs/tags/{fam.example}"):
            problems.append(f"{label}: ruleset pattern {fam.ruleset} does not match refs/tags/{fam.example}")
        if not glob_match(fam.environment, fam.example):
            problems.append(f"{label}: environment pattern {fam.environment} does not match {fam.example}")
        others = [f"{o.component}/{o.kind}" for o in fams.all_families if o is not fam and o.parser.fullmatch(fam.example)]
        if others:
            problems.append(f"{label}: example {fam.example} also matches {', '.join(others)}")
    return problems


def patterns(fams: Families) -> dict[str, list[str]]:
    push = sorted({f.push for f in fams.all_families if f.push})
    return {
        "push": push,
        "ruleset-create": sorted({f.ruleset for f in fams.all_families}),
        "ruleset-immutable": sorted({f.ruleset for f in fams.all_families} | {f"refs/tags/{p}*" for p in fams.legacy}),
        "environment": sorted({f.environment for f in fams.all_families if f.kind not in OTHER_KINDS}),
    }


def pep440(version: str) -> str:
    m = SEMVER.fullmatch(version)
    if not m:
        raise CiwfError(f"version {version} is not X.Y.Z or X.Y.Z-rc.N")
    return m["core"] + (f"rc{m['rc']}" if m["rc"] else "")


# --- commands --------------------------------------------------------------------------------


def cmd_check() -> int:
    fams = load(gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"))
    problems = check(fams)
    for p in problems:
        gha.annotate("error", p)
    gha.write_outputs({"patterns": json.dumps(patterns(fams))})
    return 1 if problems else 0


def cmd_classify() -> int:
    fams = load(gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"))
    tag = gha.env("CIWF_TAG")
    if not tag:
        raise CiwfError("tag is empty; run classify on a tag push or pass tag")
    parsed = fams.classify(tag)
    comp = fams.component(parsed.component)
    latest = comp.latest and not parsed.prerelease and parsed.kind == "stable"
    out = {
        "family": parsed.kind,
        "component": parsed.component,
        "version": parsed.version,
        "pep440": pep440(parsed.version if parsed.rc is None else f"{parsed.version}-rc.{parsed.rc}"),
        "stamp-version": parsed.version if parsed.rc is None else f"{parsed.version}-rc.{parsed.rc}",
        "rc": str(parsed.rc or ""),
        "prerelease": str(parsed.prerelease).lower(),
        "make-latest": str(latest).lower(),
        "require-rc": str(comp.require_rc).lower(),
        "signing": comp.signing,
        "classified": json.dumps(parsed.as_json()),
        **comp.registry_targets(parsed.kind),
    }
    gha.write_outputs(out)
    gha.write_summary(f"classify: `{tag}` is {parsed.component}/{parsed.kind} {out['stamp-version']}")
    return 0


COMMANDS = {"check": cmd_check, "classify": cmd_classify}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.families {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
