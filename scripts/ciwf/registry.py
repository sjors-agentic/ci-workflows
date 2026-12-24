"""Registry publish helpers behind actions/publish-pypi, publish-npm and publish-crates (design §8).

    python -m ciwf.registry guard          # hosted Linux runner only (§8.1)
    python -m ciwf.registry channel        # tag + families file + registry -> channel, environment, dist-tag
    python -m ciwf.registry pypi-verify    # dist-dir holds exactly the declared wheels and sdists, metadata matches
    python -m ciwf.registry npm-check      # npm >= 11.5.1 and Node >= 22.14.0
    python -m ciwf.registry npm-publish    # npm publish per package, skipping a version already on the registry
    python -m ciwf.registry crates-plan    # tag -> workspace packages in dependency order, minus published ones
    python -m ciwf.registry crates-publish # one `cargo publish -p a -p b` for the rest

Inputs arrive as CIWF_* environment variables. No command prints a token.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path
from typing import Any

from ciwf import gha
from ciwf.families import Component, Families, Parsed, pep440
from ciwf.families import load as load_families
from ciwf.gha import CiwfError
from ciwf.publish import expected_assets

REGISTRIES = ("pypi", "npm", "crates")
OIDC_AUDIENCE = "ciwf-registry-check"
NPM_MIN = (11, 5, 1)
NODE_MIN = (22, 14, 0)
USER_AGENT = "ciwf-registry (https://github.com/sjors-agentic/ci-workflows)"
INDEX = "https://index.crates.io"
UV_MARKER = ".gitignore"  # `uv build` writes it into the output directory; twine skips dotfiles
PYPI_URLS = {"pypi": "https://pypi.org/project", "testpypi": "https://test.pypi.org/project"}


# --- the tag and its registry target ---------------------------------------------------------


@dataclass(frozen=True)
class Target:
    registry: str
    parsed: Parsed
    comp: Component
    channel: str  # pypi: the environment; npm: the dist-tag; crates: `publish`
    environment: str
    dist_tag: str

    @property
    def stamp_version(self) -> str:
        p = self.parsed
        return p.version if p.rc is None else f"{p.version}-rc.{p.rc}"


def load_target(registry: str) -> Target:
    if registry not in REGISTRIES:
        raise CiwfError(f"registry must be one of {', '.join(REGISTRIES)}, not '{registry}'")
    fams: Families = load_families(gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"))
    tag = gha.env("CIWF_TAG")
    if not tag:
        raise CiwfError("tag is empty; run on a tag push or pass tag")
    parsed = fams.classify(tag)
    wanted = gha.env("CIWF_COMPONENT")
    if wanted and wanted != parsed.component:
        raise CiwfError(f"component is '{wanted}' but tag {tag} belongs to '{parsed.component}'; fix the component input")
    comp = fams.component(parsed.component)
    targets = comp.registry_targets(parsed.kind)
    if registry == "pypi":
        channel, environment, dist_tag = targets["pypi-environment"], targets["pypi-environment"], ""
    elif registry == "npm":
        channel, environment, dist_tag = targets["npm-dist-tag"], "npm", targets["npm-dist-tag"]
    else:
        channel, environment, dist_tag = targets["crates"], "crates", ""
    if channel == "none":
        raise CiwfError(
            f"this component publishes no RC to {registry}; set channels.{registry} for '{comp.name}' "
            f"in the families file, or skip the job on a candidate tag ({tag})"
        )
    return Target(registry, parsed, comp, channel, environment, dist_tag)


def resolve_dist_tag(target: Target, requested: str) -> str:
    """`auto` is the family's channel. An explicit tag must be that channel itself (§8.3)."""
    if requested in ("", "auto"):
        return target.dist_tag
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*", requested) or re.fullmatch(r"v?[0-9][0-9.]*", requested):
        raise CiwfError(f"dist-tag '{requested}' is not a valid npm tag; use auto, or {target.dist_tag}")
    if target.parsed.prerelease and requested == "latest":
        raise CiwfError(f"tag {target.parsed.tag} is a candidate; it never publishes to dist-tag latest (use next or auto)")
    if requested != target.dist_tag:
        raise CiwfError(
            f"dist-tag '{requested}' conflicts with the channel of tag {target.parsed.tag}, which is '{target.dist_tag}'; "
            f"use auto or {target.dist_tag}, and set channels.npm in the families file to change the channel"
        )
    return requested


