"""release-provenance: classify a tag and check it may be released (design §6.3 rule 5, §6.8).

    python -m ciwf.provenance classify    # the strict parser only; needs no secret
    python -m ciwf.provenance production  # ancestry per family, version at the SHA, and for a
                                          # require-rc stable tag a T8 `certified` candidate with
                                          # the tag's tree
    python -m ciwf.provenance rehearsal   # the shadow path: no certificate is read or written

Family ancestry: stable, component and crate tags must be ancestors of the base branch. An RC tag
must carry release-candidate's cut record, naming a release PR whose head was the tagged SHA.
"""

from __future__ import annotations

import json
import os
import sys

from ciwf import candidate as cand_mod
from ciwf import certify, gha, t2
from ciwf.families import RELEASE_KINDS, Families, Parsed, pep440
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError


def is_ancestor(api: Api, sha: str, branch: str) -> bool:
    cmp = api.get(f"/repos/{{repo}}/compare/{sha}...{branch}")
    return cmp.get("status") in ("ahead", "identical")


def stamp_version(p: Parsed) -> str:
    return p.version if p.rc is None else f"{p.version}-rc.{p.rc}"


def outputs(fams: Families, p: Parsed) -> dict[str, str]:
    comp = fams.component(p.component)
    sv = stamp_version(p)
    return {
        "family": p.kind,
        "component": p.component,
        "version": p.version,
        "stamp-version": sv,
        "pep440": pep440(sv),
        "rc": str(p.rc or ""),
        "prerelease": str(p.prerelease).lower(),
        "make-latest": str(comp.latest and p.kind == "stable").lower(),
        "require-rc": str(comp.require_rc).lower(),
        "signing": comp.signing,
    }


def check_version(g: certify.Gate, p: Parsed, sha: str) -> None:
    comp = g.fams.component(p.component)
    try:
        at = t2.version_at(g.repo.read, g.fams, comp, sha)
    except t2.Unresolved as exc:
        raise CiwfError(f"cannot read {comp.name}'s manifest version at {sha[:12]}: {exc}") from None
    if at != p.version:
        raise CiwfError(f"tag {p.tag} names version {p.version}, but {comp.name}'s manifest at {sha[:12]} says {at}")


def check_ancestry(g: certify.Gate, p: Parsed, sha: str) -> str:
    """History check 2 of §6.8; returns a one-line description of what held."""
    if p.kind in RELEASE_KINDS:
        if not is_ancestor(g.ro, sha, g.default_branch):
            raise CiwfError(f"{p.tag} ({sha[:12]}) is not an ancestor of {g.default_branch}; release only merged commits")
        return f"ancestor of {g.default_branch}"
    record = cand_mod.read_record(g.ro, p.tag)
    if not record:
        raise CiwfError(f"{p.tag} has no release-candidate cut record; cut RCs with release-candidate.yml, not by hand")
    if record.get("head_sha") != sha or record.get("component") != p.component or record.get("version") != p.version:
        raise CiwfError(
            f"{p.tag}'s cut record names {record.get('component')} {record.get('version')} at {str(record.get('head_sha'))[:12]}, not this tag"
        )
    return f"cut from release PR #{record.get('release_pr')} head {sha[:12]}"


def production(g: certify.Gate, p: Parsed, sha: str) -> dict[str, str]:
    check_version(g, p, sha)
    held = [check_ancestry(g, p, sha)]
    out = outputs(g.fams, p)
    out["tree"] = g.repo.tree(sha)
    out["candidate-tag"] = ""
    comp = g.fams.component(p.component)
    if p.kind in RELEASE_KINDS and comp.require_rc:
        cands = g.candidates_for(comp, p.version, out["tree"])
        good = sorted((c for c in cands if c.state == certify.A3), key=lambda c: c.tag)
        if not good:
            seen = ", ".join(f"{c.tag} {c.state}" for c in cands) or "none"
            raise CiwfError(
                f"no certified candidate of {comp.name} {p.version} has tree {out['tree'][:12]} (candidates: {seen}); cut a candidate first"
            )
        out["candidate-tag"] = good[-1].tag
        held.append(f"certified candidate {good[-1].tag}")
    gha.write_summary(f"release-provenance: `{p.tag}` {p.component}/{p.kind}: " + "; ".join(held))
    return out


