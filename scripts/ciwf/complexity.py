"""Cognitive complexity for the hygiene `complexity` check, in CI and in the local tasks (docs/hygiene.md).

One tool per language, never two:

- python: complexipy;
- js: Biome's noExcessiveCognitiveComplexity when the repository's Biome config sets it to error, else lizard;
- go: gocognit when the repository's golangci-lint config enables it, else lizard;
- rust, and every other language lizard reads: lizard -Ecognitive.

A function is `file::name`, root-relative, with `#2`, `#3` for a name repeated in one file. Two rule sets judge
the functions over the limit:

- diff (pull_request, merge_group, the local diff and staged tasks): a function fails when it is new or its score
  rose against the base. One that is unchanged or lower passes, with a warning that names it.
- full (every other event): a function fails unless `.ciwf/complexity-baseline.json` allows its score. An entry
  that is gone, at or under the limit, or above the function's score is a prune warning: the ratchet only shrinks.

Function length (over 80 lines) and argument count (over 5) are report-only, from lizard's columns.
"""

from __future__ import annotations

import csv
import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable

from ciwf import gha
from ciwf.gha import CiwfError

# Generated code and build output: never measured. presets/jscpd/.jscpd.json and jscpd's built-in ignores hold
# the same list.
GENERATED_GLOBS = (
    "**/node_modules/**", "**/vendor/**", "**/target/**", "**/dist/**", "**/build/**", "**/.venv/**", "**/__pycache__/**",
    "**/*.min.js", "**/*.pb.go", "**/*_pb2.py", "**/*_pb2_grpc.py", "**/*.generated.*", "**/*_generated.*", "**/*.lock",
    "**/package-lock.json", "**/pnpm-lock.yaml", "**/Cargo.lock", "**/go.sum", "**/*.snap",
)  # fmt: skip
PY_EXT = (".py",)
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
GO_EXT = (".go",)
RS_EXT = (".rs",)
# The other languages lizard reads; lizard measures them whatever the `languages` input says.
LIZARD_OTHER_EXT = (
    ".java", ".kt", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".lua",
)  # fmt: skip
BASELINE = ".ciwf/complexity-baseline.json"
LENGTH_LIMIT = 80
PARAM_LIMIT = 5
BIOME_RULE = "noExcessiveCognitiveComplexity"
BIOME_MESSAGE = re.compile(r"complexity of (\d+)")
GOLANGCI_CONFIGS = (".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json")
BIOME_CONFIGS = ("biome.json", "biome.jsonc")
CHUNK = 1000  # files per tool call, well under ARG_MAX

# The tool pins. actions/hygiene/action.yml carries the same values for CI (Renovate bumps them there);
# tests/test_hygiene.py keeps the two equal. An environment variable of the same name wins.
PINS = {
    "VULTURE_VERSION": "2.16",
    "DEPTRY_VERSION": "0.25.1",
    "DEADCODE_VERSION": "v0.54.0",
    "LIZARD_VERSION": "1.26.2",
    "COMPLEXIPY_VERSION": "9.0.0",
    "GOCOGNIT_VERSION": "v1.3.0",
    "UV_EXCLUDE_NEWER": "2026-12-21T00:00:00Z",
}


def pin(name: str) -> str:
    return gha.env(name) or PINS[name]


def run(cmd: list[str], **kw) -> int:
    return gha.run(cmd, **kw)


def uvx(package: str, version_var: str, command: str = "") -> list[str]:
    """A pinned PyPI tool: the installed one on PATH (CI installs it), else `uvx` at the pinned version (local)."""
    name = command or package
    if shutil.which(name):
        return [name]
    spec = f"{package}=={pin(version_var)}"
    newer = ["--exclude-newer", pin("UV_EXCLUDE_NEWER")]
    return ["uvx", *newer, *(["--from", spec, name] if command else [spec])]


