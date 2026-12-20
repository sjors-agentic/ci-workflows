"""actions/validate-config: YAML lint and schema checks of config files (design §4.5, docs/validate-config.md).

Sub-checks, each switched by an input (all on by default):

- yamllint: every YAML file, with the repository's .yamllint* or presets/yamllint/yamllint.yml;
- schemastore: the catalog's YAML and JSON globs, validated by Sourcemeta `jsonschema validate`.
  Sourcemeta reads YAML 1.2 (an `on:` key stays a string) and validates each document of a
  multi-document file;
- taplo: the catalog's TOML globs, through `taplo lint --schema`;
- cargo-target-dir: a workflow or action `env:` may not point CARGO_TARGET_DIR outside the workspace.

A file a glob maps that fails to parse is a failure, never a skip.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable

from ciwf import gha, languages
from ciwf.gha import CiwfError

DEFAULT_EXCLUDE = "archive/**,**/fixtures/**,**/node_modules/**"
YAMLLINT_CONFIGS = (".yamllint", ".yamllint.yml", ".yamllint.yaml")
TARGET_VARS = ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR")
WORKSPACE_REF = re.compile(r"^(\$\{\{\s*github\.workspace\s*\}\}|\$\{?GITHUB_WORKSPACE\}?)(/|$)")


def glob_regex(pattern: str) -> re.Pattern[str]:
    """A path glob: `**/` is any number of directories, `*` and `?` stay inside one segment, `{a,b}`
    is a choice."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            end = pattern.index("}", i)
            out.append("(?:" + "|".join(re.escape(p) for p in pattern[i + 1 : end].split(",")) + ")")
            i = end + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def matches(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_regex(p).match(path) for p in patterns)


def selects(entry: dict, rel: str, toml: bool) -> bool:
    return (entry["format"] == "toml") == toml and matches(rel, entry["files"]) and not matches(rel, entry["exclude"])


def load_catalog(path: str, extra: str, workspace: str) -> list[dict]:
    """Catalog entries [{files, schema (absolute path), format}], the caller's `extra` appended."""
    with open(path, encoding="utf-8") as f:
        catalog = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    entries = [
        {
            "files": e["files"],
            "exclude": e.get("exclude", []),
            "schema": os.path.join(base, e["schema"]) if e.get("schema") else "",
            "resolve": [os.path.join(base, r) for r in e.get("resolve", [])],
            "format": e.get("format", "yaml"),
            "tool": e.get("tool", ""),
        }
        for e in catalog["entries"]
    ]
    try:
        more = json.loads(extra.strip() or "[]")
    except json.JSONDecodeError as exc:
        raise CiwfError(f"extra must be a JSON array of {{glob, schema}} objects: {exc}") from exc
    if not isinstance(more, list):
        raise CiwfError("extra must be a JSON array of {glob, schema} objects")
    for e in more:
        if not isinstance(e, dict) or not isinstance(e.get("glob"), str) or not isinstance(e.get("schema"), str):
            raise CiwfError(f"extra: each entry needs a glob and a schema path, got {e!r}")
        schema = os.path.join(workspace, e["schema"])
        if not os.path.isfile(schema):
            raise CiwfError(f"extra: schema {e['schema']} does not exist")
        fmt = "toml" if e["glob"].endswith(".toml") else "yaml"
        entries.append({"files": [e["glob"]], "exclude": [], "schema": schema, "resolve": [], "format": fmt})
    return entries


def capture(cmd: list[str], cwd: str) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    return p.returncode, p.stdout + p.stderr


def first_error(output: str) -> tuple[str, int | None]:
    """Sourcemeta --json output: the first error message and its line."""
    text = output[output.find("{") :] if "{" in output else ""
    decoder = json.JSONDecoder()
    while text:
        try:
            obj, end = decoder.raw_decode(text)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            if obj.get("errors"):
                e = obj["errors"][0]
                pos = e.get("instancePosition") or [None]
                return f"{e.get('error')} at '{e.get('instanceLocation') or '/'}'", pos[0]
            if obj.get("error"):
                return f"parse error: {obj['error']}", obj.get("line")
        text = text[end:].lstrip()
        text = text[text.find("{") :] if "{" in text else ""
    return output.strip().splitlines()[-1] if output.strip() else "failed", None


