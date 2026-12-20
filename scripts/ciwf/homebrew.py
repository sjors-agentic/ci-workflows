"""publish-homebrew: render a formula or cask from release assets and open a PR on the tap (design §8.4).

    python -m ciwf.homebrew render    # template or cargo-dist formula + SHA256SUMS -> the tap file
    python -m ciwf.homebrew open-pr   # branch ciwf/<name>-<version>, the file, and a PR on the tap

Homebrew is stable only (§8.3): a prerelease tag is refused. `render` needs a GitHub-hosted Linux
runner, writes no secret and calls no API. `open-pr` uses the tap-scoped App token in CIWF_TOKEN and prints the plan only when
CIWF_DRY_RUN is true.
"""

from __future__ import annotations

import base64
import os
import re
import sys
import tempfile
import urllib.parse
from typing import Any

from ciwf import families, gha
from ciwf.families import SEMVER
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError
from ciwf.registry import parse_dry_run

KINDS = {"formula": "Formula", "cask": "Casks"}
NAME = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$")
PLACEHOLDER = re.compile(r"\{\{((?:[^{}]|\{version\})*)\}\}")
SUM_LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
URL_LINE = re.compile(r'^\s*url\s+"([^"]+)"', re.MULTILINE)
SHA_LINE = re.compile(r'^\s*sha256\s+"([0-9a-fA-F]{64})"', re.MULTILINE)
VERSION_LINE = re.compile(r'^\s*version\s+"([^"]+)"', re.MULTILINE)


# --- rendering -------------------------------------------------------------------------------