def in_ci() -> bool:
    return any(os.environ.get(name, "").lower() in ("true", "1") for name in ("CI", "GITHUB_ACTIONS"))


def gocognit_cmd() -> list[str]:
    if shutil.which("gocognit"):
        return ["gocognit"]
    return ["go", "run", f"github.com/uudashr/gocognit/cmd/gocognit@{pin('GOCOGNIT_VERSION')}"]


def biome_cmd(root: str) -> list[str] | None:
    """CI runs only the Biome that actions/hygiene downloaded and checked against its sha256 (CIWF_BIOME_BIN): a
    repository's node_modules/.bin/biome is the repository's code, which a fork's pull request controls. A local
    task takes Biome from PATH, else from node_modules/.bin."""
    if in_ci():
        verified = gha.env("CIWF_BIOME_BIN")
        return [verified] if verified and os.path.isfile(verified) and os.access(verified, os.X_OK) else None
    local = os.path.join(root, "node_modules", ".bin", "biome")
    if shutil.which("biome"):
        return ["biome"]
    return [os.path.abspath(local)] if os.path.isfile(local) else None


# --- which tool measures which file ----------------------------------------------------------------------------


def is_generated(path: str) -> bool:
    """`path` is root-relative; the globs are `**/...`, matched with and without the leading directory."""
    return any(fnmatch.fnmatchcase(path, g) or fnmatch.fnmatchcase(path, g.removeprefix("**/")) for g in GENERATED_GLOBS)


def language_of(path: str) -> str:
    if path.endswith(PY_EXT):
        return "python"
    if path.endswith(JS_EXT):
        return "js"
    if path.endswith(GO_EXT):
        return "go"
    if path.endswith(RS_EXT):
        return "rust"
    if path.endswith(LIZARD_OTHER_EXT):
        return "other"
    return ""


def loads_jsonc(text: str):
    """JSON with // and /* */ comments and trailing commas (biome.jsonc)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif text.startswith("//", i):
            i = text.find("\n", i) if "\n" in text[i:] else n
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(c)
            i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def load_biome(config_path: str) -> dict:
    """A Biome config file. Raises CiwfError when it cannot be read, does not parse, or is not an object."""
    try:
        with open(config_path, encoding="utf-8") as f:
            data = loads_jsonc(f.read())
    except OSError as exc:
        raise CiwfError(f"{config_path}: unreadable Biome config: {exc}") from exc
    except ValueError as exc:
        raise CiwfError(f"{config_path}: Biome config does not parse: {exc}") from exc
    if not isinstance(data, dict):
        raise CiwfError(f"{config_path}: a Biome config is a JSON object")
    return data


def biome_extends(data: dict, config_path: str) -> list[str]:
    """The local files `extends` names, relative to the config. A package name is not followed."""
    extends = data.get("extends", [])
    extends = [extends] if isinstance(extends, str) else extends
    if not isinstance(extends, list) or not all(isinstance(e, str) for e in extends):
        raise CiwfError(f"{config_path}: Biome `extends` is a string or a list of strings")
    return [e for e in extends if e.endswith((".json", ".jsonc")) and not os.path.isabs(e)]


def typed(data: dict, key: str, kind: type, config_path: str, default=None):
    """data[key] when it is a `kind` (default: an empty one); CiwfError naming the key otherwise."""
    value = data.get(key, kind() if default is None else default)
    if not isinstance(value, kind):
        raise CiwfError(f"{config_path}: Biome `{key}` is a {kind.__name__}, not {type(value).__name__}")
    return value


def biome_level(config_path: str, depth: int = 0) -> str:
    """The level the config gives noExcessiveCognitiveComplexity: its own setting, else the last local `extends`
    that sets it; '' when none does. Raises CiwfError on a config that does not parse."""
    data = load_biome(config_path)
    linter = typed(data, "linter", dict, config_path)
    if typed(linter, "enabled", bool, config_path, True) is False:
        return "off"
    group = typed(typed(linter, "rules", dict, config_path), "complexity", dict, config_path)
    rule = group.get(BIOME_RULE, "")
    if not isinstance(rule, (str, dict)):
        raise CiwfError(f"{config_path}: `{BIOME_RULE}` is a level or an object")
    level = rule if isinstance(rule, str) else typed(rule, "level", str, config_path, "")
    if level:
        return level
    for ext in reversed(biome_extends(data, config_path)):
        if depth < 3 and (got := biome_level(os.path.join(os.path.dirname(config_path), ext), depth + 1)):
            return got
    return ""


def biome_config(root: str) -> str:
    """The root's Biome config file when it sets the complexity rule to error, else ''."""
    for name in BIOME_CONFIGS:
        path = os.path.join(root, name)
        if os.path.isfile(path):
            return path if biome_level(path) == "error" else ""
    return ""