Runner = Callable[[list[str], str], tuple[int, str]]


def run_schemastore(paths: dict[str, str], entries: list[dict], workspace: str, run: Runner = capture) -> dict:
    """paths: workspace-relative path (for the tool and the annotation) -> root-relative path (for the globs)."""
    failed, errors, checked = [], 0, 0
    tmp = tempfile.mkdtemp(prefix="ciwf-config-")
    for path, rel in paths.items():
        for e in entries:
            if not selects(e, rel, toml=False):
                continue
            checked += 1
            if e.get("tool") == "validate-pyproject":
                failed += run_validate_pyproject(path, workspace, run)
                continue
            instance = path
            if e["format"] == "toml-json":
                instance = toml_as_json(os.path.join(workspace, path), tmp)
                if instance is None:
                    failed.append(path)
                    continue
            resolve = [a for r in e["resolve"] for a in ("--resolve", r)]
            rc, out = run(["jsonschema", "validate", "--json", *resolve, e["schema"], instance], workspace)
            if rc == 0:
                continue
            if rc == 127:
                errors += 1
                gha.annotate("error", "validate-config: jsonschema (Sourcemeta) is not on PATH")
                continue
            msg, line = first_error(out)
            # A converted TOML file has no line numbers of its own; name the file only.
            line = None if instance != path else line
            gha.annotate("error", f"schema {os.path.basename(e['schema'])}: {msg}", file=path, line=line)
            failed.append(path)
    shutil.rmtree(tmp, ignore_errors=True)
    return summarize(checked, failed, errors)


def run_validate_pyproject(path: str, workspace: str, run: Runner) -> list[str]:
    """pyproject.toml through validate-pyproject: its bundled PyPA schemas for [project] and
    [build-system], offline. -> [path] when it fails."""
    # -I: the caller's workspace is the working directory, and its modules must not shadow the tool.
    rc, out = run([sys.executable, "-I", "-m", "validate_pyproject", path], workspace)
    if rc == 0:
        return []
    lines = out.strip().splitlines()
    msg = next((ln.split("ValidationError:", 1)[1].strip() for ln in lines if "ValidationError:" in ln), "")
    gha.annotate("error", f"validate-pyproject: {msg or (lines[-1] if lines else f'exit {rc}')}", file=path)
    return [path]