def rehearsal(g: certify.Gate, p: Parsed, sha: str, legacy_workflow: str, out_dir: str) -> dict[str, str]:
    """The publish-disabled shadow (§6.8 rev 5-6). No certificate is consulted or created."""
    check_version(g, p, sha)
    held = [check_ancestry(g, p, sha)] if p.kind in RELEASE_KINDS else []
    out = outputs(g.fams, p)
    tree = g.repo.tree(sha)
    out["tree"] = tree
    evidence: dict = {"tag": p.tag, "tree": tree, "rehearsal_rc": "", "legacy_run_id": None, "checks": held}
    comp = g.fams.component(p.component)
    if p.kind in RELEASE_KINDS and comp.require_rc:
        if not legacy_workflow:
            raise CiwfError("rehearsal of a require-rc component needs legacy-workflow (the old handler's file name)")
        found = None
        for fam in comp.rc_families:
            for tag in sorted(g.repo.tags_with_prefix(f"{fam.ref_prefix}{p.version}-rc."), reverse=True):
                tsha = g.repo.tag_commit(tag)
                if tsha and g.repo.tree(tsha) == tree:
                    found = (tag, tsha)
                    break
            if found:
                break
        if not found:
            raise CiwfError(f"no legacy RC of {p.version} has tree {tree[:12]}")
        tag, tsha = found
        try:
            runs = g.ro.get(f"/repos/{{repo}}/actions/workflows/{legacy_workflow}/runs", {"head_sha": tsha, "status": "success"})[
                "workflow_runs"
            ]
        except ApiError as exc:
            if exc.status == 403:
                raise CiwfError("rehearsal needs actions: read to see the old handler's runs") from None
            raise
        runs = [r for r in runs if r.get("head_branch") == tag]
        if not runs:
            raise CiwfError(f"the old handler {legacy_workflow} has no successful run on {tag}")
        rel = g.ro.get_or_none(f"/repos/{{repo}}/releases/tags/{tag}")
        if not rel or rel.get("draft") or not rel.get("prerelease"):
            raise CiwfError(f"legacy RC {tag} has no published prerelease")
        evidence.update(rehearsal_rc=tag, legacy_run_id=runs[0]["id"], assets=sorted(a["name"] for a in rel.get("assets", [])))
        held.append(f"legacy RC {tag} run {runs[0]['id']}")
    path = os.path.join(out_dir, f"rehearsal-{p.component}-{p.tag.replace('/', '_')}.json")
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(evidence, f, indent=2, sort_keys=True)
    except OSError as exc:
        raise CiwfError(f"cannot write the rehearsal evidence to {path}: {exc}") from None
    out["rehearsal-file"] = path
    gha.write_summary(f"release-provenance (rehearsal): `{p.tag}`: " + ("; ".join(held) or "version checked"))
    return out


def main() -> int:
    modes = ("classify", "production", "rehearsal")
    if len(sys.argv) != 2 or sys.argv[1] not in modes:
        raise CiwfError(f"usage: python -m ciwf.provenance {{{','.join(modes)}}}")
    mode = sys.argv[1]
    tag = gha.env("CIWF_TAG")
    if not tag:
        raise CiwfError("tag is empty; run on a tag push or pass tag")
    g = certify.build_gate()
    parsed = g.fams.classify(tag)
    if mode == "classify":
        out = outputs(g.fams, parsed)
        gha.write_summary(f"classify: `{tag}` is {parsed.component}/{parsed.kind} {out['stamp-version']}")
    else:
        sha = g.repo.tag_commit(tag)
        if not sha:
            raise CiwfError(f"tag {tag} does not exist")
        expect = gha.env("CIWF_SHA")
        if expect and expect != sha:
            raise CiwfError(f"tag {tag} points at {sha[:12]}, not at this run's {expect[:12]}; the tag moved")
        if mode == "production":
            out = production(g, parsed, sha)
        else:
            out = rehearsal(g, parsed, sha, gha.env("CIWF_LEGACY_WORKFLOW"), gha.env("CIWF_OUT_DIR", "rehearsal"))
    out["classified"] = json.dumps(parsed.as_json())
    gha.write_outputs(out)
    return 0


if __name__ == "__main__":
    gha.run_main(main)
