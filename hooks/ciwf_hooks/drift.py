"""ciwf-presets-drift: the files the template wrote still match `.config/ciwf/MANIFEST.json`.

Synced and rendered files must match their recorded hash (design §16.3). A verified file is the
repository's own, and must hold every key of its preset: `rust/lints.toml` levels at least as
strict as the baseline, any other TOML preset with equal values.
"""

from __future__ import annotations

import tomllib
from importlib import resources
from pathlib import Path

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


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise mf.ManifestError(f"{path.name} is not valid TOML: {exc}") from exc


def _level(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("level"), str):
        return value["level"]
    return None


def _cargo_lints(cargo: dict) -> dict:
    lints = cargo.get("lints", {})
    if lints.get("workspace") is True or "workspace" in cargo:
        return cargo.get("workspace", {}).get("lints", {}) or lints
    return lints


def check_lints(rel: str, repo: dict, baseline: dict) -> list[str]:
    errors = []
    have_all = _cargo_lints(repo)
    where = "[workspace.lints]" if "workspace" in repo else "[lints]"
    for tool, table in baseline.items():
        have = have_all.get(tool, {})
        for name, want in table.items():
            want_level = _level(want) or ""
            got = _level(have.get(name))
            if got is None:
                errors.append(f"{rel}: {where}.{tool} lacks {name} (baseline {want_level})")
            elif LEVELS.get(got, -1) < LEVELS[want_level]:
                errors.append(f"{rel}: {where}.{tool}.{name} is {got}, below the baseline {want_level}")
    return errors


def check_keys(rel: str, repo: dict, baseline: dict, prefix: str = "") -> list[str]:
    errors = []
    for key, want in baseline.items():
        name = f"{prefix}{key}"
        if isinstance(want, dict):
            errors += check_keys(rel, repo.get(key, {}) if isinstance(repo.get(key), dict) else {}, want, f"{name}.")
        elif key not in repo:
            errors.append(f"{rel}: lacks {name} = {want!r}")
        elif repo[key] != want:
            errors.append(f"{rel}: {name} is {repo[key]!r}, the shared value is {want!r}")
    return errors


def check(root: Path) -> list[str]:
    manifest = mf.load(root)
    if manifest is None:
        return []
    presets = presets_dir()
    errors = []
    for entry in manifest.entries:
        path = root / entry.path
        if entry.mode == "local":
            continue
        if not path.is_file():
            errors.append(f"{entry.path} is missing; {mf.PATH} lists it as {entry.mode} (run copier update)")
            continue
        if entry.mode in ("synced", "rendered"):
            got = mf.shape(path) if entry.shape else mf.sha256(path)
            if got != (entry.shape or entry.sha256):
                fix = entry.override or OVERRIDES.get(entry.path) or "the template answers"
                part = " outside its with: values" if entry.shape else ""
                errors.append(
                    f"{entry.path} differs{part} from ci-workflows {manifest.version}; put the change in {fix} or upstream it"
                )
            continue
        preset = presets / entry.preset
        if preset.suffix != ".toml" or not preset.is_file():
            errors.append(f"{entry.path}: verified preset {entry.preset} is not a TOML preset of ci-workflows")
            continue
        baseline, repo = _load_toml(preset), _load_toml(path)
        errors += (
            check_lints(entry.path, repo, baseline)
            if entry.preset == "rust/lints.toml"
            else check_keys(entry.path, repo, baseline)
        )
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