def toml_as_json(path: str, tmp: str) -> str | None:
    """A TOML file as a JSON instance for Sourcemeta, or None (annotated) when it does not parse."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        gha.annotate("error", f"TOML parse error: {exc}", file=os.path.relpath(path))
        return None
    out = os.path.join(tmp, f"{len(os.listdir(tmp))}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, default=str)  # TOML dates become strings, as in JSON documents
    return out


def run_taplo(paths: dict[str, str], entries: list[dict], workspace: str, run: Runner = capture) -> dict:
    failed, errors, checked = [], 0, 0
    for path, rel in paths.items():
        for e in entries:
            if not selects(e, rel, toml=True):
                continue
            checked += 1
            rc, out = run(["taplo", "lint", "--no-auto-config", "--schema", "file://" + e["schema"], path], workspace)
            if rc == 0:
                continue
            if rc == 127:
                errors += 1
                gha.annotate("error", "validate-config: taplo is not on PATH")
                continue
            msg = next((ln.strip() for ln in out.splitlines() if ln.strip().startswith("error")), "taplo lint failed")
            m = re.search(rf"{re.escape(path)}:(\d+):", out)
            gha.annotate(
                "error", f"schema {os.path.basename(e['schema'])}: {msg}", file=path, line=int(m.group(1)) if m else None
            )
            failed.append(path)
    return summarize(checked, failed, errors)


def run_yamllint(paths: list[str], config: str, workspace: str, run: Runner = capture) -> dict:
    if not paths:
        return summarize(0, [], 0)
    rc, out = run([sys.executable, "-I", "-m", "yamllint", "-f", "github", "-c", config, "--", *paths], workspace)
    print(out, end="")
    if rc not in (0, 1, 2):
        gha.annotate("error", f"validate-config: yamllint could not run (exit {rc})")
        return {"status": "error", "files": len(paths), "failed": []}
    failed = sorted({m.group(1) for m in re.finditer(r"^::error file=([^,]+),", out, re.MULTILINE)})
    if rc == 1 and not failed:
        # yamllint itself failed (a missing or broken config): no file was checked.
        gha.annotate("error", f"validate-config: yamllint failed without a file finding (exit {rc}); see its output above")
        return {"status": "error", "files": len(paths), "failed": []}
    return summarize(len(paths), failed, 0)


WINDOWS_ABSOLUTE = re.compile(r"^([A-Za-z]:|[\\/]{2})")


def climbs(path: str, separators: str) -> bool:
    """Whether a relative path climbs out of its base under one reading of its separators, with `..`
    compared as a whole component (`..cache` is a name)."""
    depth = 0
    for part in re.split(separators, path):
        if part == "..":
            depth -= 1
            if depth < 0:
                return True
        elif part not in ("", "."):
            depth += 1
    return False


def escapes(path: str) -> bool:
    """Whether a relative path climbs out of its base on any runner OS. POSIX reads only `/` as a
    separator, so in `a\\b/../..` the first component is the name `a\\b` and the path leaves; Windows reads
    `/` and `\\`, so `..\\..` leaves. Each reading is judged on its own: a path that escapes under
    either one is out."""
    return climbs(path, r"/+") or climbs(path, r"[\\/]+")


def bad_target(value: object) -> bool:
    """A workflow CARGO_TARGET_DIR that leaves the workspace, judged for any runner OS."""
    if not isinstance(value, str) or not value:
        return False
    if WORKSPACE_REF.match(value):
        return escapes(WORKSPACE_REF.sub("", value))
    if value.startswith(("/", "\\", "~", "$", "%")) or WINDOWS_ABSOLUTE.match(value):
        return True
    return escapes(value)


def env_maps(doc: object) -> Iterable[dict]:
    """Every `env:` mapping of a workflow (top level, jobs, steps) or an action (runs.steps)."""
    if not isinstance(doc, dict):
        return
    if isinstance(doc.get("env"), dict):
        yield doc["env"]
    jobs = doc["jobs"] if isinstance(doc.get("jobs"), dict) else {}
    steps_lists = [doc.get("runs", {}).get("steps") if isinstance(doc.get("runs"), dict) else None]
    for job in jobs.values():
        if isinstance(job, dict):
            if isinstance(job.get("env"), dict):
                yield job["env"]
            steps_lists.append(job.get("steps"))
    for steps in steps_lists:
        for step in steps if isinstance(steps, list) else []:
            if isinstance(step, dict) and isinstance(step.get("env"), dict):
                yield step["env"]


def run_cargo_target_dir(paths: list[str], workspace: str) -> dict:
    import yaml  # yamllint's dependency, present in the composite's uv environment

    failed: list[str] = []
    checked = 0
    for path in paths:
        name = os.path.basename(path)
        if not (re.search(r"(^|/)\.github/workflows/[^/]+\.ya?ml$", path) or name in ("action.yml", "action.yaml")):
            continue
        checked += 1
        try:
            with open(os.path.join(workspace, path), encoding="utf-8") as f:
                docs = list(yaml.safe_load_all(f))
        except (yaml.YAMLError, OSError, UnicodeDecodeError):
            continue  # yamllint and the schema check report a file that does not parse
        for doc in docs:
            for env in env_maps(doc):
                for var in TARGET_VARS:
                    if bad_target(env.get(var)):
                        gha.annotate(
                            "error",
                            f"{var}={env[var]} is outside the workspace; use a path under ${{{{ github.workspace }}}} "
                            "or remove it (sccache shares compiler output, ops-no-global-cargo-target)",
                            file=path,
                        )
                        if path not in failed:
                            failed.append(path)
    return summarize(checked, failed, 0)


def summarize(checked: int, failed: list[str], errors: int) -> dict:
    status = "error" if errors else ("fail" if failed else ("pass" if checked else "empty"))
    return {"status": status, "files": checked, "failed": failed}


def verdict(results: dict[str, dict]) -> str:
    statuses = [r["status"] for r in results.values() if r["status"] != "off"]
    for s in ("error", "fail", "pass"):
        if s in statuses:
            return s
    return "empty"


def main() -> int:
    workspace = os.path.realpath(gha.env("CIWF_WORKSPACE") or os.getcwd())
    os.chdir(workspace)
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    if not os.path.isdir(root):
        raise CiwfError(f"root '{root}' is not a directory in the repository")
    presets = gha.env("CIWF_PRESETS")
    excludes = [g.strip() for g in gha.env("CIWF_EXCLUDE", DEFAULT_EXCLUDE).split(",") if g.strip()]
    # Excludes are root-relative globs where `**/` also matches no directory, as in the catalog.
    rels = [p for p in languages.list_files(root, []) if not matches(p, excludes)]
    paths = [gha.from_root(p, root) for p in rels]
    rel_of = dict(zip(paths, rels, strict=True))
    yaml_paths = [p for p in paths if p.endswith((".yml", ".yaml")) or os.path.basename(p) == ".yamllint"]
    results: dict[str, dict] = {}
    if gha.env_bool("CIWF_YAMLLINT", True):
        cfg = gha.env("CIWF_YAMLLINT_CONFIG", "auto")
        if cfg == "auto":
            own = next((os.path.join(root, c) for c in YAMLLINT_CONFIGS if os.path.isfile(os.path.join(root, c))), "")
            cfg = own or os.path.join(presets, "yamllint", "yamllint.yml")
        results["yamllint"] = run_yamllint(yaml_paths, cfg, workspace)
    else:
        results["yamllint"] = {"status": "off"}
    schemastore, taplo = gha.env_bool("CIWF_SCHEMASTORE", True), gha.env_bool("CIWF_TAPLO", True)
    if schemastore or taplo:
        entries = load_catalog(
            gha.env("CIWF_CATALOG") or os.path.join(presets, "schemas", "catalog.json"), gha.env("CIWF_EXTRA"), workspace
        )
        # Globs match root-relative paths; the tools and annotations get workspace-relative ones.
        results["schemastore"] = run_schemastore(rel_of, entries, workspace) if schemastore else {"status": "off"}
        results["taplo"] = run_taplo(rel_of, entries, workspace) if taplo else {"status": "off"}
    else:
        results["schemastore"] = results["taplo"] = {"status": "off"}
    results["cargo-target-dir"] = (
        run_cargo_target_dir(paths, workspace) if gha.env_bool("CIWF_CARGO_TARGET_DIR", True) else {"status": "off"}
    )
    v = verdict(results)
    gha.write_outputs({"verdict": v, "results": json.dumps(results, separators=(",", ":"))})
    lines = [f"### validate-config: {v}", "", f"Root: `{root}`.", "", "| Check | Status | Files | Failed |", "|---|---|---|---|"]
    for name, r in results.items():
        lines.append(f"| {name} | {r['status']} | {r.get('files', '')} | {', '.join(r.get('failed', []))} |")
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 1 if v in ("fail", "error") and gha.env_bool("CIWF_ENFORCE", True) else 0


if __name__ == "__main__":
    gha.run_main(main)
