"""ciwf-presets-drift: the files the template wrote still match `.config/ciwf/MANIFEST.json`.

Synced and rendered files must match their recorded hash (design §16.3). A verified file is the
repository's own and must hold every shared setting of its preset:

- `rust/lints.toml`: each baseline lint at its level or stricter, and a group at its priority or
  lower;
- `prek/*.yaml`: each hook of the fragment present at the fragment's revision or a newer one
  (`check_prek`);
- any other preset: each key with the preset's value, and each preset list item present. The
  repository's extra keys and items pass.
"""

from __future__ import annotations

import json
import re
import tomllib
from importlib import resources
from pathlib import Path

import yaml

from ciwf_hooks import manifest as mf

LEVELS = {"allow": 0, "expect": 0, "warn": 1, "deny": 2, "forbid": 3}

# The repository file that takes a change to a synced base (design §16.3).
OVERRIDES = {
    ".config/ciwf/biome-base.json": "biome.json",
    ".config/ciwf/ruff.toml": "pyproject.toml [tool.ruff]",
    ".config/ciwf/gitleaks.toml": ".gitleaks.toml",
    ".config/ciwf/markdownlint.yaml": ".markdownlint-cli2.yaml",
    ".config/ciwf/pyright.json": "pyrightconfig.json or pyproject.toml [tool.pyright]",
    ".config/ciwf/tsconfig.base.json": "tsconfig.json",
}


def presets_dir() -> Path:
    """The presets shipped with this hook: package data when installed, the checkout otherwise."""
    installed = Path(str(resources.files("ciwf_hooks"))) / "presets"
    return installed if installed.is_dir() else Path(__file__).resolve().parents[2] / "presets"


def _editorconfig(text: str) -> dict:
    """EditorConfig as {section: {key: value}}; keys before the first section go under ""."""
    sections: dict[str, dict[str, str]] = {"": {}}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if m := re.fullmatch(r"\[(.+)\]", line):
            current = m.group(1)
            sections.setdefault(current, {})
        elif "=" in line:
            key, _, value = line.partition("=")
            sections[current][key.strip().lower()] = value.strip().lower()
    return sections