def read_text(path: str, what: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as exc:
        raise CiwfError(f"cannot read {what} {path}: {exc}") from None


def parse_sums(text: str, path: str) -> dict[str, str]:
    """`<sha256>  <name>` lines of a SHA256SUMS file, by name."""
    sums: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        m = SUM_LINE.match(line)
        if not m:
            raise CiwfError(f"{path}:{n}: not a '<sha256>  <name>' line")
        sums[m[2]] = m[1].lower()
    if not sums:
        raise CiwfError(f"{path} lists no assets")
    return sums


def resolve_version(tag: str, version: str, families_file: str) -> str:
    """The version to publish. A prerelease tag is an error; Homebrew gets stable releases only."""
    if not tag:
        raise CiwfError("tag is empty; pass the stable release tag")
    prerelease = tag.startswith("rc/") or "-" in tag
    if families_file and os.path.isfile(families_file):
        parsed = families.load(families_file).classify(tag)
        prerelease = parsed.prerelease
        found = parsed.version
    else:
        m = SEMVER.fullmatch(tag.removeprefix("v"))
        if not m:
            if prerelease:
                raise CiwfError(f"tag {tag} is a prerelease; Homebrew gets stable releases only (design §8.3)")
            raise CiwfError(f"tag {tag} is not vX.Y.Z; pass version, or a families-file that classifies it")
        prerelease = prerelease or m["rc"] is not None
        found = m["core"]
    if prerelease:
        raise CiwfError(f"tag {tag} is a prerelease; Homebrew gets stable releases only (design §8.3)")
    return version or found


def expand(template: str, version: str, tag: str, base_url: str, sums: dict[str, str]) -> str:
    def asset_of(raw: str) -> str:
        name = raw.replace("{version}", version)
        if name not in sums:
            raise CiwfError(f"asset {name} is not in the checksums file; it lists {', '.join(sorted(sums))}")
        return name

    def repl(m: re.Match[str]) -> str:
        body = m[1].strip()
        key, _, arg = body.partition(":")
        if key == "version" and not arg:
            return version
        if key == "tag" and not arg:
            return tag
        if key == "url" and arg:
            return f"{base_url}/{urllib.parse.quote(asset_of(arg.strip()))}"
        if key == "sha256" and arg:
            return sums[asset_of(arg.strip())]
        raise CiwfError(
            f"unknown placeholder {m[0]}; use {{{{version}}}}, {{{{tag}}}}, {{{{url:<asset>}}}} or {{{{sha256:<asset>}}}}"
        )

    return PLACEHOLDER.sub(repl, template)


def check_formula(text: str, version: str, tag: str, sums: dict[str, str], path: str) -> None:
    """A cargo-dist formula is used as is; its version, URLs and digests must agree with the release."""
    for m in VERSION_LINE.finditer(text):
        if m[1] != version:
            raise CiwfError(f"{path} says version {m[1]}, the release is {version}")
    urls = list(URL_LINE.finditer(text))
    if not urls:
        raise CiwfError(f"{path} has no url line; pass a formula that cargo-dist generated")
    for i, u in enumerate(urls):
        end = urls[i + 1].start() if i + 1 < len(urls) else len(text)
        asset = urllib.parse.unquote(u[1].rstrip("/").rsplit("/", 1)[-1])
        if f"/{tag}/" not in u[1] and version not in u[1]:
            raise CiwfError(f"{path}: url {u[1]} names neither tag {tag} nor version {version}")
        if asset not in sums:
            raise CiwfError(f"{path}: url asset {asset} is not in the checksums file")
        sha = SHA_LINE.search(text, u.end(), end)
        if not sha:
            raise CiwfError(f"{path}: url {u[1]} has no sha256 line after it")
        if sha[1].lower() != sums[asset]:
            raise CiwfError(f"{path}: sha256 of {asset} is {sha[1].lower()}, the checksums file says {sums[asset]}")


def render(
    kind: str,
    name: str,
    template: str,
    formula_file: str,
    checksums: str,
    tag: str,
    version: str,
    base_url: str,
    repo: str,
    families_file: str,
) -> tuple[str, str, str]:
    """(file text, tap path, version)."""
    if kind not in KINDS:
        raise CiwfError(f"kind must be formula or cask, not '{kind}'")
    if not NAME.fullmatch(name):
        raise CiwfError(f"name '{name}' is not a Homebrew name (lower case letters, digits and ._+@-)")
    if not template and not formula_file:
        raise CiwfError(
            "pass template (a formula or cask with {{...}} placeholders) or formula-file (a cargo-dist formula); both are empty"
        )
    if template and formula_file:
        raise CiwfError("pass template or formula-file, not both")
    if formula_file and kind != "formula":
        raise CiwfError("formula-file is for kind formula; a cask needs template")
    version = resolve_version(tag, version, families_file)
    sums = parse_sums(read_text(checksums, "checksums"), checksums)
    if formula_file:
        text = read_text(formula_file, "formula-file")
        check_formula(text, version, tag, sums, formula_file)
    else:
        if not base_url:
            if not repo:
                raise CiwfError("base-url is empty and GITHUB_REPOSITORY is unset; pass base-url")
            base_url = f"https://github.com/{repo}/releases/download/{tag}"
        text = expand(read_text(template, "template"), version, tag, base_url.rstrip("/"), sums)
    return text, f"{KINDS[kind]}/{name}.rb", version


def require_hosted() -> None:
    """The App key and the tap token stay on GitHub-hosted Linux runners (design §8.1); fail closed."""
    env, os_name = gha.env("CIWF_RUNNER_ENVIRONMENT"), gha.env("CIWF_RUNNER_OS")
    if env != "github-hosted" or os_name != "Linux":
        raise CiwfError(
            f"publish-homebrew must run on a GitHub-hosted Linux runner, this one is {env or 'unknown'} / {os_name or 'unknown'}; "
            "set runs-on: ubuntu-latest on this job"
        )


TAP = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


def cmd_render() -> int:
    tap = TAP.fullmatch(gha.env("CIWF_TAP"))
    if not tap:
        raise CiwfError(f"tap must be owner/repo, not '{gha.env('CIWF_TAP')}'")
    require_hosted()
    dry_run = parse_dry_run()
    text, tap_path, version = render(
        gha.env("CIWF_KIND"),
        gha.env("CIWF_NAME"),
        gha.env("CIWF_TEMPLATE"),
        gha.env("CIWF_FORMULA_FILE"),
        gha.env("CIWF_CHECKSUMS", "dist/SHA256SUMS"),
        gha.env("CIWF_TAG"),
        gha.env("CIWF_VERSION"),
        gha.env("CIWF_BASE_URL"),
        gha.env("GITHUB_REPOSITORY"),
        gha.env("CIWF_FAMILIES_FILE"),
    )
    out_dir = gha.env("CIWF_OUT_DIR") or os.path.join(gha.env("RUNNER_TEMP") or tempfile.gettempdir(), "ciwf-homebrew")
    path = os.path.join(out_dir, tap_path)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    except OSError as exc:
        raise CiwfError(f"cannot write {path}: {exc}") from None
    print(f"rendered {tap_path} for version {version}")
    gha.write_outputs(
        {
            "file": path,
            "tap-path": tap_path,
            "version": version,
            "tap-owner": tap[1],
            "tap-repo": tap[2],
            "dry-run": str(dry_run).lower(),
        }
    )
    return 0


# --- the tap PR ------------------------------------------------------------------------------


def branch_for(name: str, version: str) -> str:
    return f"ciwf/{name}-{version}"


def file_on(api: Api, tap_path: str, ref: str) -> tuple[str, bytes] | None:
    """(blob sha, bytes) of the tap file at ref, or None."""
    quoted = urllib.parse.quote(tap_path)
    data = api.get_or_none(f"/repos/{{repo}}/contents/{quoted}", {"ref": ref})
    if not data:
        return None
    if not isinstance(data, dict) or data.get("type", "file") != "file":
        raise CiwfError(f"{tap_path} on {ref} is not a file")
    return data["sha"], base64.b64decode(data.get("content", ""))


def open_pr(api: Api, tap_path: str, content: bytes, name: str, version: str, auto_merge: bool) -> str:
    """The URL of the PR that carries `content` to the tap, or "" when the tap already has it."""
    default = api.get("/repos/{repo}")["default_branch"]
    base = file_on(api, tap_path, default)
    if base and base[1] == content:
        gha.annotate("notice", f"{api.repo}@{default} already has this {tap_path}; no PR is needed")
        return ""
    branch = branch_for(name, version)
    ref = api.get_or_none(f"/repos/{{repo}}/git/ref/heads/{branch}")
    existing: tuple[str, bytes] | None = None
    if ref is None:
        head = api.get(f"/repos/{{repo}}/git/ref/heads/{default}")["object"]["sha"]
        api.send("POST", "/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": head})
        existing = base
    else:
        existing = file_on(api, tap_path, branch)
        have = existing[1] if existing else None
        if have != content and have != (base[1] if base else None):
            raise CiwfError(
                f"branch {branch} on {api.repo} already holds a different {tap_path}; close its PR and delete the branch, "
                "or merge it, then re-run"
            )
    if existing is None or existing[1] != content:
        body: dict[str, Any] = {
            "message": f"{name} {version}",
            "content": base64.b64encode(content).decode("ascii"),
            "branch": branch,
        }
        if existing:
            body["sha"] = existing[0]
        api.send("PUT", f"/repos/{{repo}}/contents/{urllib.parse.quote(tap_path)}", body)
    owner = api.repo.split("/", 1)[0]
    pulls = list(api.paginate("/repos/{repo}/pulls", {"state": "open", "head": f"{owner}:{branch}"}))
    pull = next((p for p in pulls if (p.get("head") or {}).get("ref") == branch), None)
    if pull is None:
        run_url = ""
        if gha.env("GITHUB_SERVER_URL") and gha.env("GITHUB_REPOSITORY") and gha.env("GITHUB_RUN_ID"):
            run_url = f"{gha.env('GITHUB_SERVER_URL')}/{gha.env('GITHUB_REPOSITORY')}/actions/runs/{gha.env('GITHUB_RUN_ID')}"
        pull = api.send(
            "POST",
            "/repos/{repo}/pulls",
            {
                "title": f"{name} {version}",
                "head": branch,
                "base": default,
                "body": f"Rendered by sjors-agentic/ci-workflows publish-homebrew{f' in {run_url}' if run_url else ''}.",
            },
        )
    if auto_merge:
        enable_auto_merge(api, pull)
    return pull["html_url"]