def biome_config_files(path: str, depth: int = 0) -> list[str]:
    """The config file and the local files its `extends` chain names."""
    out = [path]
    for ext in biome_extends(load_biome(path), path) if depth < 3 else []:
        out += biome_config_files(os.path.normpath(os.path.join(os.path.dirname(path), ext)), depth + 1)
    return out


def copy_biome_config(root: str, dest: str) -> None:
    """Copy the root's Biome config and its local extends into `dest`, at the same relative paths, so Biome reads the
    base's files with the head's rules and `files.includes`."""
    config = biome_config(root)
    if not config:
        return
    top = os.path.abspath(root)
    for path in biome_config_files(config):
        rel = os.path.relpath(os.path.abspath(path), top)
        if rel.startswith("..") or not os.path.isfile(path):
            continue
        os.makedirs(os.path.dirname(os.path.join(dest, rel)) or dest, exist_ok=True)
        shutil.copyfile(path, os.path.join(dest, rel))


def _yaml_list(value: str) -> set[str]:
    return {w.strip().strip("'\"") for w in value.strip().strip("[]").split(",") if w.strip()}


def golangci_yaml_enables(text: str) -> bool:
    """`linters.enable` lists gocognit, or `linters.default: all` (v1: `enable-all: true`) and `disable` does not."""
    lists: dict[str, set[str]] = {"enable": set(), "disable": set()}
    every, in_linters, child, current = False, False, None, ""
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent == 0:
            in_linters, child, current = body.startswith("linters:"), None, ""
            continue
        if not in_linters:
            continue
        child = indent if child is None else child
        if indent == child:
            key, _, value = body.partition(":")
            current = key.strip() if not value.strip() else ""
            if key in lists and value.strip():
                lists[key] |= _yaml_list(value)
            elif key == "default":
                every = value.strip() == "all"
            elif key == "enable-all":
                every = value.strip() == "true"
        elif current in lists and body.startswith("- "):
            lists[current].add(body[2:].strip().strip("'\""))
    return "gocognit" not in lists["disable"] and ("gocognit" in lists["enable"] or every)


def golangci_enables_gocognit(root: str) -> bool:
    for name in GOLANGCI_CONFIGS:
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if name.endswith((".yml", ".yaml")):
                return golangci_yaml_enables(text)
            data = tomllib.loads(text) if name.endswith(".toml") else json.loads(text)
        except (OSError, ValueError) as exc:
            raise CiwfError(f"{name}: unreadable golangci-lint config: {exc}") from exc
        linters = data.get("linters", {}) if isinstance(data, dict) else None
        if not isinstance(linters, dict):
            raise CiwfError(f"{name}: `linters` is a table")
        lists = {key: linters.get(key, []) for key in ("enable", "disable")}
        for key, value in lists.items():
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise CiwfError(f"{name}: `linters.{key}` is a list of strings")
        if not isinstance(linters.get("default", ""), str) or not isinstance(linters.get("enable-all", False), bool):
            raise CiwfError(f"{name}: `linters.default` is a string and `linters.enable-all` a boolean")
        every = linters.get("default") == "all" or linters.get("enable-all") is True
        return "gocognit" not in lists["disable"] and ("gocognit" in lists["enable"] or every)
    return False