def load_config(path: Path) -> dict:
    """Parse a config file by its name: TOML, JSON, YAML or EditorConfig."""
    text = path.read_text(encoding="utf-8")
    try:
        if path.name == ".editorconfig":
            data = _editorconfig(text)
        elif path.suffix == ".toml":
            data = tomllib.loads(text)
        elif path.suffix == ".json":
            data = json.loads(text)
        elif path.suffix in (".yml", ".yaml"):
            data = yaml.safe_load(text)
        else:
            raise mf.ManifestError(f"{path.name}: a verified preset must be TOML, JSON, YAML or .editorconfig")
    except (tomllib.TOMLDecodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise mf.ManifestError(f"{path.name} does not parse: {exc}") from exc
    if not isinstance(data, dict):
        raise mf.ManifestError(f"{path.name} is not a mapping")
    return data


def _level(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("level"), str):
        return value["level"]
    return None


def _priority(value) -> int:
    return value.get("priority", 0) if isinstance(value, dict) else 0


def _workspace_manifest(root: Path, member: Path, cargo: dict) -> Path | None:
    """The workspace root's Cargo.toml for a member: `package.workspace`, else the nearest parent."""
    explicit = cargo.get("package", {}).get("workspace")
    if isinstance(explicit, str):
        candidates = [member.parent / explicit / "Cargo.toml"]
    else:
        candidates = [d / "Cargo.toml" for d in member.parent.parents if d.is_relative_to(root)]
    for c in candidates:
        if c.is_file() and c.resolve().is_relative_to(root.resolve()) and "workspace" in load_config(c):
            return c
    return None


def cargo_lints(root: Path, path: Path) -> tuple[dict, str]:
    """The lint table that applies to the crate or workspace at path, and where it lives."""
    cargo = load_config(path)
    lints = cargo.get("lints", {})
    rel = path.relative_to(root).as_posix()
    if lints.get("workspace") is True:
        ws = path if "workspace" in cargo else _workspace_manifest(root, path, cargo)
        if ws is None:
            raise mf.ManifestError(f"{rel}: lints.workspace = true, but no workspace root in the repository")
        return load_config(ws).get("workspace", {}).get("lints", {}), f"{ws.relative_to(root).as_posix()} [workspace.lints]"
    # A package gets only its own [lints]: Cargo applies [workspace.lints] to it only through
    # `lints.workspace = true`. A virtual workspace (no [package]) is checked at [workspace.lints].
    if "package" in cargo:
        return lints, f"{rel} [lints]"
    return cargo.get("workspace", {}).get("lints", {}), f"{rel} [workspace.lints]"


def check_lints(where: str, have_all: dict, baseline: dict) -> list[str]:
    errors = []
    for tool, table in baseline.items():
        have = have_all.get(tool, {})
        for name, want in table.items():
            want_level = _level(want) or ""
            got = have.get(name)
            got_level = _level(got)
            if got_level is None:
                errors.append(f"{where}.{tool} lacks {name} (baseline {want_level})")
            elif LEVELS.get(got_level, -1) < LEVELS[want_level]:
                errors.append(f"{where}.{tool}.{name} is {got_level}, below the baseline {want_level}")
            elif isinstance(want, dict) and "priority" in want and _priority(got) > want["priority"]:
                errors.append(f"{where}.{tool}.{name} has priority {_priority(got)}, above the baseline {want['priority']}")
    return errors


def check_keys(rel: str, repo, baseline, prefix: str = "") -> list[str]:
    """Every preset key with the preset's value; every preset list item present."""
    if isinstance(baseline, dict):
        if not isinstance(repo, dict):
            return [f"{rel}: {prefix or 'the file'} must be a table"]
        errors = []
        for key, want in baseline.items():
            name = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
            if key not in repo:
                errors.append(f"{rel}: lacks {name} = {want!r}")
            else:
                errors += check_keys(rel, repo[key], want, name)
        return errors
    if isinstance(baseline, list) and isinstance(repo, list):
        return [f"{rel}: {prefix} lacks {item!r}" for item in baseline if not any(_same(x, item) for x in repo)]
    return [] if _same(repo, baseline) else [f"{rel}: {prefix} is {repo!r}, the shared value is {baseline!r}"]


def _same(a, b) -> bool:
    """Equal in value and type: `1` is not `true`, and `1` is not `1.0`."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return a == b


# The fragments write this for the ciwf hooks' rev; the manifest's version replaces it.
CIWF_REV = "CIWF_VERSION"
CIWF_REPO = "https://github.com/sjors-agentic/ci-workflows"


def _repo_key(url) -> str:
    return str(url).strip().removesuffix("/").removesuffix(".git").lower()


# Release-please and Renovate output; the baseline `exclude` must skip every one of these.
GENERATED = (
    *(
        f"{d}{n}"
        for d in ("", "packages/a/", "crates/a/b/")
        for n in (
            "CHANGELOG.md",
            ".release-please-manifest.json",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
            "bun.lock",
            "bun.lockb",
            "uv.lock",
            "poetry.lock",
            "Cargo.lock",
            "go.sum",
        )
    ),
)
# Source that the exclude must keep in scope.
OWNED = ("README.md", "docs/CHANGELOG-policy.md", "package.json", "Cargo.toml", "go.mod", "release-please-config.json")


def _version(rev) -> tuple | None:
    """A sortable key for a release tag such as v1.53.0, 0.40.0 or v3.15.0-1. A numeric `-N` suffix is a packaging
    revision of the release (shfmt's `-1`) and sorts above it. Any other suffix (-rc.1, -preview.1, -nightly) is a
    prerelease and sorts below the release. None for a commit SHA, a branch or any other ref."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:-(.+))?", str(rev))
    if not m:
        return None
    nums = tuple(int(n) for n in m.group(1).split("."))
    suffix = m.group(2)
    if suffix is None:
        return (nums, 1, 0)
    if suffix.isdigit():
        return (nums, 1, int(suffix))
    return (nums, 0, 0)


def _is_sha(rev) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{40}", str(rev)))


def _rev_error(rel: str, url: str, have, want, version: str) -> str | None:
    """None when `have` is at least `want`. A commit SHA cannot be ordered and passes. Any other ref that is
    not a release tag (a branch, `main`) is drift, and so is a tag older than the baseline."""
    if want == CIWF_REV:
        want = version
        return None if have == want else f"{rel}: {url} is at {have!r}, the manifest's ciwf version is {want!r}"
    if have == want or _is_sha(have):
        return None
    got, base = _version(have), _version(want)
    if got is None:
        return f"{rel}: {url} is at {have!r}, which is not a release tag or a commit; the baseline is {want!r}"
    if base is not None and got < base:
        return f"{rel}: {url} is at {have!r}, older than the baseline {want!r}"
    return None


def _exclude_error(rel: str, baseline, have) -> str | None:
    """The repository's top-level exclude skips every generated file of the baseline, as a regular expression."""
    try:
        want = re.compile(str(baseline))
        got = re.compile(str(have)) if have else None
    except re.error as exc:
        return f"{rel}: top-level exclude does not compile: {exc}"
    if got is None:
        return f"{rel}: lacks the top-level exclude of the baseline {baseline!r}"
    missed = [g for g in GENERATED if want.search(g) and not got.search(g)]
    scanned = [o for o in OWNED if got.search(o) and not want.search(o)]
    if missed:
        return f"{rel}: top-level exclude does not skip the generated files {missed}; the baseline is {baseline!r}"
    if scanned:
        return f"{rel}: top-level exclude also skips {scanned}, which stay in scope"
    return None


def check_prek(rel: str, repo_cfg: dict, baseline: dict, version: str) -> list[str]:
    """Each hook of a prek fragment is in the repository's config. A hook's own settings (args, exclude, files) are
    the repository's. A hook passes when one entry of its repository, at a tag that is not older than the baseline,
    supplies it; extra hooks from another pin of the same repository do not count against it."""
    have_repos = repo_cfg.get("repos")
    if not isinstance(have_repos, list):
        return [f"{rel}: lacks repos"]
    types = baseline.get("default_install_hook_types", [])
    got_types = repo_cfg.get("default_install_hook_types", [])
    errors = [f"{rel}: default_install_hook_types lacks {t!r}" for t in types if t not in got_types]
    if baseline.get("default_stages") and repo_cfg.get("default_stages") != baseline["default_stages"]:
        errors.append(f"{rel}: default_stages must be {baseline['default_stages']}")
    if baseline.get("exclude") and (err := _exclude_error(rel, baseline["exclude"], repo_cfg.get("exclude"))):
        errors.append(err)
    for want in baseline.get("repos", []):
        url = want["repo"]
        matches = [r for r in have_repos if isinstance(r, dict) and _repo_key(r.get("repo", "")) == _repo_key(url)]
        if not matches:
            errors.append(f"{rel}: lacks the repo {url}")
            continue
        for h in want.get("hooks", []):
            holders = [r for r in matches if any(isinstance(x, dict) and x.get("id") == h["id"] for x in r.get("hooks", []))]
            if not holders:
                errors.append(f"{rel}: {url} lacks the hook {h['id']}")
            else:
                got_stages = [
                    x.get("stages") for r in holders for x in r.get("hooks", []) if isinstance(x, dict) and x.get("id") == h["id"]
                ]
                if "stages" in h and any(g != h["stages"] for g in got_stages):
                    errors.append(f"{rel}: {url} hook {h['id']} must have stages {h['stages']}")
            if holders and "rev" in want:
                found = [_rev_error(rel, url, r.get("rev"), want["rev"], version) for r in holders]
                err = found[0]
                if err and all(found) and err not in errors:
                    errors.append(err)
    return errors


def _check_entry(root: Path, presets: Path, entry: mf.Entry, version: str) -> list[str]:
    path = root / entry.path
    if not path.is_file():
        return [f"{entry.path} is missing; {mf.PATH} lists it as {entry.mode} (run copier update)"]
    if entry.mode in ("synced", "rendered"):
        got = mf.shape(path) if entry.shape else mf.sha256(path)
        if got == (entry.shape or entry.sha256):
            return []
        fix = entry.override or OVERRIDES.get(entry.path) or "the template answers"
        part = " outside its with: values" if entry.shape else ""
        return [f"{entry.path} differs{part} from ci-workflows {version}; put the change in {fix} or upstream it"]
    if not mf.is_contained(presets, entry.preset) or not (presets / entry.preset).is_file():
        return [f"{entry.path}: {entry.preset!r} is not a preset of ci-workflows {version}"]
    preset = presets / entry.preset
    baseline = load_config(preset)
    if entry.preset == "rust/lints.toml":
        lints, where = cargo_lints(root, path)
        return check_lints(where, lints, baseline)
    if entry.preset.startswith("prek/"):
        errors = check_prek(entry.path, load_config(path), baseline, version)
        if entry.preset == HYGIENE_FRAGMENT:
            errors += check_hygiene_include(root, entry.path, version)
        return errors
    return check_keys(entry.path, load_config(path), baseline)


# The hygiene hooks run tasks of this shared Taskfile; the repository's Taskfile must include it.
HYGIENE_FRAGMENT = "prek/hygiene.yaml"
HYGIENE_TASKFILE = "taskfiles/hygiene.yml"
TASKFILES = ("Taskfile.yml", "Taskfile.yaml", "taskfile.yml", "taskfile.yaml")


HYGIENE_TASKFILE_URL = re.compile(r"(^|/)taskfiles/hygiene\.yml(\?|$)")
HYGIENE_HOOK_TASKS = ("hygiene:staged", "hygiene:diff")
# The tasks the hook tasks run in taskfiles/hygiene.yml (tests/test_prek_presets.py derives the same set from it):
# excluding one breaks both hooks.
HYGIENE_HOOK_DEPS = ("hygiene-run", "hygiene-install")


def hygiene_include_problem(taskfile: Path) -> str:
    """'' when the Taskfile's includes make `task hygiene:staged` and `task hygiene:diff` run the shared tasks: an
    include of taskfiles/hygiene.yml with `flatten: true` (a namespace would rename them), not `internal`, and
    excluding neither. Else what is wrong."""
    try:
        data = yaml.safe_load(taskfile.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return f"{taskfile.name} does not parse: {exc}"
    includes = data.get("includes") if isinstance(data, dict) else None
    found = []
    for name, inc in (includes or {}).items() if isinstance(includes, dict) else ():
        spec = {"taskfile": inc} if isinstance(inc, str) else inc if isinstance(inc, dict) else {}
        if HYGIENE_TASKFILE_URL.search(str(spec.get("taskfile", ""))):
            found.append((name, spec))
    if not found:
        return f"{taskfile.name} does not include {HYGIENE_TASKFILE}"
    problems = []
    for name, spec in found:
        excludes = spec.get("excludes") or []
        excluded = [t for t in (*HYGIENE_HOOK_TASKS, *HYGIENE_HOOK_DEPS) if t in excludes]
        if spec.get("flatten") is not True:
            problems.append(f"its include `{name}` is not `flatten: true`, so the tasks are `{name}:hygiene:staged`")
        elif spec.get("internal") is True:
            problems.append(f"its include `{name}` is `internal: true`, so `task` cannot call the tasks")
        elif excluded:
            problems.append(f"its include `{name}` excludes {', '.join(excluded)}")
        else:
            return ""
    return f"{taskfile.name} includes {HYGIENE_TASKFILE}, but " + "; ".join(problems)


def check_hygiene_include(root: Path, rel: str, version: str) -> list[str]:
    """For a repository that lists the hygiene fragment: its hooks call `task hygiene:staged` and `task hygiene:diff`,
    which fail every commit and push unless the Taskfile's include provides them, so drift names the include."""
    taskfile = next((root / n for n in TASKFILES if (root / n).is_file()), None)
    problem = hygiene_include_problem(taskfile) if taskfile else "there is no Taskfile.yml"
    if not problem:
        return []
    tag = version if version.startswith("v") else f"v{version}"
    include = f"hygiene: {{taskfile: {CIWF_REPO}.git//{HYGIENE_TASKFILE}?ref={tag}, flatten: true}}"
    return [
        (
            f"{rel}: the hygiene hooks run `task hygiene:staged` and `task hygiene:diff`, but {problem}; "
            f"add `{include}` to its includes (docs/taskfiles.md)"
        )
    ]


def check(root: Path) -> list[str]:
    manifest = mf.load(root)
    if manifest is None:
        return []
    presets = presets_dir()
    errors = []
    for entry in manifest.entries:
        if entry.mode != "local":
            errors += _check_entry(root, presets, entry, manifest.version)
    return errors


def main(argv: list[str]) -> int:
    del argv
    try:
        errors = check(Path.cwd())
    except mf.ManifestError as exc:
        errors = [str(exc)]
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0
