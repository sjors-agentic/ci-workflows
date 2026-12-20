"""release-publish: stage, verify and publish the GitHub release of one tag (design §6.9 steps 1-4,
§6.10). Every write uses the release App token, so the release is App-authored.

    python -m ciwf.publish stage    # create (RC) or adopt (stable, component) the App's unpublished
                                    # release, upload every final asset, then release-manifest.json
    python -m ciwf.publish verify   # pre-publication: download the staged bytes, check digests and
                                    # attestations, optional smoke; write gate evidence
    python -m ciwf.publish publish  # flip the draft to published; immutable from here (checked
                                    # when the families file has immutable-releases: true)
    python -m ciwf.publish public   # post-publication: unauthenticated download and digest check

Retries never re-upload a different file: an asset already on the release must have the local
digest, or the job stops for manual recovery. A published release is never edited.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any

from ciwf import gha
from ciwf.attest import SBOM_TYPES, SIDE, SLSA, ensure_dir, parse_json, read_bytes, sha256_file, write_bytes, write_text
from ciwf.candidate import load as load_families
from ciwf.candidate import read_record
from ciwf.certify import canonical
from ciwf.families import Parsed
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

MANIFEST = "release-manifest.json"
LOCAL_ONLY = ("attest-record.json", MANIFEST)
SIDE_ORDER = ((".spdx.json", ".cdx.json"), ("SHA256SUMS",), (".minisig", ".sig"))


def env_number(name: str, default: str, kind: type[int | float] = int) -> int:
    raw = gha.env(name, default) or default
    try:
        return int(kind(raw))
    except ValueError:
        raise CiwfError(f"{name.lower().removeprefix('ciwf_').replace('_', '-')} must be a number, not '{raw}'") from None


def upload_rank(name: str) -> int:
    """Assets first, then SBOMs, SHA256SUMS and signatures (§6.6 step 8)."""
    for i, group in enumerate(SIDE_ORDER, start=1):
        if any(name.endswith(s) or name == s for s in group):
            return i
    return 0


def expected_assets(text: str, values: dict[str, str]) -> list[str]:
    names = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            for k, v in values.items():
                line = line.replace("{" + k + "}", v)
            names.append(line)
    return sorted(names)


def local_assets(dist: str) -> list[str]:
    if not os.path.isdir(dist):
        raise CiwfError(f"dist-dir {dist} does not exist; download the final-* artifacts into it first")
    try:
        entries = os.listdir(dist)
    except OSError as exc:
        raise CiwfError(f"cannot list {dist}: {exc}") from None
    return sorted(n for n in entries if os.path.isfile(os.path.join(dist, n)) and n not in LOCAL_ONLY)


def is_side(name: str, checksums: str = "SHA256SUMS") -> bool:
    """SBOMs, the checksums file and signatures: files that describe a subject, not subjects."""
    return name.endswith(SIDE) or name == checksums


def required_types(entry: dict[str, Any]) -> list[str]:
    """The predicates a subject must carry: SLSA provenance, and the SBOM predicate of its
    recorded SBOM format. A subject with an SBOM path but no format is refused."""
    fmt = entry.get("sbom_format") or ""
    if entry.get("sbom_path") and fmt not in SBOM_TYPES:
        raise CiwfError(f"{entry.get('subject') or entry.get('name')}: SBOM {entry['sbom_path']} has no known format ({fmt!r})")
    return [SLSA] + ([SBOM_TYPES[fmt]] if fmt else [])


def missing_types(entry: dict[str, Any]) -> list[str]:
    have = set(entry.get("predicate_types") or [])
    return [t for t in required_types(entry) if t not in have]


def load_record(dist: str, local: list[str], attested: bool) -> tuple[dict[str, dict[str, Any]], str]:
    """attest-record.json by subject, and the checksums file name it records. With attestations
    on, every subject needs its SLSA predicate and the predicate of its SBOM format, so verify
    cannot pass an asset that was never attested."""
    path = os.path.join(dist, "attest-record.json")
    if not os.path.isfile(path):
        if attested:
            raise CiwfError(f"{path} is missing; run actions/attest on dist-dir first, or pass attestations: false")
        return {}, "SHA256SUMS"
    data = parse_json(read_bytes(path), path)
    record = {s["subject"]: s for s in data["subjects"]}
    checksums = str(data.get("checksums") or "SHA256SUMS")
    if attested:
        missing = {n: missing_types(record.get(n, {"subject": n})) for n in local if not is_side(n, checksums)}
        missing = {n: m for n, m in missing.items() if m}
        if missing:
            raise CiwfError(f"attest-record.json lacks attestations {missing}; attest every subject before staging")
    return record, checksums


def find_release(api: Api, tag: str) -> dict[str, Any] | None:
    """The release for `tag`, drafts included (the tag endpoint omits drafts)."""
    for rel in api.paginate("/repos/{repo}/releases"):
        if rel.get("tag_name") == tag:
            return rel
    return None


def asset_digest(api: Api, asset: dict[str, Any]) -> str:
    d = str(asset.get("digest") or "")
    if d.startswith("sha256:"):
        return d.removeprefix("sha256:")
    return hashlib.sha256(api.download(f"/repos/{{repo}}/releases/assets/{asset['id']}")).hexdigest()


class Ctx:
    def __init__(self) -> None:
        self.repo = gha.env("GITHUB_REPOSITORY")
        self.api = Api(gha.env("CIWF_TOKEN"), self.repo)
        ref = gha.env("CIWF_CONFIG_REF") or self.api.get("/repos/{repo}")["default_branch"]
        self.ref = ref
        self.fams, _ = load_families(self.api, ref, gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"))
        self.tag = gha.env("CIWF_TAG")
        if not self.tag:
            raise CiwfError("tag is empty; run on a tag push or pass tag")
        self.parsed: Parsed = self.fams.classify(self.tag)
        self.comp = self.fams.component(self.parsed.component)
        self.bot = gha.env("CIWF_BOT_LOGIN")
        if not self.bot:
            raise CiwfError("bot-login is empty; pass ${{ vars.RELEASE_APP_BOT_LOGIN }}")
        self.dist = gha.env("CIWF_DIST_DIR", "dist")

    @property
    def stamp_version(self) -> str:
        p = self.parsed
        return p.version if p.rc is None else f"{p.version}-rc.{p.rc}"

    def tag_sha(self) -> str:
        ref = self.api.get_or_none(f"/repos/{{repo}}/git/ref/tags/{self.tag}")
        if not ref:
            raise CiwfError(f"tag {self.tag} does not exist")
        obj = ref["object"]
        while obj["type"] == "tag":
            obj = self.api.get(f"/repos/{{repo}}/git/tags/{obj['sha']}")["object"]
        return obj["sha"]


def _release_for_stage(c: Ctx, sha: str) -> dict[str, Any]:
    create = gha.env("CIWF_CREATE", "auto")
    if create not in ("auto", "true", "false"):
        raise CiwfError("create-release must be auto, true or false")
    if create == "auto":
        create = "true" if c.parsed.prerelease else "false"
    rel = find_release(c.api, c.tag)
    if rel is None and create == "true":
        notes = gha.env("CIWF_NOTES") or f"Release candidate {c.tag} of {c.comp.name} {c.parsed.version}."
        if c.comp.signing == "none":
            notes += "\n\nUnsigned: no signature is claimed for these assets (design §7)."
        rel = c.api.send(
            "POST",
            "/repos/{repo}/releases",
            {
                "tag_name": c.tag,
                "name": c.tag,
                "body": notes,
                "draft": True,
                "prerelease": c.parsed.prerelease,
                "make_latest": "false",
            },
        )
    wait = env_number("CIWF_WAIT_DRAFT", "10")
    deadline = time.monotonic() + wait * 60
    while rel is None:
        # release-please creates the forced tag before the draft (§6.9 step 8).
        if time.monotonic() > deadline:
            raise CiwfError(
                f"no release for {c.tag} by {c.bot} after {wait:g} minutes; release-please creates it (draft: true). Never create a second one"
            )
        time.sleep(20)
        rel = find_release(c.api, c.tag)
    if (rel.get("author") or {}).get("login") != c.bot:
        raise CiwfError(
            f"the release for {c.tag} was created by {(rel.get('author') or {}).get('login')}, not {c.bot}; delete it and rerun"
        )
    if c.tag_sha() != sha:
        raise CiwfError(f"tag {c.tag} no longer points at {sha[:12]}")
    return rel


def cmd_stage() -> int:
    c = Ctx()
    sha = gha.env("GITHUB_SHA")
    local = local_assets(c.dist)
    assets_file = gha.env("CIWF_ASSETS_FILE") or c.comp.assets
    try:
        text = c.api.raw(f"/repos/{{repo}}/contents/{assets_file}", {"ref": c.ref}).decode("utf-8")
    except ApiError as exc:
        raise CiwfError(
            f"cannot read the asset manifest {assets_file} at {c.ref} ({exc}); list the expected asset names there"
        ) from None
    want = expected_assets(text, {"version": c.stamp_version, "tag": c.tag, "pep440": gha.env("CIWF_PEP440")})
    if want != local:
        raise CiwfError(
            f"asset-manifest: missing {sorted(set(want) - set(local))}, extra {sorted(set(local) - set(want))} (against {assets_file})"
        )
    rel = _release_for_stage(c, sha)
    record, checksums = load_record(c.dist, local, gha.env_bool("CIWF_ATTESTATIONS", True))
    digests = {n: sha256_file(os.path.join(c.dist, n)) for n in local}
    existing = {a["name"]: a for a in rel.get("assets", [])}
    if not rel.get("draft"):
        # A rerun after publication: compare, never edit.
        for n, d in digests.items():
            if n not in existing or asset_digest(c.api, existing[n]) != d:
                raise CiwfError(f"release {c.tag} is published and {n} differs from it; recover by hand, never --clobber")
        gha.annotate("notice", f"release {c.tag} is already published with these bytes; nothing to stage")
        gha.write_outputs({"release-id": str(rel["id"]), "release-url": rel["html_url"], "manifest-sha256": ""})
        return 0
    upload_url = rel["upload_url"].split("{", 1)[0]
    for n in sorted(local, key=lambda x: (upload_rank(x), x)):
        if n in existing:
            if asset_digest(c.api, existing[n]) != digests[n]:
                raise CiwfError(f"{n} on the draft differs from this run's file; stop: recover by hand, never --clobber (§6.10)")
            continue
        data = read_bytes(os.path.join(c.dist, n))
        c.api.upload(f"{upload_url}?{urllib.parse.urlencode({'name': n})}", data)
    extra = sorted(set(existing) - set(local) - {MANIFEST})
    if extra:
        raise CiwfError(f"the draft holds assets this run did not build: {extra}; delete them by hand")
    run_id, attempt = env_number("GITHUB_RUN_ID", "0"), env_number("GITHUB_RUN_ATTEMPT", "1")
    tree = c.api.get(f"/repos/{{repo}}/git/commits/{sha}")["tree"]["sha"]
    cut = read_record(c.api, c.tag) if c.parsed.prerelease else None
    manifest = {
        "family": c.parsed.kind,
        "component": c.comp.name,
        "version": c.parsed.version,
        "tag": c.tag,
        "sha": sha,
        "tree": tree,
        "release_pr_head": (cut or {}).get("head_sha", ""),
        "workflow_ref": gha.env("GITHUB_WORKFLOW_REF"),
        "run_id": run_id,
        "staged_attempt": attempt,
        "checksums": checksums,
        "assets": [
            {
                "name": n,
                "sha256": digests[n],
                "signed": gha.env_bool("CIWF_SIGNED", False),
                "sbom_path": record.get(n, {}).get("sbom_path", ""),
                "sbom_format": record.get(n, {}).get("sbom_format", ""),
                "predicate_types": record.get(n, {}).get("predicate_types", []),
            }
            for n in local
        ],
        "required_gates": [g.name for g in c.fams.required_gates(c.comp, c.parsed.prerelease)],
        "optional_gates": [g.name for g in c.comp.optional_gates],
    }
    if MANIFEST in existing:
        old = parse_json(c.api.download(f"/repos/{{repo}}/releases/assets/{existing[MANIFEST]['id']}"), MANIFEST)
        same = {k: v for k, v in old.items() if k not in ("staged_attempt", "workflow_ref")} == {
            k: v for k, v in manifest.items() if k not in ("staged_attempt", "workflow_ref")
        }
        if not same:
            raise CiwfError("the draft's release-manifest.json describes other assets; recover by hand")
        body = c.api.download(f"/repos/{{repo}}/releases/assets/{existing[MANIFEST]['id']}")
    else:
        body = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
        c.api.upload(f"{upload_url}?{urllib.parse.urlencode({'name': MANIFEST})}", body, "application/json")
    write_text(os.path.join(c.dist, MANIFEST), body.decode())
    mdigest = hashlib.sha256(body).hexdigest()
    gha.write_outputs({"release-id": str(rel["id"]), "release-url": rel["html_url"], "manifest-sha256": mdigest})
    gha.write_summary(
        f"release-publish stage: {len(local)} assets and {MANIFEST} (`{mdigest[:12]}`) on the unpublished release of `{c.tag}`"
    )
    return 0


def _job_id(api: Api) -> int:
    if gha.env("CIWF_JOB_ID"):
        return env_number("CIWF_JOB_ID", "0")
    run, attempt, runner = gha.env("GITHUB_RUN_ID"), gha.env("GITHUB_RUN_ATTEMPT", "1"), gha.env("RUNNER_NAME")
    reader = Api(gha.env("CIWF_READ_TOKEN"), api.repo) if gha.env("CIWF_READ_TOKEN") else api
    jobs = reader.get(f"/repos/{{repo}}/actions/runs/{run}/attempts/{attempt}/jobs", {"per_page": 100})["jobs"]
    mine = [j for j in jobs if j.get("status") == "in_progress" and j.get("runner_name") == runner]
    if len(mine) != 1:
        raise CiwfError("cannot identify this job in the jobs API; pass job-id")
    return int(mine[0]["id"])


def verify_attestations(c: Ctx, path: str, entry: dict[str, Any], sbom_dir: str) -> list[str]:
    problems = []
    signer = f"{c.repo}/{c.fams.release_workflow}"
    for ptype in required_types(entry):
        cmd = [
            "gh",
            "attestation",
            "verify",
            path,
            "--repo",
            c.repo,
            "--signer-workflow",
            signer,
            "--predicate-type",
            ptype,
            "--format",
            "json",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            problems.append(f"{entry['name']}: no verified {ptype} attestation ({res.stderr.strip()[:200]})")
            continue
        if "provenance" in ptype or not entry.get("sbom_path"):
            continue
        # Bind the SBOM: the verified statement's subject and predicate equal the shipped ones.
        try:
            results = json.loads(res.stdout)
            stmts = [r["verificationResult"]["statement"] for r in results]
            shipped = canonical(json.loads(read_bytes(os.path.join(sbom_dir, entry["sbom_path"]))))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            problems.append(f"{entry['name']}: cannot read the SBOM statement ({exc})")
            continue
        bound = any(
            canonical(s.get("predicate")) == shipped
            and any(d.get("digest", {}).get("sha256") == entry["sha256"] for d in s.get("subject", []))
            for s in stmts
        )
        if not bound:
            problems.append(f"{entry['name']}: no SBOM statement binds its digest to the shipped {entry['sbom_path']}")
    return problems


def check_attestations(c: Ctx, manifest: dict[str, Any], files_dir: str) -> list[str]:
    """Every subject in the manifest has predicate types, and each verifies on these bytes."""
    problems = []
    checksums = str(manifest.get("checksums") or "SHA256SUMS")
    for entry in manifest["assets"]:
        if is_side(entry["name"], checksums):
            continue
        try:
            missing = missing_types(entry)
        except CiwfError as exc:
            problems.append(str(exc))
            continue
        if missing:
            problems.append(f"{entry['name']}: the manifest records no {missing} attestation")
            continue
        problems += verify_attestations(c, os.path.join(files_dir, entry["name"]), entry, files_dir)
    return problems


def cmd_verify() -> int:
    c = Ctx()
    rel = find_release(c.api, c.tag)
    if not rel:
        raise CiwfError(f"no release for {c.tag}; run stage first")
    assets = {a["name"]: a for a in rel.get("assets", [])}
    if MANIFEST not in assets:
        raise CiwfError(f"the release of {c.tag} has no {MANIFEST}; run stage first")
    body = c.api.download(f"/repos/{{repo}}/releases/assets/{assets[MANIFEST]['id']}")
    manifest = parse_json(body, MANIFEST)
    out_dir = ensure_dir(gha.env("CIWF_STAGED_DIR") or os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-staged"))
    problems = []
    names = {a["name"] for a in manifest["assets"]}
    if set(assets) - {MANIFEST} != names:
        problems.append(f"release assets differ from the manifest: {sorted((set(assets) - {MANIFEST}) ^ names)}")
    for entry in manifest["assets"]:
        if entry["name"] not in assets:
            continue
        data = c.api.download(f"/repos/{{repo}}/releases/assets/{assets[entry['name']]['id']}")
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            problems.append(f"{entry['name']}: staged digest differs from the manifest")
        write_bytes(os.path.join(out_dir, entry["name"]), data)
    if gha.env_bool("CIWF_ATTESTATIONS", True):
        problems += check_attestations(c, manifest, out_dir)
    smoke = gha.env("CIWF_SMOKE_COMMAND")
    if not problems and smoke:
        env = dict(os.environ, CIWF_STAGED_DIR=out_dir, CIWF_VERSION=c.stamp_version)
        if gha.run(["bash", "-euo", "pipefail", "-c", smoke], env=env) != 0:
            problems.append("smoke-command failed on the staged bytes")
    for p in problems:
        gha.annotate("error", p)
    if problems:
        return 1
    out = {"staged-dir": out_dir, "manifest-sha256": hashlib.sha256(body).hexdigest(), "evidence": ""}
    gate = gha.env("CIWF_GATE")
    if gate:
        attempt = env_number("GITHUB_RUN_ATTEMPT", "1")
        ev = {
            "gate": gate,
            "job_id": _job_id(c.api),
            "run_attempt": attempt,
            "tag": c.tag,
            "sha": manifest["sha"],
            "manifest_sha256": out["manifest-sha256"],
        }
        ev_dir = ensure_dir(os.path.join(gha.env("RUNNER_TEMP", "/tmp"), f"ciwf-gate-evidence-{gate}"))
        write_text(os.path.join(ev_dir, "gate-evidence.json"), json.dumps(ev, indent=2))
        out["evidence"] = ev_dir
        out["evidence-name"] = f"gate-evidence-{gate}-a{attempt}"
    gha.write_outputs(out)
    gha.write_summary(f"release-publish verify: {len(manifest['assets'])} staged assets of `{c.tag}` match the manifest")
    return 0


def immutable_problem(rel: dict[str, Any]) -> str:
    """Why a published release breaks `immutable-releases: true`, or "" when it is immutable."""
    if rel.get("immutable") is True:
        return ""
    return (
        f"release {rel.get('tag_name')} is published but not immutable, and it stays mutable: "
        "immutability covers only releases published after the setting is on. Enable it "
        "(gh api -X PUT repos/{owner}/{repo}/immutable-releases) before the next release-publish "
        "run and release a new version, or set immutable-releases: false in the families file"
    )


def wait_immutable(api: Api, rel: dict[str, Any], tries: int = 3, delay: float = 2.0, sleep=time.sleep) -> dict[str, Any]:
    """Re-read a just-published release until it reports immutable, a few times at most."""
    for _ in range(tries):
        if rel.get("immutable") is True:
            return rel
        sleep(delay)
        rel = api.get(f"/repos/{{repo}}/releases/{rel['id']}")
    return rel


def cmd_publish() -> int:
    c = Ctx()
    rel = find_release(c.api, c.tag)
    if not rel:
        raise CiwfError(f"no release for {c.tag}; run stage first")
    if (rel.get("author") or {}).get("login") != c.bot:
        raise CiwfError(f"the release for {c.tag} was not created by {c.bot}")
    if MANIFEST not in {a["name"] for a in rel.get("assets", [])}:
        raise CiwfError(f"the release of {c.tag} has no {MANIFEST}; run stage first")
    if not rel.get("draft"):
        gha.annotate("notice", f"release {c.tag} is already published; left unchanged")
    else:
        latest = c.comp.latest and c.parsed.kind == "stable" and gha.env("CIWF_MAKE_LATEST", "auto") != "false"
        rel = c.api.send(
            "PATCH",
            f"/repos/{{repo}}/releases/{rel['id']}",
            {"draft": False, "prerelease": c.parsed.prerelease, "make_latest": str(latest).lower()},
        )
    if c.fams.immutable_releases:
        rel = wait_immutable(c.api, rel)
        problem = immutable_problem(rel)
        if problem:
            raise CiwfError(problem)
    gha.write_outputs({"release-url": rel["html_url"], "release-id": str(rel["id"])})
    gha.write_summary(f"release-publish: published {rel['html_url']}" + (" (prerelease)" if c.parsed.prerelease else ""))
    return 0


def cmd_public() -> int:
    c = Ctx()
    rel = c.api.get_or_none(f"/repos/{{repo}}/releases/tags/{c.tag}")
    if not rel:
        raise CiwfError(f"{c.tag} has no published release")
    by_name = {a["name"]: a for a in rel.get("assets", [])}
    if MANIFEST not in by_name:
        raise CiwfError(f"the release of {c.tag} has no {MANIFEST}")
    manifest = parse_json(_fetch(by_name[MANIFEST]["browser_download_url"]), MANIFEST)
    out_dir = ensure_dir(os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-public"))
    problems = []
    for e in manifest["assets"]:
        if e["name"] not in by_name:
            problems.append(f"{e['name']}: not on the published release")
            continue
        data = _fetch(by_name[e["name"]]["browser_download_url"])
        if hashlib.sha256(data).hexdigest() != e["sha256"]:
            problems.append(f"{e['name']}: public download differs from the manifest")
        write_bytes(os.path.join(out_dir, e["name"]), data)
    if not problems and gha.env_bool("CIWF_ATTESTATIONS", True):
        problems += check_attestations(c, manifest, out_dir)
    for p in problems:
        gha.annotate("error", p)
    if not problems:
        gha.write_summary(
            f"release-publish public: {len(manifest['assets'])} assets of `{c.tag}` download unauthenticated with the manifest digests"
        )
    return 1 if problems else 0


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "srobroek-ci-workflows"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


COMMANDS = {"stage": cmd_stage, "verify": cmd_verify, "publish": cmd_publish, "public": cmd_public}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.publish {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