def select_tools(root: str, resolved: list[str]) -> dict[str, str]:
    """language -> tool. A language the `languages` input leaves out is not measured; `other` always is. Reads the
    Biome and golangci-lint configs, so call it only when the complexity check runs; raises CiwfError when one does
    not parse."""
    # Languages first: a language left out never has its config read.
    pick = {
        "python": lambda: "complexipy",
        "js": lambda: "biome" if biome_config(root) else "lizard",
        "go": lambda: "gocognit" if golangci_enables_gocognit(root) else "lizard",
        "rust": lambda: "lizard",
    }
    return {**{lang: choose() for lang, choose in pick.items() if lang in resolved}, "other": "lizard"}


def measurable(path: str) -> bool:
    """A file some complexity tool measures: the plan's test of whether a change calls for the check."""
    return bool(language_of(path)) and not is_generated(path)


def measured(files: list[str], tools: dict[str, str]) -> dict[str, list[str]]:
    """tool -> the root-relative files it measures, generated code left out."""
    out: dict[str, list[str]] = {}
    for path in files:
        tool = tools.get(language_of(path))
        if tool and not is_generated(path):
            out.setdefault(tool, []).append(path)
    return out


# --- running the tools -----------------------------------------------------------------------------------------


def func(file: str, name: str, line: int, score: int, tool: str, length: int = 0, params: int = 0) -> dict:
    return {"file": file, "name": name, "line": max(int(line or 1), 1), "score": int(score), "tool": tool,
            "length": length, "params": params}  # fmt: skip


def chunks(items: list[str]) -> list[list[str]]:
    return [items[i : i + CHUNK] for i in range(0, len(items), CHUNK)]


