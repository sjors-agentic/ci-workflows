"""release-candidate: cut `vX.Y.Z-rc.N` on the head of the open release PR (design §6.3, §6.8).

    python -m ciwf.candidate resolve  # the release PR, its head and the component's version
    python -m ciwf.candidate cut      # allocate N and create the annotated tag with the App token

N is one more than the highest RC of that version across the component's RC families. The tag is
an annotated tag whose message records the release PR and its head when it was cut; that record
is the RC family's ancestry check in release-provenance (§6.8, history check 2). A duplicate ref
is refused by the API with 422, and the cut moves to N+1, up to three tries (§2.2 rev 3).
"""

from __future__ import annotations

import json
import sys

from ciwf import families as fam_mod
from ciwf import gha, t2
from ciwf.certify import Repo
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

TAG_RECORD = "ciwf-candidate/v1"


def load(api: Api, ref: str, families_file: str) -> tuple[fam_mod.Families, dict]:
    try:
        text = api.raw(f"/repos/{{repo}}/contents/{families_file}", {"ref": ref}).decode("utf-8")
    except ApiError as exc:
        raise CiwfError(f"cannot read {families_file} at {ref}: {exc}") from None
    fams = fam_mod.parse(text, families_file)
    try:
        config = json.loads(api.raw(f"/repos/{{repo}}/contents/{fams.config_file}", {"ref": ref}))
    except (ApiError, ValueError) as exc:
        raise CiwfError(f"cannot read {fams.config_file} at {ref}: {exc}") from None
    return fams, config


def highest_rc(repo: Repo, comp: fam_mod.Component, fams: fam_mod.Families, version: str) -> int:
    top = 0
    for fam in comp.rc_families:
        for tag in repo.tags_with_prefix(f"{fam.ref_prefix}{version}-rc."):
            parsed = fams.try_classify(tag)
            if parsed and parsed.component == comp.name and parsed.version == version and parsed.rc:
                top = max(top, parsed.rc)
    return top


def resolve(api: Api, fams: fam_mod.Families, config: dict, repo_name: str, bot: str, component: str, pr: str) -> dict:
    comp = fams.component(component) if component else (fams.components[0] if len(fams.components) == 1 else None)
    if comp is None:
        raise CiwfError("the families file lists several components; pass component")
    if not comp.rc_families:
        raise CiwfError(f"component {comp.name} has no rc family; add one to cut candidates")
    if pr:
        pull = api.get(f"/repos/{{repo}}/pulls/{int(pr)}")
    else:
        pulls = [
            p
            for p in api.paginate("/repos/{repo}/pulls", {"state": "open", "base": fams.base_branch})
            if fams.is_release_pr(repo_name, bot, p)
        ]
        if len(pulls) != 1:
            raise CiwfError(f"{len(pulls)} open release PRs; pass pr")
        pull = pulls[0]
    if pull.get("state") != "open" or not fams.is_release_pr(repo_name, bot, pull):
        raise CiwfError(
            f"#{pull['number']} is not an open release PR (author {bot}, head ref {fams.release_head_ref}); cut candidates only from the release PR"
        )
    repo = Repo(api)
    head, base = pull["head"]["sha"], pull["base"]["sha"]
    try:
        changed = t2.affected(repo.read, fams, config, repo.merge_base(base, head), head)
    except t2.Unresolved as exc:
        raise CiwfError(f"cannot read the release-owned fields: {exc}") from None
    if comp.name not in changed:
        raise CiwfError(
            f"release PR #{pull['number']} changes no release-owned field of {comp.name}; it does not release this component"
        )
    version = t2.version_at(repo.read, fams, comp, head)
    if not version or not fam_mod.SEMVER.fullmatch(version) or "-" in version:
        raise CiwfError(f"{comp.name} version at {head[:12]} is {version!r}, not X.Y.Z")
    return {
        "pr": str(pull["number"]),
        "sha": head,
        "base-sha": base,
        "version": version,
        "component": comp.name,
        "tree": repo.tree(head),
    }


def cut(api: Api, fams: fam_mod.Families, plan: dict, tries: int = 3) -> dict:
    comp = fams.component(plan["component"])
    fam = comp.cut_family or comp.rc_families[0]
    repo = Repo(api)
    n = highest_rc(repo, comp, fams, plan["version"]) + 1
    last: ApiError | None = None
    for _ in range(tries):
        tag = fam.tag(plan["version"], n)
        record = {
            "record": TAG_RECORD,
            "component": comp.name,
            "version": plan["version"],
            "release_pr": int(plan["pr"]),
            "head_sha": plan["sha"],
            "base_sha": plan["base-sha"],
        }
        obj = api.send(
            "POST",
            "/repos/{repo}/git/tags",
            {"tag": tag, "message": json.dumps(record, sort_keys=True), "object": plan["sha"], "type": "commit"},
        )
        try:
            api.send("POST", "/repos/{repo}/git/refs", {"ref": f"refs/tags/{tag}", "sha": obj["sha"]})
        except ApiError as exc:
            if exc.status != 422:
                raise
            last = exc
            n += 1
            continue
        return {"tag": tag, "n": str(n), "sha": plan["sha"], "version": plan["version"], "tree": plan["tree"], "pr": plan["pr"]}
    raise CiwfError(f"could not create an RC tag after {tries} tries ({last}); rerun the cut")


def read_record(api: Api, tag: str) -> dict | None:
    """The cut record of an RC tag, or None for a lightweight or foreign tag."""
    ref = api.get_or_none(f"/repos/{{repo}}/git/ref/tags/{tag}")
    if not ref or ref["object"]["type"] != "tag":
        return None
    obj = api.get(f"/repos/{{repo}}/git/tags/{ref['object']['sha']}")
    try:
        record = json.loads(obj.get("message", ""))
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("record") != TAG_RECORD:
        return None
    record["tagger"] = obj.get("tagger")
    record["object"] = obj.get("object", {}).get("sha")
    return record


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("resolve", "cut"):
        raise CiwfError("usage: python -m ciwf.candidate {resolve,cut}")
    repo_name = gha.env("GITHUB_REPOSITORY")
    api = Api(gha.env("CIWF_TOKEN"), repo_name)
    ref = gha.env("CIWF_CONFIG_REF") or api.get("/repos/{repo}")["default_branch"]
    fams, config = load(api, ref, gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"))
    bot = gha.env("CIWF_BOT_LOGIN")
    if not bot:
        raise CiwfError("bot-login is empty; pass ${{ vars.RELEASE_APP_BOT_LOGIN }}")
    plan = resolve(api, fams, config, repo_name, bot, gha.env("CIWF_COMPONENT"), gha.env("CIWF_PR"))
    if sys.argv[1] == "resolve":
        gha.write_outputs(plan)
        return 0
    if gha.env("CIWF_EXPECT_SHA") and gha.env("CIWF_EXPECT_SHA") != plan["sha"]:
        raise CiwfError(f"the release PR head moved from {gha.env('CIWF_EXPECT_SHA')[:12]} to {plan['sha'][:12]}; cut again")
    out = cut(api, fams, plan)
    gha.write_outputs(out)
    gha.write_summary(f"release-candidate: created `{out['tag']}` on `{out['sha'][:12]}` (release PR #{out['pr']})")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