def enable_auto_merge(api: Api, pull: dict[str, Any]) -> None:
    query = (
        "mutation($id: ID!) { enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) "
        "{ pullRequest { number } } }"
    )
    try:
        api.graphql(query, {"id": pull["node_id"]})
    except ApiError as exc:
        gha.annotate(
            "warning",
            f"auto-merge was not enabled on {pull['html_url']} ({exc}); allow auto-merge and a branch rule on the tap, or merge by hand",
        )


def cmd_open_pr() -> int:
    tap = gha.env("CIWF_TAP")
    path = gha.env("CIWF_FILE")
    tap_path = gha.env("CIWF_TAP_PATH")
    name = gha.env("CIWF_NAME")
    version = gha.env("CIWF_VERSION")
    if not (path and tap_path and name and version):
        raise CiwfError("open-pr needs the render outputs: file, tap-path, name and version")
    if not TAP.fullmatch(tap):
        raise CiwfError(f"tap must be owner/repo, not '{tap}'")
    auto_merge = gha.env_bool("CIWF_AUTO_MERGE")
    try:
        with open(path, "rb") as f:
            content = f.read()
    except OSError as exc:
        raise CiwfError(f"cannot read {path}: {exc}") from None
    branch = branch_for(name, version)
    if parse_dry_run():
        print(content.decode("utf-8", "replace"), end="")
        print(
            f"dry-run: would open a PR '{name} {version}' on {tap}: branch {branch}, file {tap_path}, auto-merge {str(auto_merge).lower()}"
        )
        gha.write_outputs({"pr-url": ""})
        return 0
    token = gha.env("CIWF_TOKEN")
    if not token:
        raise CiwfError("token is empty; pass the tap App token (CIWF_TOKEN)")
    api = Api(token, tap)
    try:
        url = open_pr(api, tap_path, content, name, version, auto_merge)
    except ApiError as exc:
        raise CiwfError(
            f"the tap API call failed: {exc}; check that the App is installed on {tap} with contents and pull requests write"
        ) from None
    if url:
        gha.write_summary(f"publish-homebrew: {name} {version}: {url}")
    gha.write_outputs({"pr-url": url})
    return 0


COMMANDS = {"render": cmd_render, "open-pr": cmd_open_pr}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.homebrew {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