def parse_complexipy(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [func(r["path"], r["function_name"], r.get("line_start", 1), r["complexity"], "complexipy") for r in data]


def parse_lizard_csv(path: str) -> list[dict]:
    """lizard --csv -Ecognitive: nloc, ccn, token, param, length, location, file, name, long name, start, end, cognitive."""
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 12 or not row[11].isdigit():
                continue
            file = os.path.normpath(row[6]).replace(os.sep, "/")
            out.append(func(file, row[7], int(row[9]), int(row[11]), "lizard", int(row[4]), int(row[3])))
    return out


def parse_lizard_aliased(path: str, aliases: dict[str, str]) -> list[dict]:
    """parse_lizard_csv, with each `.ts` copy's path mapped back to its `.mts`/`.cts` file."""
    return [{**f, "file": aliases.get(f["file"], f["file"])} for f in parse_lizard_csv(path)]


def biome_name(lines: list[str], line: int, column: int, ordinal: int) -> str:
    """Biome points at the function's name, or at `=>` for an arrow: take the identifier there, else the name the
    line assigns (`const x = (...) =>`, `x: function`), else `<anonymous>`."""
    text = lines[line - 1] if 0 < line <= len(lines) else ""
    if m := re.match(r"[A-Za-z_$][\w$]*", text[max(column - 1, 0) :]):
        return m.group(0)
    if m := re.search(r"([A-Za-z_$][\w$]*)\s*[:=]\s*(?:async\s+)?(?:function\b|\(|[A-Za-z_$][\w$]*\s*=>)", text):
        return m.group(1)
    return f"<anonymous {ordinal}>"


def parse_biome(path: str, cwd: str) -> list[dict]:
    """The rule's diagnostics. Any other diagnostic (`parse`, an internal or file error) means Biome could not
    measure a file it was given: CiwfError, not a clean result."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out, sources = [], {}
    diagnostics = data.get("diagnostics") or []
    other = [d for d in diagnostics if not str(d.get("category", "")).endswith(BIOME_RULE)]
    if other:
        where = (other[0].get("location") or {}).get("path") or "?"
        raise CiwfError(f"biome could not analyse {len(other)} file(s): {other[0].get('category')} in {where}")
    for n, d in enumerate(diagnostics):
        m = BIOME_MESSAGE.search(d.get("message", ""))
        loc = d.get("location") or {}
        file = os.path.normpath(loc.get("path", "")).replace(os.sep, "/")
        if not m or not file:
            continue
        if file not in sources:
            try:
                with open(os.path.join(cwd, file), encoding="utf-8", errors="replace") as src:
                    sources[file] = src.read().splitlines()
            except OSError:
                sources[file] = []
        start = loc.get("start") or {}
        line, column = int(start.get("line", 1)), int(start.get("column", 1))
        out.append(func(file, biome_name(sources[file], line, column, n), line, int(m.group(1)), "biome"))
    return out


def parse_gocognit(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    out = []
    for s in (json.loads(text) if text else None) or []:
        pos = s.get("Pos") or {}
        file = os.path.normpath(pos.get("Filename", "")).replace(os.sep, "/")
        out.append(func(file, s["FuncName"], pos.get("Line", 1), s["Complexity"], "gocognit"))
    return out


# Tools that report each file path as it was given: a run can mix relative head paths and absolute base paths.
ECHOES_PATHS = ("complexipy", "lizard")


def measure(tool: str, files: list[str], cwd: str, work: str, limit: int, tool_root: str = "") -> list[dict]:
    """Run `tool` on `files` (relative to `cwd`); every function it reports, paths relative to `cwd`. `tool_root` is
    where a repository-local Biome lives (node_modules/.bin), when `cwd` is a copy of the base.
    Raises CiwfError when the tool cannot run or its output does not parse."""
    os.makedirs(work, exist_ok=True)
    found: list[dict] = []
    for i, part in enumerate(chunks(files)):
        out, err = os.path.join(work, f"{tool}-{i}.out"), os.path.join(work, f"{tool}-{i}.err")
        parse: Callable[[str], list[dict]]
        # Each tool exits 0 when it measured every file. complexipy exits 1 on a file it cannot parse, gocognit on a
        # parse error or a failed `go run` build, lizard on a crash: a failure, never zero findings.
        ok_codes: tuple[int, ...] = (0,)
        if tool == "complexipy":
            cmd = [*uvx("complexipy", "COMPLEXIPY_VERSION"), *part, "--output-format", "json", "--output", out,
                   "--ignore-complexity", "--quiet", "--cache-dir", os.path.join(work, "complexipy-cache")]  # fmt: skip
            rc = run(cmd, cwd=cwd, stderr=err)
            parse = parse_complexipy
        elif tool == "lizard":
            given, aliases = lizard_inputs(part, cwd, os.path.join(work, f"ts-alias-{i}"))
            rc = run([*uvx("lizard", "LIZARD_VERSION"), "-Ecognitive", "--csv", *given], cwd=cwd, stdout=out, stderr=err)
            parse = functools.partial(parse_lizard_aliased, aliases=aliases)
        elif tool == "gocognit":
            # No -over: every function's score, which the diff rule compares; gocognit then exits 0 unless it failed.
            rc = run([*gocognit_cmd(), "-json", *part], cwd=cwd, stdout=out, stderr=err)
            parse = parse_gocognit
        elif tool == "biome":
            base = biome_cmd(tool_root or cwd)
            if base is None:
                where = "CIWF_BIOME_BIN, the install actions/hygiene checked" if in_ci() else "PATH or node_modules/.bin"
                raise CiwfError(f"biome: no Biome in {where}")
            cmd = [*base, "lint", f"--only=complexity/{BIOME_RULE}", "--reporter=json", "--max-diagnostics=none",
                   "--no-errors-on-unmatched", "--colors=off", *part]  # fmt: skip
            rc = run(cmd, cwd=cwd, stdout=out, stderr=err)
            # 1: diagnostics. parse_biome tells the rule's findings from files Biome could not analyse.
            ok_codes, parse = (0, 1), lambda p: parse_biome(p, cwd)
        else:
            raise CiwfError(f"unknown complexity tool {tool}")
        if rc not in ok_codes or not os.path.isfile(out):
            raise CiwfError(f"{tool} exited {rc}{tail(err)}")
        try:
            got = parse(out)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            raise CiwfError(f"unreadable {tool} output: {exc}") from exc
        if tool == "biome" and rc == 1 and not got:
            raise CiwfError(f"biome exited 1 with no finding{tail(err)}")
        found += got
    return found


# lizard 1.26.2 reads TypeScript by the `.ts` extension only; it skips `.mts` and `.cts` with exit 0 and no row.
LIZARD_TS_ALIAS = (".mts", ".cts")


def lizard_inputs(files: list[str], cwd: str, alias_dir: str) -> tuple[list[str], dict[str, str]]:
    """The paths to give lizard, with each `.mts`/`.cts` file copied to `<alias_dir>/<n>/<name>.ts`, and the map from
    a copy's path (as lizard reports it) back to the file's."""
    given, aliases = [], {}
    for n, path in enumerate(files):
        if not path.endswith(LIZARD_TS_ALIAS):
            given.append(path)
            continue
        copy = os.path.join(os.path.abspath(alias_dir), str(n), os.path.basename(path) + ".ts")
        os.makedirs(os.path.dirname(copy), exist_ok=True)
        shutil.copyfile(os.path.join(cwd, path), copy)
        given.append(copy)
        aliases[os.path.normpath(copy).replace(os.sep, "/")] = os.path.normpath(path).replace(os.sep, "/")
    return given, aliases


def tail(path: str) -> str:
    """': <the last line of a tool's stderr>', or ''."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return ""
    return f": {lines[-1][:300]}" if lines else ""


def measure_all(by_tool: dict[str, list[str]], cwd: str, work: str, limit: int, tool_root: str = "") -> list[dict]:
    found: list[dict] = []
    for tool, files in sorted(by_tool.items()):
        if files:
            found += measure(tool, files, cwd, os.path.join(work, tool), limit, tool_root)
    return found


# --- judging ---------------------------------------------------------------------------------------------------


def keyed(funcs: list[dict]) -> dict[str, dict]:
    """`file::name`, with `#2`, `#3` for a repeated name in one file, in line order."""
    out: dict[str, dict] = {}
    seen: dict[str, int] = {}
    for f in sorted(funcs, key=lambda x: (x["file"], x["line"])):
        key = f"{f['file']}::{f['name']}"
        seen[key] = seen.get(key, 0) + 1
        out[key if seen[key] == 1 else f"{key}#{seen[key]}"] = f
    return out


def over(funcs: list[dict], limit: int) -> dict[str, dict]:
    return {k: f for k, f in keyed(funcs).items() if f["score"] > limit}


def renamed(key: str, renames: dict[str, str]) -> str:
    file, sep, rest = key.partition("::")
    return f"{renames.get(file, file)}{sep}{rest}"


def judge_diff(head: list[dict], base: list[dict], limit: int, renames: dict[str, str] | None = None) -> dict:
    """Diff rules. `base` holds the base versions' functions, `renames` maps a base path to its head path."""
    before = {renamed(k, renames or {}): f["score"] for k, f in keyed(base).items()}
    failing, legacy = [], []
    for key, f in over(head, limit).items():
        was = before.get(key)
        entry = {**f, "key": key, "base": was}
        if was is None or was <= limit:
            failing.append({**entry, "why": "new over the limit" if was is None else f"rose from {was}"})
        elif f["score"] > was:
            failing.append({**entry, "why": f"rose from {was}"})
        else:
            legacy.append({**entry, "why": "unchanged" if f["score"] == was else f"lowered from {was}"})
    return {"failing": failing, "legacy": legacy, "prune": []}


def load_baseline(path: str) -> dict[str, int]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CiwfError(f"{BASELINE} does not parse: {exc}") from exc
    functions = data.get("functions") if isinstance(data, dict) else None
    if not isinstance(functions, dict) or not all(isinstance(v, int) for v in functions.values()):
        raise CiwfError(f'{BASELINE} must be an object with `functions`: {{"file::name": score}}')
    return functions


def judge_full(head: list[dict], baseline: dict[str, int], limit: int, scope: set[str] | None = None) -> dict:
    """Full rules against the baseline. `scope`, when set, is the files measured: a baseline entry elsewhere is not
    judged stale."""
    now = keyed(head)
    failing, legacy, prune = [], [], []
    for key, f in now.items():
        if f["score"] <= limit:
            continue
        allowed = baseline.get(key)
        entry = {**f, "key": key, "base": allowed}
        if allowed is None:
            failing.append({**entry, "why": "not in the baseline"})
        elif f["score"] > allowed:
            failing.append({**entry, "why": f"above its baseline {allowed}"})
        else:
            legacy.append({**entry, "why": f"baseline {allowed}"})
    for key, allowed in sorted(baseline.items()):
        if scope is not None and key.partition("::")[0] not in scope:
            continue
        f = now.get(key)
        if f is None:
            prune.append({"key": key, "why": "gone"})
        elif f["score"] <= limit:
            prune.append({"key": key, "why": f"now {f['score']}, at or under the limit {limit}"})
        elif f["score"] < allowed:
            prune.append({"key": key, "why": f"now {f['score']}, lower the entry from {allowed}"})
    return {"failing": failing, "legacy": legacy, "prune": prune}


def updated_baseline(baseline: dict[str, int], head: list[dict], limit: int, grow: bool) -> dict[str, int]:
    """The ratchet: lower each entry to the function's score and drop the ones that are gone or within the limit.
    Only `grow` adds an entry or raises one."""
    now = over(head, limit)
    out = {k: min(v, now[k]["score"]) for k, v in baseline.items() if k in now}
    if grow:
        out.update({k: f["score"] for k, f in now.items()})
    return dict(sorted(out.items()))


def write_baseline(path: str, functions: dict[str, int], limit: int, history: list[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    doc = {"limit": limit, "functions": functions, "grown": history}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")


def baseline_history(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    grown = data.get("grown") if isinstance(data, dict) else None
    return grown if isinstance(grown, list) else []


def report_only(funcs: list[dict]) -> list[dict]:
    """Functions over 80 lines or over 5 parameters (lizard's columns): reported, never failing."""
    return [f for f in funcs if f["length"] > LENGTH_LIMIT or f["params"] > PARAM_LIMIT]


# --- base trees ------------------------------------------------------------------------------------------------


def materialize(rev: str, paths: list[str], dest: str, cwd: str | None = None) -> list[str]:
    """Write `rev`'s version of each repository-relative path that exists there under `dest` (`rev` "": the index's,
    `git show :<path>`); return those paths.
    One `git cat-file --batch` reads them all: the pre-commit rule has a 2 s budget."""
    os.makedirs(dest, exist_ok=True)
    wanted = [p for p in paths if "\n" not in p]
    if not wanted:
        return []
    request = "".join(f"{rev}:{p}\n" for p in wanted).encode()
    out = subprocess.run(["git", "cat-file", "--batch"], input=request, cwd=cwd, capture_output=True, check=True).stdout
    present, i = [], 0
    for p in wanted:
        end = out.index(b"\n", i)
        header, i = out[i:end].decode(), end + 1
        if header.endswith((" missing", " ambiguous")):
            continue
        _, kind, size = header.rsplit(" ", 2)
        data, i = out[i : i + int(size)], i + int(size) + 1
        if kind != "blob":
            continue
        target = os.path.join(dest, p)
        os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
        with open(target, "wb") as f:
            f.write(data)
        present.append(p)
    return present
