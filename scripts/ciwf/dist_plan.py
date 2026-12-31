"""actions/dist-plan: check the pinned dist version, the generated files and `dist plan` (README.md beside the action).

python -m ciwf.dist_plan check
    Runs in the cargo workspace, before dist is installed. Fails unless the runner is Linux x64 (the one
    archive `dist-sha256` pins), `dist-version` is X.Y.Z, `dist-sha256` is 64 lowercase hex digits, and
    `dist-version` equals `cargo-dist-version` in dist-workspace.toml. Writes `tag`: the `tag` input, else,
    when the `path` input is set, `v` + that entry of .release-please-manifest.json at the repository root,
    else nothing. Fails on a `tag` input with a line break, and on a manifest entry that is not X.Y.Z[-pre].
python -m ciwf.dist_plan generate_check
    Runs `dist generate --check` in the cargo workspace. Fails when a generated file, such as release.yml, is
    not what the installed dist writes.
python -m ciwf.dist_plan plan
    Runs `dist plan [--tag <tag>] --output-format=json` in the cargo workspace and writes its stdout to
    CIWF_PLAN_FILE. Fails on a non-zero exit, output that is not a JSON object, or, with a tag, another
    announcement tag. Writes `plan-file` and `artifacts`, the planned artifact names.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from ciwf import gha
from ciwf.gha import CiwfError

WORKSPACE_FILE = "dist-workspace.toml"
MANIFEST_FILE = ".release-please-manifest.json"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
SHA256 = re.compile(r"[0-9a-f]{64}")


def workspace_dist_version(directory: Path) -> str:
    """`cargo-dist-version` from the [dist] table of dist-workspace.toml in `directory`."""
    path = directory / WORKSPACE_FILE
    if not path.is_file():
        raise CiwfError(
            f"no {WORKSPACE_FILE} in {directory}; dist-plan reads cargo-dist-version from it, so set working-directory"
        )
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise CiwfError(f"{path} is not valid TOML: {exc}") from exc
    pinned = data.get("dist", {}).get("cargo-dist-version")
    if not isinstance(pinned, str) or not pinned:
        raise CiwfError(f"{path} sets no [dist] cargo-dist-version; pin the dist version there")
    return pinned


def manifest_tag(path_key: str) -> str:
    manifest = Path(gha.env("GITHUB_WORKSPACE", ".")) / MANIFEST_FILE
    if not manifest.is_file():
        raise CiwfError(f"path is set but there is no {MANIFEST_FILE} at the repository root; pass tag, or neither")
    try:
        versions = json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CiwfError(f"{MANIFEST_FILE} is not valid JSON: {exc}") from exc
    version = versions.get(path_key) if isinstance(versions, dict) else None
    if not isinstance(version, str) or not version:
        raise CiwfError(
            f"{MANIFEST_FILE} has no entry for path '{path_key}'; set path to the package's manifest key, or pass tag"
        )
    if not VERSION.fullmatch(version):
        raise CiwfError(f"{MANIFEST_FILE} entry for path '{path_key}' is not a version such as 1.2.3: {version!r}")
    return f"v{version}"


def cmd_check() -> int:
    runner = (gha.env("CIWF_RUNNER_OS"), gha.env("CIWF_RUNNER_ARCH"))
    if runner != ("Linux", "X64"):
        raise CiwfError(
            f"dist-plan installs the x86_64-unknown-linux-gnu dist archive, so it runs on Linux x64 only, "
            f"not {runner[0]} {runner[1]}; run the job on ubuntu-latest"
        )
    version = gha.env("CIWF_DIST_VERSION")
    if not VERSION.fullmatch(version):
        raise CiwfError(f"dist-version must be a dist release version such as 0.34.0, not '{version}'")
    sha = gha.env("CIWF_DIST_SHA256")
    if not SHA256.fullmatch(sha):
        raise CiwfError(f"dist-sha256 must be the 64 lowercase hex digits of the archive's sha256, not '{sha}'")
    pinned = workspace_dist_version(Path.cwd())
    if pinned != version:
        raise CiwfError(
            f"dist-version is {version}, but {WORKSPACE_FILE} pins cargo-dist-version {pinned}; "
            "change both in the same commit, with the dist-sha256 of that release's archive"
        )
    explicit = gha.env_raw("CIWF_TAG")
    if "\r" in explicit or "\n" in explicit:
        raise CiwfError(f"tag must be one line, but it has a line break: {explicit!r}")
    path_key = gha.env("CIWF_PATH")
    tag = explicit.strip() or (manifest_tag(path_key) if path_key else "")
    gha.write_outputs({"tag": tag})
    return 0


def cmd_generate_check() -> int:
    cmd = ["dist", "generate", "--check"]
    try:
        rc = subprocess.run(cmd, check=False).returncode
    except FileNotFoundError:
        rc = 127
    if rc != 0:
        raise CiwfError(
            f"{' '.join(cmd)} failed (exit {rc}); dist's error is above. For out of date contents, run "
            "`dist generate` with the pinned dist version and commit its output"
        )
    return 0


def cmd_plan() -> int:
    tag = gha.env("CIWF_TAG")
    plan_file = Path(gha.env("CIWF_PLAN_FILE"))
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["dist", "plan", *(["--tag", tag] if tag else []), "--output-format=json"]
    try:
        done = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=False)
        rc, text = done.returncode, done.stdout
    except FileNotFoundError:
        rc, text = 127, ""
    if rc != 0:
        raise CiwfError(f"{' '.join(cmd)} failed (exit {rc}); dist's error is above")
    try:
        plan = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"{' '.join(cmd)} printed no JSON: {exc}") from exc
    if not isinstance(plan, dict):
        raise CiwfError(f"{' '.join(cmd)} printed JSON that is not an object")
    announced = plan.get("announcement_tag")
    if tag and announced != tag:
        raise CiwfError(f"dist plans announcement tag {announced}, not {tag}; check the tag and the package versions")
    plan_file.write_text(text, encoding="utf-8")
    artifacts = sorted(plan.get("artifacts") or {})
    releases = [f"{r.get('app_name')} {r.get('app_version')}" for r in plan.get("releases") or []]
    gha.write_outputs({"plan-file": str(plan_file), "artifacts": json.dumps(artifacts)})
    gha.write_summary(
        f"dist plan {tag or 'of the workspace'}: {', '.join(releases) or 'no release'}; {len(artifacts)} artifacts\n\n"
        + "\n".join(f"- `{a}`" for a in artifacts)
    )
    return 0


COMMANDS = {"check": cmd_check, "generate_check": cmd_generate_check, "plan": cmd_plan}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.dist_plan {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
