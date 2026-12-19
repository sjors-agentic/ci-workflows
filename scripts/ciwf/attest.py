"""attest: SBOM per subject, SHA256SUMS, and the per-subject record (design §6.6).

    python -m ciwf.attest plan    # subjects, SBOMs through syft, SHA256SUMS, outputs for the
                                  # unrolled attest-sbom steps, attest-record.json
    python -m ciwf.attest record  # add the attestation outcome to attest-record.json

One SPDX JSON per final subject, written beside it as `<asset>.spdx.json`. A cargo-dist CycloneDX
file `<asset>.cdx.json` that already exists is used instead. syft runs through `mise exec`, so no
action uploads anything: nothing here writes to a release (§6.6 step 2, rev 6 finding 8).
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import subprocess
import sys

from ciwf import gha
from ciwf.gha import CiwfError

MAX_SUBJECTS = 32
SLSA = "https://slsa.dev/provenance/v1"
SBOM_TYPES = {"spdx": "https://spdx.dev/Document/v2.3", "cyclonedx": "https://cyclonedx.org/bom"}
SYFT = "aqua:anchore/syft@1.58.0"
SIDE = (".spdx.json", ".cdx.json", ".minisig", ".sig", ".intoto.jsonl")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError as exc:
        raise CiwfError(f"cannot read {path}: {exc}") from None
    return h.hexdigest()


def read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as exc:
        raise CiwfError(f"cannot read {path}: {exc}") from None


def write_bytes(path: str, data: bytes) -> None:
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise CiwfError(f"cannot write {path}: {exc}") from None


def ensure_dir(path: str) -> str:
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise CiwfError(f"cannot create {path}: {exc}") from None
    return path


def parse_json(data: bytes | str, what: str):
    try:
        return json.loads(data)
    except ValueError as exc:
        raise CiwfError(f"{what} is not valid JSON: {exc}") from None


def write_text(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as exc:
        raise CiwfError(f"cannot write {path}: {exc}") from None


def subjects(dist: str, pattern: str, checksums: str) -> list[str]:
    """Final assets under `dist` matching the glob, minus the side files this block writes."""
    names = set()
    for pat in pattern.split():
        for p in glob.glob(os.path.join(dist, pat)):
            if os.path.isfile(p):
                names.add(os.path.relpath(p, dist).replace(os.sep, "/"))
    out = sorted(
        n
        for n in names
        if not n.endswith(SIDE) and os.path.basename(n) not in (checksums, "release-manifest.json", "attest-record.json")
    )
    if not out:
        raise CiwfError(f"subjects '{pattern}' match no file in {dist}; download the final-* artifacts first")
    if any("/" in n for n in out):
        raise CiwfError("subjects must be files directly in dist-dir; release assets have no directories")
    if len(out) > MAX_SUBJECTS:
        raise CiwfError(f"{len(out)} subjects; attest takes at most {MAX_SUBJECTS} per call, so call it once per component")
    return out


def sbom(dist: str, name: str, mode: str, runner=subprocess.run) -> tuple[str, str]:
    """(sbom file name, format) for one subject; ('', '') when SBOMs are off."""
    if mode == "off":
        return "", ""
    cdx = f"{name}.cdx.json"
    if os.path.isfile(os.path.join(dist, cdx)):
        return cdx, "cyclonedx"
    out = f"{name}.spdx.json"
    cmd = [
        "mise",
        "exec",
        SYFT,
        "--",
        "syft",
        "scan",
        f"file:{os.path.join(dist, name)}",
        "-o",
        f"spdx-json={os.path.join(dist, out)}",
        "-q",
    ]
    rc = runner(cmd, check=False).returncode
    if rc != 0:
        raise CiwfError(f"syft failed on {name} (exit {rc}); attest needs mise on PATH: run setup-ci first")
    return out, "spdx"


def write_sums(dist: str, files: list[str], checksums: str) -> None:
    write_text(os.path.join(dist, checksums), "".join(f"{sha256_file(os.path.join(dist, n))}  {n}\n" for n in sorted(files)))


def cmd_plan() -> int:
    dist = gha.env("CIWF_DIST_DIR", "dist")
    checksums = gha.env("CIWF_CHECKSUMS_FILE", "SHA256SUMS")
    mode = gha.env("CIWF_SBOM", "per-subject")
    if mode not in ("per-subject", "off"):
        raise CiwfError("sbom must be per-subject or off")
    enabled = gha.env_bool("CIWF_ENABLED", True)
    names = subjects(dist, gha.env("CIWF_SUBJECTS", "*"), checksums)
    record = []
    for n in names:
        path, fmt = sbom(dist, n, mode)
        types = [SLSA] + ([SBOM_TYPES[fmt]] if fmt else [])
        record.append(
            {
                "subject": n,
                "digest": "sha256:" + sha256_file(os.path.join(dist, n)),
                "sbom_path": path,
                "sbom_format": fmt,
                "predicate_types": types if enabled else [],
            }
        )
    sums = names + [r["sbom_path"] for r in record if r["sbom_path"]]
    write_sums(dist, sums, checksums)
    write_text(
        os.path.join(dist, "attest-record.json"),
        json.dumps({"subjects": record, "checksums": checksums, "attested": enabled}, indent=2),
    )
    out = {
        "count": str(len(record)),
        "checksums": os.path.join(dist, checksums),
        "record": os.path.join(dist, "attest-record.json"),
    }
    out["sbom-paths"] = json.dumps([r["sbom_path"] for r in record if r["sbom_path"]])
    for i in range(1, MAX_SUBJECTS + 1):
        r = record[i - 1] if i <= len(record) and enabled and record[i - 1]["sbom_path"] else None
        out[f"subject-{i}"] = os.path.join(dist, r["subject"]) if r else ""
        out[f"sbom-{i}"] = os.path.join(dist, r["sbom_path"]) if r else ""
    gha.write_outputs(out)
    if not enabled:
        gha.annotate("notice", "attestations are off (attestations: false, design §17.4): SBOMs and SHA256SUMS are still written")
    lines = ["### attest", "", "| Subject | SBOM | Digest |", "|---|---|---|"]
    lines += [f"| `{r['subject']}` | {r['sbom_format'] or 'off'} | `{r['digest'][7:19]}` |" for r in record]
    gha.write_summary("\n".join(lines))
    return 0


COMMANDS = {"plan": cmd_plan}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.attest {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