def parse_dry_run() -> bool:
    """CIWF_DRY_RUN is exactly `true` or `false` (after trimming). Unset means false."""
    raw = os.environ.get("CIWF_DRY_RUN")
    if raw is None:
        return False
    value = raw.strip()
    if value not in ("true", "false"):
        raise CiwfError(f"dry-run must be exactly true or false, not '{raw}'; fix the dry-run input")
    return value == "true"


# --- guard and channel -----------------------------------------------------------------------


def cmd_guard() -> int:
    env_name, os_name = gha.env("RUNNER_ENVIRONMENT"), gha.env("RUNNER_OS")
    if env_name != "github-hosted" or os_name != "Linux":
        raise CiwfError(
            f"publishing needs a GitHub-hosted Linux runner, this one is {env_name or 'unknown'} / {os_name or 'unknown'}; "
            "set `runs-on: ubuntu-latest` in the caller's publish job, fixed there and never taken from plan (design §8.1)"
        )
    return 0


def fetch_id_token(audience: str) -> str:
    """An OIDC ID token for `audience` from the Actions runtime (id-token: write)."""
    url = gha.env("ACTIONS_ID_TOKEN_REQUEST_URL")
    bearer = gha.env("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(
        f"{url}{sep}audience={audience}", headers={"Authorization": f"Bearer {bearer}", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            value = json.load(resp)["value"]
    except (OSError, ValueError, KeyError) as exc:
        raise CiwfError(
            f"could not fetch an OIDC token to check the environment: {exc}; give the job `id-token: write`"
        ) from None
    print(f"::add-mask::{value}", flush=True)
    return str(value)


def token_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT, decoded without verifying it: the check is of the job's own token."""
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise CiwfError("the OIDC token is not a JWT; cannot read its environment claim") from None


ENVIRONMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def required_environment(target: Target, setting: str) -> str | None:
    """The environment the job must run in: the target's for `auto`, none for `none`, else the named one.

    A name keeps an existing trusted-publisher binding that names another environment (for
    example `release`). The stable `pypi` environment is never a candidate's (design §8.5)."""
    if setting == "auto":
        return target.environment
    if setting == "none":
        return None
    if not ENVIRONMENT_NAME.fullmatch(setting):
        raise CiwfError(
            f"environment must be auto, none or an environment name (letters, digits, '.', '_' or '-'), not '{setting}'"
        )
    # GitHub compares environment names case-insensitively, so `PyPI` is the stable environment too.
    if target.registry == "pypi" and target.parsed.prerelease and setting.casefold() == "pypi":
        raise CiwfError(
            f"tag {target.parsed.tag} is a candidate; it never publishes from the stable environment 'pypi' "
            f"(use auto for '{target.environment}', or another name)"
        )
    return setting


def check_environment(target: Target, setting: str, dry_run: bool) -> str | None:
    """Fail unless the job runs in the environment this tag's channel needs (`pypi` never for a candidate).

    A real run needs the job's OIDC request credentials. `auto` requires the token's environment
    claim to equal the target environment, a name requires it to equal that name, and `none`
    requires the claim to be absent. Returns the required environment (None for `none`)."""
    wanted = required_environment(target, setting)
    if dry_run:
        gha.annotate(
            "notice",
            "dry-run: the environment claim is not checked; a real run needs "
            + (f"the job in environment '{wanted}'" if wanted else "a job with no environment (environment is none)"),
        )
        return wanted
    if not gha.env("ACTIONS_ID_TOKEN_REQUEST_URL") or not gha.env("ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        raise CiwfError(
            "the job has no OIDC request credentials, so its environment cannot be checked; give the job `id-token: write`"
        )
    claims = token_claims(fetch_id_token(OIDC_AUDIENCE))
    claim = claims.get("environment")
    if wanted is not None:
        if claim != wanted:
            raise CiwfError(
                f"tag {target.parsed.tag} publishes to {target.registry} from environment '{wanted}', "
                f"but this job runs in '{claim or 'no environment'}'; set `environment: {wanted}` on the caller's publish job"
            )
    elif "environment" in claims:
        raise CiwfError(
            f"environment is none (a repository without environments), but this job runs in environment '{claim}'; "
            f"tag {target.parsed.tag} needs '{target.environment}' there. Remove `environment:` from the job, or set the environment input to auto"
        )
    return wanted


def cmd_channel() -> int:
    registry = gha.env("CIWF_REGISTRY")
    target = load_target(registry)
    dry_run = parse_dry_run()
    tag = resolve_dist_tag(target, gha.env("CIWF_DIST_TAG", "auto")) if registry == "npm" else ""
    repository = gha.env("CIWF_REPOSITORY", "pypi")
    if registry == "pypi" and repository not in PYPI_URLS:
        raise CiwfError(f"repository must be pypi or testpypi, not '{repository}'")
    wanted = check_environment(target, gha.env("CIWF_ENVIRONMENT", "auto"), dry_run)
    environment = wanted or target.environment
    gha.write_outputs(
        {
            "component": target.comp.name,
            "version": target.stamp_version,
            "pep440": pep440(target.stamp_version),
            "channel": target.channel,
            "environment": environment,
            "dist-tag": tag,
            "dry-run": str(dry_run).lower(),
        }
    )
    gha.write_summary(f"{registry}: `{target.parsed.tag}` -> {environment}" + (f", dist-tag `{tag}`" if tag else ""))
    return 0


# --- PyPI ------------------------------------------------------------------------------------


def normalize(name: str) -> str:
    """PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


WHEEL_NAME = re.compile(
    r"^(?P<name>[^-]+)-(?P<version>[^-]+)(?:-(?P<build>[0-9][^-]*))?-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$"
)
SDIST_NAME = re.compile(r"^(?P<name>.+)-(?P<version>[^-]+)\.tar\.gz$")


def expand_tags(py: str, abi: str, plat: str) -> set[str]:
    return {f"{p}-{a}-{t}" for p in py.split(".") for a in abi.split(".") for t in plat.split(".")}


def dist_name(filename: str) -> str:
    """The package name in a wheel or sdist file name."""
    m = WHEEL_NAME.match(filename) or SDIST_NAME.match(filename)
    if not m:
        raise CiwfError(f"{filename} is not a wheel or sdist name")
    return m["name"]


def headers(text: str) -> dict[str, str]:
    msg = Parser().parsestr(text, headersonly=True)
    return {"Name": msg.get("Name", ""), "Version": msg.get("Version", "")}


def check_headers(label: str, meta: dict[str, str], name: str, version: str, problems: list[str]) -> None:
    if normalize(meta["Name"]) != normalize(name):
        problems.append(f"{label}: metadata Name is '{meta['Name']}', expected '{name}'")
    if meta["Version"] != version:
        problems.append(f"{label}: metadata Version is '{meta['Version']}', expected '{version}' (the tag's version)")


def verify_wheel(path: Path, version: str, problems: list[str]) -> None:
    m = WHEEL_NAME.match(path.name)
    if not m:
        problems.append(f"{path.name}: not a wheel file name")
        return
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            metas = [n for n in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
            wheels = [n for n in names if re.fullmatch(r"[^/]+\.dist-info/WHEEL", n)]
            if len(metas) != 1 or len(wheels) != 1:
                problems.append(f"{path.name}: expected one .dist-info/METADATA and one WHEEL, found {metas} and {wheels}")
                return
            meta = headers(z.read(metas[0]).decode("utf-8", "replace"))
            tags = {
                line.split(":", 1)[1].strip()
                for line in z.read(wheels[0]).decode("utf-8", "replace").splitlines()
                if line.startswith("Tag:")
            }
    except zipfile.BadZipFile:
        problems.append(f"{path.name}: not a valid zip file")
        return
    check_headers(path.name, meta, m["name"], version, problems)
    want = expand_tags(m["py"], m["abi"], m["plat"])
    if tags != want:
        problems.append(f"{path.name}: the WHEEL tags {sorted(tags)} do not match the file name tags {sorted(want)}")


def verify_sdist(path: Path, name: str, version: str, problems: list[str]) -> None:
    try:
        with tarfile.open(path) as t:
            infos = [i for i in t.getmembers() if re.fullmatch(r"[^/]+/PKG-INFO", i.name)]
            if len(infos) != 1:
                problems.append(f"{path.name}: expected one top-level PKG-INFO, found {[i.name for i in infos]}")
                return
            member = t.extractfile(infos[0])
            text = member.read().decode("utf-8", "replace") if member else ""
    except tarfile.TarError:
        problems.append(f"{path.name}: not a valid tar.gz file")
        return
    check_headers(path.name, headers(text), name, version, problems)


def declared_distributions(listed: list[str], pep: str, extra_packages: list[str]) -> list[str]:
    """The Python distributions among the release assets `listed`.

    A wheel is `*.whl`. An sdist is `<name>-<pep440>.tar.gz` for a package that also has a wheel in
    the list or that is named in `extra_packages`. Every other asset belongs to the release, not to PyPI."""
    wheels = [n for n in listed if n.endswith(".whl")]
    packages = {normalize(dist_name(n)) for n in wheels} | {normalize(p) for p in extra_packages}
    sdists = []
    for n in listed:
        m = SDIST_NAME.match(n) if n.endswith(".tar.gz") else None
        if not m or normalize(m["name"]) not in packages or not m["version"][:1].isdigit():
            continue
        if m["version"] != pep:
            raise CiwfError(
                f"the asset list has sdist {n} for package {m['name']}, but the tag's version is {pep}; "
                "fix the asset list (use {pep440}) or the stamped version"
            )
        sdists.append(n)
    missing = sorted(p for p in map(normalize, extra_packages) if not any(normalize(dist_name(n)) == p for n in wheels + sdists))
    if missing:
        raise CiwfError(
            f"python-packages names {missing}, but the asset list has no wheel or <name>-{pep}.tar.gz for them; "
            "fix python-packages or the asset list"
        )
    return sorted(wheels + sdists)


def cmd_pypi_verify() -> int:
    target = load_target("pypi")
    dist = gha.env("CIWF_DIST_DIR", "dist")
    if not os.path.isdir(dist):
        raise CiwfError(f"dist-dir {dist} does not exist; download the Python distributions into it first")
    try:
        present = sorted(n for n in os.listdir(dist) if n != UV_MARKER and os.path.isfile(os.path.join(dist, n)))
    except OSError as exc:
        raise CiwfError(f"cannot list dist-dir {dist}: {exc}") from None
    repository = gha.env("CIWF_REPOSITORY", "pypi")
    version = pep440(target.stamp_version)
    extra = [x for x in re.split(r"[\s,]+", gha.env("CIWF_PYTHON_PACKAGES")) if x]
    verify = gha.env_bool("CIWF_VERIFY", True)
    expected: list[str] = []
    assets = gha.env("CIWF_ASSETS_FILE") or target.comp.assets
    if verify:
        if not os.path.isfile(assets):
            raise CiwfError(f"asset list {assets} not found; list the component's wheels and sdist there, or pass assets-file")
        values = {"version": target.stamp_version, "pep440": version, "tag": target.parsed.tag}
        expected = declared_distributions(expected_assets(Path(assets).read_text(encoding="utf-8"), values), version, extra)
        if not expected:
            raise CiwfError(
                f"{assets} lists no Python distribution; list a .whl, or name the package in python-packages "
                f"for an sdist-only package (<name>-{version}.tar.gz)"
            )
    names = {dist_name(n) for n in (expected or present) if n.endswith((".whl", ".tar.gz"))}
    gha.write_outputs(
        {
            "urls": json.dumps(
                [
                    f"{PYPI_URLS.get(repository, PYPI_URLS['pypi'])}/{normalize(n)}/{version}/"
                    for n in sorted(set(map(normalize, names)))
                ]
            )
        }
    )
    if not verify:
        gha.annotate("notice", "verify-metadata is false: the distributions in dist-dir are not checked")
        return 0
    problems: list[str] = []
    if present != expected:
        problems.append(f"dist-dir holds {present}, the Python distributions of {assets} are exactly {expected}")
    for fname in present:
        if fname not in expected:
            continue
        path = Path(dist, fname)
        if fname.endswith(".whl"):
            verify_wheel(path, version, problems)
        else:
            verify_sdist(path, dist_name(fname), version, problems)
    for p in problems:
        gha.annotate("error", p)
    if problems:
        raise CiwfError(
            f"verify-metadata failed with {len(problems)} problem(s); the distributions do not match {assets} and tag {target.parsed.tag}"
        )
    gha.write_summary(f"pypi: verified {len(expected)} distribution(s) for `{target.parsed.tag}`")
    return 0


# --- npm -------------------------------------------------------------------------------------


def version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    if not m:
        raise CiwfError(f"cannot read a version from '{text.strip()}'")
    return tuple(int(x) for x in m.groups())


SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?",
    re.ASCII,  # \d is any Unicode digit otherwise
)


def semver_core(text: str) -> tuple[int, int, int]:
    """major.minor.patch of a whole SemVer 2.0.0 string. Text around a version, or a leading `v`, is no version."""
    m = SEMVER.fullmatch(text)
    if not m:
        raise CiwfError(f"'{text.strip()[:100]}' is not a SemVer version, so it has no order to compare")
    return int(m[1]), int(m[2]), int(m[3])


def tool_output(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CiwfError(f"`{' '.join(cmd)}` failed: {exc}; install it first (actions/setup-ci or actions/setup-node)") from None


def cmd_npm_check() -> int:
    for label, cmd, minimum in (("npm", ["npm", "--version"], NPM_MIN), ("node", ["node", "--version"], NODE_MIN)):
        found = version_tuple(tool_output(cmd))
        need = ".".join(map(str, minimum))
        if found < minimum:
            raise CiwfError(
                f"{label} {'.'.join(map(str, found))} is older than {need}, which trusted publishing needs; install {label} >= {need} (setup-ci or setup-node) before publish-npm"
            )
    return 0


def package_json(path: str) -> dict[str, Any]:
    """The package.json of a package directory or an npm pack tarball."""
    p = Path(path)
    try:
        if p.is_dir():
            return json.loads((p / "package.json").read_text(encoding="utf-8"))
        if p.is_file() and p.name.endswith((".tgz", ".tar.gz")):
            with tarfile.open(p) as t:
                member = t.extractfile("package/package.json")
                if member is None:
                    raise CiwfError(f"{path} has no package/package.json")
                return json.loads(member.read())
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        raise CiwfError(f"cannot read the package.json of {path}: {exc}") from None
    raise CiwfError(f"package {path} is not a directory with a package.json or a .tgz file")


def npm_has_version(name: str, version: str, destination: Destination | None = None) -> bool:
    cmd = ["npm", "view", f"{name}@{version}", "version"] + (registry_flags(destination) if destination else [])
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if r.returncode == 0:
        return r.stdout.strip() == version
    if "E404" in r.stderr or "404" in r.stderr:
        return False
    raise CiwfError(f"npm view {name}@{version} failed: {r.stderr.strip()[:300]}")


def npm_config(key: str) -> str | None:
    r = subprocess.run(["npm", "config", "get", key], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise CiwfError(f"npm config get {key} failed: {r.stderr.strip()[:300]}")
    value = r.stdout.strip()
    return None if value in ("", "undefined", "null") else value


@dataclass(frozen=True)
class Destination:
    """The registry `npm publish` writes to, the scopes whose `@scope:registry` could override it, and the
    default `scope` npm publishes with (publishConfig over the configuration), which a read must repeat."""

    url: str
    scopes: tuple[str, ...]
    default_scope: str | None = None


def npm_registry(meta: dict[str, Any], name: str) -> Destination:
    """The registry `npm publish` writes to, as npm-registry-fetch `pickRegistry` picks it: the package
    scope's `@scope:registry`, then the configured default `scope`'s, then `registry`. npm merges
    publishConfig over its configuration first, so a publishConfig value beats the configured one."""
    publish_config = meta.get("publishConfig") or {}

    def setting(key: str) -> str | None:
        return publish_config.get(key) or npm_config(key)

    scopes: list[str] = []
    if name.startswith("@") and "/" in name:
        scopes.append(name.split("/")[0])
    default_scope = setting("scope")
    pinned_default = "@" + default_scope.removeprefix("@") if default_scope else None
    if pinned_default:
        scopes.append(pinned_default)
    pinned = tuple(dict.fromkeys(scopes))
    for key in [f"{scope}:registry" for scope in pinned] + ["registry"]:
        value = setting(key)
        if value:
            return Destination(str(value), pinned, pinned_default)
    raise CiwfError("npm has no registry configured; set registry in .npmrc or publishConfig")


def registry_flags(destination: Destination) -> list[str]:
    """Flags that make an npm read use the publish registry. `--registry` alone loses to a configured
    `@scope:registry`, for the package scope and for the default `scope` (npm `pickRegistry`, which applies
    the default scope to unscoped packages too). So both scopes are pinned, and the default `scope` is set to
    the one publish uses, so an ambient `scope` in `.npmrc` cannot select another registry for the read."""
    flags = ["--registry", destination.url, *(f"--{scope}:registry={destination.url}" for scope in destination.scopes)]
    if destination.default_scope:
        flags.append(f"--scope={destination.default_scope}")
    return flags


@dataclass(frozen=True)
class LatestRead:
    """What the registry said about a package's `latest` dist-tag.

    found: the registry answered for the package. False is npm's E404, which also means "no read access".
    latest: the version `latest` points at, or None when the tag map has no such tag (for example only `next`)."""

    found: bool
    latest: str | None


TAG_LINE = re.compile(r"([\w.~-]+): (.*)", re.ASCII)


def npm_latest(name: str, destination: Destination) -> LatestRead:
    """Read the registry's dist-tag map of `name` with `npm dist-tag ls`.

    That command fetches `/-/package/<name>/dist-tags`, which is the registry's own map. `npm view` overlays
    the resolved version's manifest on the metadata, and a manifest-level `dist-tags` could hide a higher
    `latest`. The read uses an empty npm cache of its own, because npm serves cached metadata when the
    network fails. npm prints one `tag: version` line per tag and fails on an empty map. Every line must be
    exactly `<tag>: <SemVer version>` with a tag that appears once. Any other output, and any failure other
    than an E404, fails the check."""
    with tempfile.TemporaryDirectory(prefix="ciwf-npm-cache-") as cache:
        cmd = ["npm", "dist-tag", "ls", name, "--json", "--cache", cache, *registry_flags(destination)]
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if r.returncode == 0:
        # Only `\n` ends a line: npm prints tag names unescaped, so any other separator is part of a bad line.
        if not r.stdout.endswith("\n"):
            raise CiwfError(f"npm dist-tag ls {name} printed no complete dist-tag lines: {r.stdout.strip()[:200]!r}")
        lines = r.stdout.removesuffix("\n").split("\n")
        tags: dict[str, str] = {}
        for line in lines:
            m = TAG_LINE.fullmatch(line)
            if not m:
                raise CiwfError(f"npm dist-tag ls {name} printed a line that is no 'tag: version': {line[:200]}")
            if m[1] in tags:
                raise CiwfError(f"npm dist-tag ls {name} printed the tag {m[1]} twice, so the map is not trustworthy")
            semver_core(m[2])  # every version, not only latest
            tags[m[1]] = m[2]
        latest = tags.get("latest")
        return LatestRead(found=True, latest=latest)
    try:
        code = (json.loads(r.stdout or "{}").get("error") or {}).get("code")
    except (ValueError, AttributeError):
        code = None
    if code == "E404":
        return LatestRead(found=False, latest=None)
    raise CiwfError(f"npm dist-tag ls {name} failed ({code or 'no error code'}): {r.stderr.strip()[:300]}")


def check_latest_moves_forward(name: str, version: str, destination: Destination, first_publish: bool) -> None:
    """Refuse a stable publish that would point `latest` at a lower version (a preflight, not a lock).

    `--tag latest` is explicit, so npm's own check (it refuses to apply latest implicitly to a version below
    the highest one) does not run. A late re-run of an older release would otherwise move latest backward."""
    ours = semver_core(version)
    read = npm_latest(name, destination)
    if not read.found and not first_publish:
        raise CiwfError(
            f"{name}: npm answered E404 on {destination.url}. That is a new package, and it is also an existing "
            "package this run cannot read (restricted, or a registry that hides it), so protect-latest cannot "
            "tell where latest points. Set first-publish to true when the package is new, or protect-latest to false"
        )
    if read.latest is not None and semver_core(read.latest) > ours:
        raise CiwfError(
            f"{name}: dist-tag latest is {read.latest}, higher than {version}; publishing {version} would move latest "
            "backward. Publish it by hand with another dist-tag if it must be on the registry"
        )


def cmd_npm_publish() -> int:
    target = load_target("npm")
    dry_run = parse_dry_run()
    provenance = gha.env_bool("CIWF_PROVENANCE")
    protect_latest = gha.env_bool("CIWF_PROTECT_LATEST")
    first_publish = gha.env_bool("CIWF_FIRST_PUBLISH")
    access = gha.env("CIWF_ACCESS", "public")
    if access not in ("public", "restricted"):
        raise CiwfError("access must be public or restricted")
    dist_tag = resolve_dist_tag(target, gha.env("CIWF_DIST_TAG", "auto"))
    paths = [line.strip() for line in gha.env("CIWF_PACKAGES").splitlines() if line.strip()]
    if not paths:
        raise CiwfError("packages is empty; list the package directories or .tgz files, one per line")
    # package-contents block mode packed each directory with its scripts and checked that tarball: publish it.
    # Report mode writes {} and off mode nothing, so every entry publishes as it did before package-contents.
    try:
        packed = json.loads(gha.env("CIWF_PACKED") or "{}")
    except ValueError:
        raise CiwfError("packed is not a JSON object; it comes from the package contents step") from None
    planned = []
    for path in paths:
        source = packed.get(path, path)
        meta = package_json(source)
        name, version = str(meta.get("name", "")), str(meta.get("version", ""))
        if not name:
            raise CiwfError(f"{path}: package.json has no name")
        if version != target.stamp_version:
            raise CiwfError(
                f"{path}: package version is {version}, tag {target.parsed.tag} is {target.stamp_version}; run version-stamp before publishing"
            )
        # With protect-latest, both reads go to the registry npm publishes to, so a read mirror cannot hide it.
        destination = npm_registry(meta, name) if protect_latest and dist_tag == "latest" else None
        if npm_has_version(name, version, destination):
            gha.annotate("notice", f"{name}@{version} is already on the registry; skipped")
            continue
        if destination:
            check_latest_moves_forward(name, version, destination, first_publish)
        # An absolute path: npm reads `packages/web` as a git spec and `pkgdir` as a registry name.
        cmd = ["npm", "publish", str(Path(source).resolve()), "--access", access, "--tag", dist_tag]
        if provenance:
            cmd.append("--provenance")
        if dry_run:
            cmd.append("--dry-run")
        if gha.run(cmd) != 0:
            raise CiwfError(f"npm publish of {name}@{version} failed; the log above has npm's error")
        planned.append({"name": name, "version": version, "dist-tag": dist_tag, "path": path})
    gha.write_outputs({"published": "[]" if dry_run else json.dumps(planned), "planned": json.dumps(planned)})
    gha.write_summary(
        f"npm: {'would publish' if dry_run else 'published'} {', '.join(p['name'] + '@' + p['version'] for p in planned) or 'nothing'}"
    )
    return 0


# --- crates.io -------------------------------------------------------------------------------


def index_path(name: str) -> str:
    n = name.lower()
    if len(n) <= 2:
        return f"{len(n)}/{n}"
    if len(n) == 3:
        return f"3/{n[0]}/{n}"
    return f"{n[:2]}/{n[2:4]}/{n}"


def fetch_index(url: str) -> str | None:
    """The sparse-index body of a crate, or None when crates.io has no such crate (404)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise CiwfError(f"crates.io index answered {exc.code} for {url}; retry the job") from None
    except OSError as exc:
        raise CiwfError(f"cannot reach the crates.io index ({url}): {exc}; retry the job") from None


def crate_published(name: str, version: str) -> bool:
    body = fetch_index(f"{INDEX}/{index_path(name)}")
    if body is None:
        return False
    for line in body.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            raise CiwfError(f"crates.io index entry for {name} is not JSON; retry the job") from None
        if entry.get("vers") == version:
            return True
    return False


def cargo_metadata() -> dict[str, Any]:
    try:
        return json.loads(tool_output(["cargo", "metadata", "--no-deps", "--format-version", "1"]))
    except ValueError:
        raise CiwfError("cargo metadata printed no JSON; check the workspace manifest") from None


def repo_root() -> Path:
    return Path(gha.env("GITHUB_WORKSPACE") or os.getcwd()).resolve()


def allows_crates_io(pkg: dict[str, Any]) -> bool:
    """`publish` in cargo metadata: null (any registry), [] (`publish = false`) or the allowed registry names."""
    publish = pkg.get("publish")
    return publish is None or "crates-io" in publish


def publishable_members(meta: dict[str, Any], base: Path) -> dict[str, dict[str, Any]]:
    """Workspace packages whose manifest sits at `base` or below it and that may go to crates.io."""
    members = {}
    for pkg in meta["packages"]:
        folder = Path(pkg["manifest_path"]).resolve().parent
        if not allows_crates_io(pkg):
            continue
        if folder == base or base in folder.parents:
            members[pkg["name"]] = pkg
    return members


def order(members: dict[str, dict[str, Any]], names: list[str]) -> list[str]:
    """`names` ordered so a crate follows the crates of the set it depends on (dev-dependencies aside)."""
    deps = {
        n: sorted(
            {d["name"] for d in members[n]["dependencies"] if d.get("kind") != "dev" and d["name"] in names and d["name"] != n}
        )
        for n in names
    }
    done: list[str] = []
    pending = sorted(names)
    while pending:
        ready = [n for n in pending if all(d in done for d in deps[n])]
        if not ready:
            raise CiwfError(f"the crates {pending} depend on each other in a cycle; cargo cannot publish them")
        done.append(ready[0])
        pending.remove(ready[0])
    return done


def cmd_crates_plan() -> int:
    target = load_target("crates")
    base = (repo_root() / target.comp.path).resolve()
    members = publishable_members(cargo_metadata(), base)
    requested = [x for x in re.split(r"[\s,]+", gha.env("CIWF_PACKAGES", "auto")) if x]
    if requested in ([], ["auto"]):
        names = []
        for n in sorted(members):
            if members[n]["version"] == target.stamp_version:
                names.append(n)
            else:
                gha.annotate(
                    "notice",
                    f"crate {n} is {members[n]['version']}, not the tag's {target.stamp_version}; skipped (name it in packages to require it)",
                )
        if members and not names:
            raise CiwfError(
                f"no crate under {target.comp.path} is at version {target.stamp_version} (tag {target.parsed.tag}); "
                f"members are {sorted(members)}; run version-stamp before publishing, or check the tag"
            )
    else:
        unknown = [n for n in requested if n not in members]
        if unknown:
            raise CiwfError(
                f"packages {unknown} are not publishable workspace members under {target.comp.path}; members are {sorted(members)}"
            )
        names = sorted(set(requested))
    if not names:
        raise CiwfError(
            f"no publishable crate under {target.comp.path} (publish = false excluded); check the component path in the families file"
        )
    for n in names:
        if members[n]["version"] != target.stamp_version:
            raise CiwfError(
                f"crate {n} is {members[n]['version']}, tag {target.parsed.tag} is {target.stamp_version}; run version-stamp before publishing"
            )
    todo = []
    for n in order(members, names):
        if crate_published(n, target.stamp_version):
            gha.annotate("notice", f"{n}@{target.stamp_version} is already on crates.io; skipped")
        else:
            todo.append(n)
    gha.write_outputs({"plan": json.dumps(todo), "todo": str(bool(todo)).lower()})
    gha.write_summary(f"crates: plan {', '.join(todo) or 'nothing left to publish'}")
    return 0


def cmd_crates_publish() -> int:
    try:
        plan = json.loads(gha.env("CIWF_PLAN") or "[]")
    except ValueError:
        raise CiwfError("plan is not a JSON list; it comes from the crates-plan step") from None
    dry_run = parse_dry_run()
    no_verify = gha.env_bool("CIWF_NO_VERIFY")
    if not plan:
        gha.annotate("notice", "no crate left to publish")
        gha.write_outputs({"published": "[]", "planned": "[]"})
        return 0
    cmd = ["cargo", "publish", "--locked", "--registry", "crates-io"]
    for name in plan:
        cmd += ["-p", name]
    if no_verify:
        # For a crate whose default build needs a target toolchain the hosted runner lacks (esp-idf).
        cmd.append("--no-verify")
    if dry_run:
        cmd.append("--dry-run")
    if gha.run(cmd) != 0:
        raise CiwfError(f"cargo publish failed for {plan}; the log above has cargo's error")
    gha.write_outputs({"published": "[]" if dry_run else json.dumps(plan), "planned": json.dumps(plan)})
    gha.write_summary(f"crates: {'would publish' if dry_run else 'published'} {', '.join(plan)}")
    return 0


COMMANDS = {
    "guard": cmd_guard,
    "channel": cmd_channel,
    "pypi-verify": cmd_pypi_verify,
    "npm-check": cmd_npm_check,
    "npm-publish": cmd_npm_publish,
    "crates-plan": cmd_crates_plan,
    "crates-publish": cmd_crates_publish,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.registry {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
