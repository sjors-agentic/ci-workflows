"""fuzz.yml: targets, command lines, the corpus cache rule, crash collection and the verdict (docs/fuzz.md).

    python -m ciwf.fuzz plan     # refuse a PR event, resolve targets, write the matrix and the cache decision
    python -m ciwf.fuzz run      # fuzz one target (one matrix leg), minimise its corpus when the run saves
    python -m ciwf.fuzz report   # merge the legs' results into the verdict, `crashes` and `targets-run`

A target is an `id` (root-relative) with an engine. `engine: rust` is bolero or cargo-fuzz, by `rust-harness`:

    bolero         [<dir>:]<fn>     a #[test] fn that calls bolero's check! in the package at <dir>
    cargo-fuzz     [<dir>:]<name>   a [[bin]] of <dir>/fuzz/Cargo.toml
    go             [<dir>:]<Fuzz>   a func Fuzz*(*testing.F) in a _test.go file of package <dir>
    atheris        <path>           a Python file that calls atheris.Setup
    jazzer         <path>           a *.fuzz.js, *.fuzz.cjs or *.fuzz.mjs file that exports `fuzz`
    schemathesis   schemathesis     the one OpenAPI or GraphQL service the caller starts
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from typing import Protocol

from ciwf import gha, lint
from ciwf.gha import CiwfError

# The `engine` input. `rust` runs the harness that `rust-harness` names.
INPUT_ENGINES = ("rust", "atheris", "go", "jazzer", "schemathesis")
RUST_HARNESSES = ("bolero", "cargo-fuzz")
FILE_ENGINES = ("atheris", "jazzer")
LIBFUZZER_ENGINES = ("bolero", "cargo-fuzz", "atheris", "jazzer")
SANITIZERS = ("address", "leak", "memory", "thread", "none")
CORPORA = ("cache", "none")
# Fuzzing is for the nightly or the heavy tier. A PR check would run it on every push and, on a fork,
# on code the repository's owner has not read.
REFUSED_EVENTS = ("pull_request", "pull_request_target", "merge_group")
# The corpus cache is saved only by these events, and only on the default branch. A dispatch run restores.
SAVE_EVENTS = ("schedule",)
# GitHub's limit on the legs of one matrix.
MAX_TARGETS = 256
# The engines whose evolving corpus is cached. Saving needs a minimiser (libFuzzer -merge=1). Go has none,
# and schemathesis has no corpus.
CORPUS_ENGINES = LIBFUZZER_ENGINES
SKIP_PARTS = {"node_modules", "vendor", "testdata", "target"}
# A `#[test] fn` (other attributes may sit between), and bolero's check! macro in a test body. Both are
# matched in source whose comments and literals are blanked.
RUST_TEST_FN = re.compile(r"#\[test\](?:\s*#\[[^\]]*\])*\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)")
BOLERO_CHECK = re.compile(r"\bcheck!\s*[(\[{]")
GO_FUZZ = re.compile(r"^func\s+(Fuzz\w*)\s*\(\s*\w+\s+\*testing\.F\s*\)", re.MULTILINE)
JAZZER_FILE = re.compile(r"\.fuzz\.[cm]?js$")
# libFuzzer names the input it stops on <kind>-<sha1>. slow-unit-* is a note, not a failure.
LIBFUZZER_CRASH = re.compile(r"^(crash|oom|timeout|leak)-[0-9a-f]{8,}$")


# --- the cache rule ---------------------------------------------------------------------------------


def cache_plan(cache: bool, corpus: str, event: str, ref: str, default_branch: str) -> tuple[bool, bool]:
    """(restore, save). Only a schedule run on the default branch saves the evolving corpus."""
    restore = cache and corpus == "cache"
    save = restore and event in SAVE_EVENTS and ref == f"refs/heads/{default_branch}"
    return restore, save


def target_path(t: dict, root: str) -> str:
    """The repository-relative target, the same whatever else the call selects: the file, or <dir>:<name>."""
    if t["engine"] in FILE_ENGINES:
        return gha.from_root(t["id"], root)
    return f"{os.path.normpath(gha.from_root(t['dir'], root))}:{t['name']}"


def work_name(engine: str, target: str) -> str:
    """fuzz-<engine>-<target>-<hash>: names a target's cache key and its work directory, whatever else the call selects.

    `target` is target_path(). The hash keeps two targets whose names slug alike apart. The work directory is
    part of the cache path, and actions/cache versions an entry by its path, so it cannot come from the
    selection-order slug.
    """
    digest = hashlib.sha256(f"{engine}\0{target}".encode()).hexdigest()[:10]
    return f"fuzz-{engine}-{gha.slug(target)[:60].strip('-')}-{digest}"


def cache_keys(engine: str, target: str, ref: str, run_id: str) -> tuple[str, str]:
    """(key, restore prefix): work_name()-<ref hash>-<run_id> and the same up to the run id.

    Actions lets a run on any ref fall back to a cache the default branch saved. The ref hash in the prefix
    makes a ref restore only what its own ref saved.
    """
    prefix = f"{work_name(engine, target)}-{hashlib.sha256(ref.encode()).hexdigest()[:8]}-"
    return prefix + run_id, prefix


# --- targets ----------------------------------------------------------------------------------------


def _skipped(path: str) -> bool:
    return any(part in SKIP_PARTS for part in path.split("/")[:-1])


def _target(engine: str, name: str, dir_: str) -> dict:
    return {"id": name if dir_ == "." else f"{dir_}:{name}", "engine": engine, "name": name, "dir": dir_}


def file_target(engine: str, path: str) -> dict:
    return {"id": path, "engine": engine, "name": os.path.basename(path), "dir": os.path.dirname(path) or "."}


def calls_atheris_setup(source: str) -> bool:
    """True when the Python source calls atheris.Setup (or an imported Setup); a name in a string or comment does not count."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    modules: set[str] = set()
    setups: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "atheris"}
        elif isinstance(node, ast.ImportFrom) and node.module == "atheris":
            setups |= {a.asname or a.name for a in node.names if a.name == "Setup"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "Setup" and isinstance(func.value, ast.Name):
            if func.value.id in modules:
                return True
        elif isinstance(func, ast.Name) and func.id in setups:
            return True
    return False


RUST_NOT_CODE = re.compile(r"""//[^\n]*|/\*|(?<!\w)b?r(#*)"|b?"|'(?:\\(?:u\{[^}]*\}|x..|.)|[^\\'\n])'""", re.DOTALL)
RUST_BLOCK_COMMENT_EDGE = re.compile(r"/\*|\*/")
RUST_STRING_END = re.compile(r'(?:\\.|[^"\\])*"', re.DOTALL)
RUST_BRACE = re.compile(r"[{}]")


def blank_rust_non_code(source: str) -> str:
    """The source with comments, string literals and char literals replaced by spaces, so offsets are unchanged."""
    out: list[str] = []
    pos = 0
    while m := RUST_NOT_CODE.search(source, pos):
        out.append(source[pos : m.start()])
        end = m.end()
        if m.group(0) == "/*":
            depth = 1
            while depth and (edge := RUST_BLOCK_COMMENT_EDGE.search(source, end)):
                depth += 1 if edge.group(0) == "/*" else -1
                end = edge.end()
            if depth:
                end = len(source)
        elif m.group(0)[0] not in "/'":  # a string: raw, byte or plain
            if m.group(1) is not None:
                close = source.find('"' + m.group(1), end)
                end = len(source) if close < 0 else close + 1 + len(m.group(1))
            else:
                closed = RUST_STRING_END.match(source, end)
                end = closed.end() if closed else len(source)
        out.append(" " * (end - m.start()))
        pos = end
    out.append(source[pos:])
    return "".join(out)


def _block_end(code: str, start: int) -> int:
    """The offset after the `}` that closes the `{` at or after `start`, or -1 for a fn without a body."""
    opening = code.find("{", start)
    if opening < 0 or ";" in code[start:opening]:
        return -1
    depth = 0
    for m in RUST_BRACE.finditer(code, opening):
        depth += 1 if m.group(0) == "{" else -1
        if not depth:
            return m.end()
    return len(code)


def bolero_tests(source: str, manifest: str = "") -> list[str]:
    """The `#[test] fn` names in Rust source whose body calls `check!`.

    A comment or a string never counts, and neither does a `check!` outside the fn's own braces. The macro
    counts when the source or the package's Cargo.toml (`manifest`) names bolero: a module may get `check!`
    through `use super::*`.
    """
    code = blank_rust_non_code(source)
    if "bolero" not in code and "bolero" not in manifest:
        return []
    found = []
    for m in RUST_TEST_FN.finditer(code):
        end = _block_end(code, m.end())
        if end >= 0 and BOLERO_CHECK.search(code, m.end(), end):
            found.append(m.group(1))
    return found


def discover(engine: str, files: list[str], read: Callable[[str], str]) -> list[dict]:
    """Every target the engine's conventions name, from root-relative tracked files, sorted by id."""
    found: list[dict] = []
    tracked = set(files)
    for path in sorted(f for f in files if not _skipped(f)):
        base = os.path.basename(path)
        dir_ = os.path.dirname(path) or "."
        if engine == "cargo-fuzz" and base == "Cargo.toml" and os.path.basename(dir_) == "fuzz":
            try:
                bins = tomllib.loads(read(path)).get("bin") or []
            except tomllib.TOMLDecodeError as exc:
                raise CiwfError(f"cannot parse {path}: {exc}") from exc
            parent = os.path.dirname(dir_) or "."
            found += [_target(engine, b["name"], parent) for b in bins if isinstance(b, dict) and b.get("name")]
        elif engine == "go" and path.endswith("_test.go"):
            found += [_target(engine, name, dir_) for name in GO_FUZZ.findall(read(path))]
        elif engine == "bolero" and path.endswith(".rs"):
            manifest = nearest(tracked, dir_, "Cargo.toml")
            package = os.path.dirname(manifest) or "."
            found += [_target(engine, name, package) for name in bolero_tests(read(path), read(manifest) if manifest else "")]
        elif (engine == "atheris" and path.endswith(".py") and calls_atheris_setup(read(path))) or (
            engine == "jazzer" and JAZZER_FILE.search(base)
        ):
            found.append(file_target(engine, path))
    # A Go function defined in both foo_linux_test.go and foo_windows_test.go is one target. So are two
    # bolero tests of one package that share a name: the run reports the ambiguity.
    return sorted({t["id"]: t for t in found}.values(), key=lambda t: t["id"])


def parse_targets(text: str) -> list[str] | None:
    """None for auto (or empty); otherwise the JSON list of target names."""
    text = text.strip()
    if text in ("", "auto"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CiwfError(f"targets must be 'auto' or a JSON array of strings: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(x, str) and x for x in data):
        raise CiwfError("targets must be 'auto' or a JSON array of non-empty strings")
    return data


def resolve(engine: str, requested: list[str] | None, found: list[dict], exists: Callable[[str], bool]) -> list[dict]:
    """The listed targets, each matched by id or by a unique name. A file engine also takes any existing file."""
    if requested is None:
        return found
    out: list[dict] = []
    for want in requested:
        by_id = [t for t in found if t["id"] == want]
        by_name = [t for t in found if t["name"] == want]
        if by_id:
            target = by_id[0]
        elif len(by_name) == 1:
            target = by_name[0]
        elif len(by_name) > 1:
            raise CiwfError(f"target '{want}' is ambiguous: {', '.join(t['id'] for t in by_name)}")
        elif engine in FILE_ENGINES and exists(want):
            target = file_target(engine, want)
        else:
            raise CiwfError(f"no {engine} target '{want}'; found: {', '.join(t['id'] for t in found) or 'none'}")
        if target not in out:
            out.append(target)
    return out


def crash_artifact(invocation: str, slug: str) -> str:
    """Artifact names carry the invocation: two calls of fuzz.yml in one run share github.run_id."""
    return f"fuzz-crashes-{invocation}-{slug}"


def result_artifact(invocation: str, slug: str) -> str:
    return f"fuzz-result-{invocation}-{slug}"


def unique_slug(text: str, taken: set[str]) -> str:
    base = gha.slug(text)[:80].strip("-") or "target"
    slug, n = base, 1
    while slug in taken:
        n += 1
        slug = f"{base}-{n}"
    taken.add(slug)
    return slug


def nearest(files: set[str], dir_: str, name: str) -> str:
    """The closest `name` file at or above dir_ (root-relative), or an empty string."""
    while True:
        candidate = name if dir_ == "." else f"{dir_}/{name}"
        if candidate in files:
            return candidate
        if dir_ == ".":
            return ""
        dir_ = os.path.dirname(dir_) or "."


def seed_dir(engine: str, root: str, dir_: str, seed: str, name: str) -> str:
    """The committed seed corpus of a target, repository-relative; empty when the engine has none.

    cargo-fuzz keeps it beside the project (<dir>/<seed-dir>/<name>), the file engines under root
    (<root>/<seed-dir>/<file stem>). Go reads testdata/fuzz itself.
    """
    if engine == "cargo-fuzz":
        return os.path.normpath(os.path.join(gha.from_root(dir_, root), seed, name))
    if engine in FILE_ENGINES:
        stem = re.sub(r"(\.fuzz)?\.[cm]?(js|py)$", "", name)
        return os.path.normpath(os.path.join(root, seed, stem))
    return ""


def build_plan(cfg: dict, files: list[str], read: Callable[[str], str], outer_go_mods: frozenset[str] = frozenset()) -> dict:
    """The matrix and the cache decision. `files` are tracked and root-relative; `read` takes such a path.

    `outer_go_mods` are the tracked go.mod files above root (repository-relative): a package below the module
    root still builds, so root may sit inside its module.
    """
    root = cfg["root"]
    if cfg["event"] in REFUSED_EVENTS:
        raise CiwfError(
            f"fuzz.yml does not run on {cfg['event']}. Call it from a schedule or workflow_dispatch job "
            "(the nightly or the heavy tier), never from a pull request check."
        )
    if cfg["engine"] not in INPUT_ENGINES:
        raise CiwfError(f"engine must be one of {', '.join(INPUT_ENGINES)}, not '{cfg['engine']}'")
    if cfg["rust_harness"] not in RUST_HARNESSES:
        raise CiwfError(f"rust-harness must be one of {', '.join(RUST_HARNESSES)}, not '{cfg['rust_harness']}'")
    engine = cfg["rust_harness"] if cfg["engine"] == "rust" else cfg["engine"]
    if cfg["sanitizer"] not in SANITIZERS:
        raise CiwfError(f"sanitizer must be one of {', '.join(SANITIZERS)}, not '{cfg['sanitizer']}'")
    if cfg["corpus"] not in CORPORA:
        raise CiwfError(f"corpus must be cache or none, not '{cfg['corpus']}'")
    if not re.fullmatch(r"[1-9][0-9]*", cfg["seconds"]):
        raise CiwfError(f"seconds-per-target must be a positive whole number, not '{cfg['seconds']}'")
    seconds = int(cfg["seconds"])
    requested = parse_targets(cfg["targets"])
    have = set(files)
    if engine == "schemathesis":
        if not cfg["schema"]:
            raise CiwfError("engine schemathesis needs the `schema` input (a URL or a path)")
        if requested not in (None, ["schemathesis"]):
            raise CiwfError("engine schemathesis has one target; leave targets at auto")
        chosen = [{"id": "schemathesis", "engine": engine, "name": "schemathesis", "dir": "."}]
    else:
        chosen = resolve(engine, requested, discover(engine, files, read), lambda p: p in have)
    if len(chosen) > MAX_TARGETS:
        raise CiwfError(f"{len(chosen)} targets exceed GitHub's limit of {MAX_TARGETS} matrix legs; list fewer in `targets`")
    has_corpus = engine in CORPUS_ENGINES
    go_mods = {gha.from_root(f, root) for f in have if os.path.basename(f) == "go.mod"} | outer_go_mods
    restore, save = cache_plan(cfg["cache"] and has_corpus, cfg["corpus"], cfg["event"], cfg["ref"], cfg["default_branch"])
    taken: set[str] = set()
    legs = []
    for t in chosen:
        slug = unique_slug(t["id"], taken)
        dir_ = os.path.normpath(gha.from_root(t["dir"], root))
        go_mod = nearest(go_mods, dir_, "go.mod") if engine == "go" else ""
        if engine == "go" and not go_mod:
            raise CiwfError(f"no go.mod at or above {dir_} for {t['id']}")
        target = target_path(t, root)
        key, restore_key = cache_keys(engine, target, cfg["ref"], cfg["run_id"])
        legs.append(
            {
                **t,
                "root": root,
                "dir": dir_,
                "slug": slug,
                "work": work_name(engine, target),
                "store": "corpus" if has_corpus else "",
                "seed": seed_dir(engine, root, t["dir"], cfg["seed_dir"], t["name"]),
                "seconds": seconds,
                "sanitizer": cfg["sanitizer"],
                "go_mod": go_mod,
                "key": key,
                "restore_key": restore_key,
                "invocation": cfg["invocation"],
                "crash_artifact": crash_artifact(cfg["invocation"], slug),
                "result_artifact": result_artifact(cfg["invocation"], slug),
            }
        )
    return {"engine": engine, "legs": legs, "restore": restore, "save": save}


# --- command lines ----------------------------------------------------------------------------------


def atheris_prefix(root: str, version: str) -> list[str]:
    """`uv run` over the project's locked environment (or none) plus the pinned atheris."""
    cmd = ["uv", "run"]
    if os.path.isfile(os.path.join(root, "uv.lock")):
        cmd.append("--frozen")
    elif not os.path.isfile(os.path.join(root, "pyproject.toml")):
        cmd.append("--no-project")
    return [*cmd, "--with", f"atheris=={version}", "python"]


def libfuzzer_command(t: dict, tools: dict, flags: list[str], dirs: list[str]) -> tuple[list[str], str]:
    """(argv, cwd) of a libFuzzer engine with these flags. The first of `dirs` receives new inputs."""
    if t["engine"] == "cargo-fuzz":
        return ["cargo", "fuzz", "run", "--sanitizer", t["sanitizer"], t["name"], *dirs, "--", *flags], t["dir"]
    if t["engine"] == "atheris":
        return [*atheris_prefix(t["root"], tools["atheris"]), t["id"], *flags, *dirs], t["root"]
    if t["engine"] == "jazzer":
        return [tools["jazzer"], t["id"], *dirs, "--", *flags], t["root"]
    raise CiwfError(f"{t['engine']} is not a libFuzzer engine")


def bolero_list_command() -> list[str]:
    """Lists the package's bolero tests as JSON lines: {"package": ..., "test": <full test path>}."""
    return ["cargo", "bolero", "list"]


def bolero_command(t: dict, corpus: str, crashes: str, flags: list[str]) -> list[str]:
    """`cargo bolero test` on libFuzzer. The first dir of libFuzzer's list, `corpus`, receives new inputs.

    `t["test"]` is the full test path that bolero_test_name() picked. bolero takes `--sanitizer NONE` for none.
    """
    sanitizer = "NONE" if t["sanitizer"] == "none" else t["sanitizer"]
    cmd = ["cargo", "bolero", "test", "--engine", "libfuzzer", "--sanitizer", sanitizer]
    return [*cmd, *flags, "--corpus-dir", corpus, "--crashes-dir", crashes, t["test"]]


def fuzz_command(t: dict, tools: dict, store: str, seed: str, crashes: str) -> tuple[list[str], str]:
    """(argv, cwd) that fuzzes the target for its time budget. `seed` is a directory or empty."""
    engine = t["engine"]
    if engine == "go":
        return ["go", "test", "-run=^$", f"-fuzz=^{t['name']}$", f"-fuzztime={t['seconds']}s", "."], t["dir"]
    if engine == "bolero":
        flags = ["-T", f"{t['seconds']}s"]
        return bolero_command(t, store, crashes, flags), t["dir"]
    if engine == "schemathesis":
        cmd = ["uvx", f"schemathesis@{tools['schemathesis']}", "run", tools["schema"]]
        cmd += ["--max-time", str(t["seconds"]), "--wait-for-schema", "60", "--no-color"]
        cmd += ["--report", "junit,pytest", "--report-dir", crashes]
        if tools["base_url"]:
            cmd += ["--url", tools["base_url"]]
        return cmd, t["root"]
    flags = [f"-max_total_time={t['seconds']}", f"-artifact_prefix={crashes}/"]
    return libfuzzer_command(t, tools, flags, [store, *([seed] if seed else [])])


def minimise_command(t: dict, tools: dict, store: str, out: str, crashes: str) -> tuple[list[str], str] | None:
    """(argv, cwd) that merges the evolving corpus into the empty dir `out`, keeping the inputs that cover it.

    libFuzzer `-merge=1` through the engine's own runner, so a failed merge is a failed command. (`cargo fuzz
    cmin` exits 0 when its merge fails.) None when the engine has no libFuzzer corpus.
    """
    if t["engine"] == "bolero":
        # The corpus is the one input directory after -merge=1, the merge output is bolero's corpus dir, and the
        # crash dir is an empty scratch dir, so that no crash file becomes a merge input.
        flags = ["--engine-args=-merge=1", f"--engine-args={store}"]
        return bolero_command(t, out, f"{out}.crashes", flags), t["dir"]
    if t["engine"] in LIBFUZZER_ENGINES:
        return libfuzzer_command(t, tools, ["-merge=1", f"-artifact_prefix={crashes}/"], [out, store])
    return None


def bolero_test_name(listing: str, name: str) -> str:
    """The full test path of the one test in `cargo bolero list` output that is, or ends in `::`, `name`.

    `cargo bolero test` selects an exact path (`tests::fuzz_add`), and discovery sees only the fn name.
    """
    found: set[str] = set()
    all_tests: set[str] = set()
    for line in listing.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        test = entry.get("test") if isinstance(entry, dict) else None
        if isinstance(test, str):
            all_tests.add(test)
            if test == name or test.endswith(f"::{name}"):
                found.add(test)
    if len(found) > 1:
        raise CiwfError(f"'{name}' matches several bolero tests ({', '.join(sorted(found))}); rename one")
    if not found:
        raise CiwfError(f"cargo bolero list has no test '{name}'; found: {', '.join(sorted(all_tests)) or 'none'}")
    return found.pop()


# --- crashes ----------------------------------------------------------------------------------------


def collect_crashes(engine: str, directory: str, before: frozenset[str] = frozenset()) -> list[str]:
    """File names in `directory` that the run added. libFuzzer engines count only crash, oom, timeout and leak files."""
    try:
        names = sorted(n for n in os.listdir(directory) if os.path.isfile(os.path.join(directory, n)))
    except FileNotFoundError:
        return []
    names = [n for n in names if n not in before]
    if engine in LIBFUZZER_ENGINES:
        names = [n for n in names if LIBFUZZER_CRASH.match(n)]
    return names


def status_of(engine: str, rc: int, crashes: list[str]) -> str:
    """pass, fail (a crash) or error (the tool failed without one).

    schemathesis decides by its exit code alone: 0 passed, 1 a failed check. It writes its reports into the
    crash directory on a passing run too, so a file there is not a crash.
    """
    if engine == "schemathesis":
        return {0: "pass", 1: "fail"}.get(rc, "error")
    if crashes:
        return "fail"
    return "pass" if rc == 0 else "error"


# --- go ---------------------------------------------------------------------------------------------

GO_SEED_FAILURE = re.compile(r"^failure while testing seed corpus entry: (\w+)/(\S+)$", re.MULTILINE)


def go_registers(listing: str, name: str) -> bool:
    """True when `go test -list` output names the fuzz function: the active build of the package has it."""
    return name in listing.splitlines()


def collect_go_crashes(name: str, output: str, testdata: str, before: frozenset[str], crashes: str) -> list[str]:
    """Copy Go's reproduction evidence into `crashes` and return the file names.

    A new input fuzzing found is a new file in `testdata`. A committed seed that fails stops the run in its
    warm-up before any file is written; Go names it in the output. A seed added with f.Add has no file, so
    the output is kept instead.
    """
    names = collect_crashes("go", testdata, before)
    for func, entry in GO_SEED_FAILURE.findall(output):
        if func == name and entry not in names and os.path.isfile(os.path.join(testdata, entry)):
            names.append(entry)
    for entry in names:
        shutil.copy(os.path.join(testdata, entry), os.path.join(crashes, entry))
    if not names and GO_SEED_FAILURE.search(output):
        with open(os.path.join(crashes, "go-test.log"), "w", encoding="utf-8") as f:
            f.write(output)
        names.append("go-test.log")
    return names


# --- the verdict ------------------------------------------------------------------------------------


def merge(plan_result: str, plan_verdict: str, invocation: str, expected: list[str], results: list[dict]) -> dict:
    """The workflow outputs from the plan job, the target ids the plan expects and the legs' result files.

    A target without a result, a result nobody expects and a repeated result are each an error, and so is
    a plan that never wrote its invocation id (a job that failed under continue-on-error reports success).
    """
    ids = [r["id"] for r in results]
    missing = sorted(set(expected) - set(ids))
    unexpected = sorted(set(ids) - set(expected)) + sorted({i for i in ids if ids.count(i) > 1})
    statuses = [r["status"] for r in results]
    if plan_result != "success" or plan_verdict == "error" or not invocation:
        verdict = "error"
    elif not expected:
        verdict = "empty"
    elif missing or unexpected or "error" in statuses:
        verdict = "error"
    elif "fail" in statuses:
        verdict = "fail"
    else:
        verdict = "pass"
    crashes = [
        {"target": r["id"], "engine": r["engine"], "artifact": r["artifact"], "files": r["crashes"]}
        for r in results
        if r["crashes"] or r["status"] == "fail"
    ]
    return {
        "verdict": verdict,
        "crashes": crashes,
        "targets_run": [r["id"] for r in results if r["status"] != "error"],
        "missing": missing,
    }


# --- the steps --------------------------------------------------------------------------------------


def _read_text(root: str) -> Callable[[str], str]:
    def read(path: str) -> str:
        try:
            with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    return read


def _outer_go_mods(root: str) -> frozenset[str]:
    """The tracked go.mod files in the directories above root, repository-relative."""
    parts = [] if root == "." else root.split("/")[:-1]
    candidates = ["go.mod", *(f"{'/'.join(parts[: i + 1])}/go.mod" for i in range(len(parts)))]
    return frozenset(p for p in gha.git("ls-files", "-z", "--", *candidates).split("\0") if p)


def plan_step() -> int:
    enforce = gha.env_bool("CIWF_ENFORCE", True)
    invocation = secrets.token_hex(6)
    try:
        root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
        cfg = {
            "engine": gha.env("CIWF_ENGINE"),
            "rust_harness": gha.env("CIWF_RUST_HARNESS", "bolero"),
            "targets": gha.env("CIWF_TARGETS"),
            "seconds": gha.env("CIWF_SECONDS", "300"),
            "sanitizer": gha.env("CIWF_SANITIZER", "address"),
            "seed_dir": gha.env("CIWF_SEED_DIR", "fuzz/corpus"),
            "corpus": gha.env("CIWF_CORPUS", "cache"),
            "cache": gha.env_bool("CIWF_CACHE", True),
            "schema": gha.env("CIWF_SCHEMA"),
            "root": root,
            "event": gha.env("CIWF_EVENT"),
            "ref": gha.env("CIWF_REF"),
            "default_branch": gha.env("CIWF_DEFAULT_BRANCH"),
            "run_id": gha.env("CIWF_RUN_ID"),
            "invocation": invocation,
        }
        files = [rel for p in gha.tracked_files(root) if (rel := gha.to_root(p, root)) is not None]
        plan = build_plan(cfg, files, _read_text(root), _outer_go_mods(root))
    except CiwfError as exc:
        gha.annotate("error", str(exc))
        gha.write_outputs(
            {
                "matrix": '{"target":[]}',
                "count": "0",
                "expected": "[]",
                "invocation": invocation,
                "restore": "false",
                "save": "false",
                "verdict": "error",
            }
        )
        return 1 if enforce else 0
    gha.write_outputs(
        {
            "matrix": json.dumps({"target": plan["legs"]}, separators=(",", ":")),
            "count": str(len(plan["legs"])),
            "expected": json.dumps([t["id"] for t in plan["legs"]], separators=(",", ":")),
            "invocation": invocation,
            "restore": str(plan["restore"]).lower(),
            "save": str(plan["save"]).lower(),
            "verdict": "",
        }
    )
    ids = ", ".join(t["id"] for t in plan["legs"]) or "none"
    print(f"fuzz targets ({plan['engine']}): {ids}; restore {plan['restore']}, save {plan['save']}")
    if not plan["legs"]:
        gha.annotate("warning", f"no {plan['engine']} fuzz targets found under {root}")
    return 0


def _empty_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)


def _snapshot(path: str) -> frozenset[str]:
    return frozenset(os.listdir(path)) if os.path.isdir(path) else frozenset()


def _run_logged(cmd: list[str], cwd: str, env: dict, log: str) -> int:
    """gha.run that also keeps the combined output in `log`."""
    print(f"::group::{' '.join(cmd)} (in {cwd})", flush=True)
    with open(log, "w", encoding="utf-8") as out:
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
            )
        except FileNotFoundError:
            rc = 127
        else:
            for line in proc.stdout or ():
                sys.stdout.write(line)
                out.write(line)
            rc = proc.wait()
    print("::endgroup::", flush=True)
    print(f"exit {rc}", flush=True)
    return rc


def _read_log(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


class _Leader(Protocol):
    """What stop_service needs of the group leader: a subprocess.Popen."""

    pid: int

    def poll(self) -> object: ...

    def wait(self) -> object: ...


def stop_service(
    server: _Leader,
    grace: float = 10.0,
    *,
    killpg: Callable[[int, int], None] = os.killpg,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """SIGTERM the service's process group; SIGKILL what is left of it after `grace` seconds; reap the leader.

    The shell that runs the caller's command may exit on SIGTERM while a service child ignores it, so the
    grace period waits for the whole group, not for the leader. The signal and the clock are parameters so
    a test controls them.
    """
    pgid = server.pid

    def group_alive() -> bool:
        try:
            killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    try:
        killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = monotonic() + grace
    while monotonic() < deadline:
        server.poll()  # reaps the leader, which would otherwise stay a zombie member of the group
        if not group_alive():
            return
        sleep(0.05)
    try:
        killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    server.wait()


def _run_schemathesis(cmd: list[str], cwd: str, service: str, log: str) -> int:
    """Start the caller's service, run schemathesis against it, stop the service's process group."""
    server = None
    if service:
        with open(log, "w", encoding="utf-8") as out:
            server = subprocess.Popen(
                ["bash", "-c", service], cwd=cwd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )
    try:
        return gha.run(cmd, cwd=cwd)
    finally:
        if server is not None:
            stop_service(server)


def _minimise(t: dict, tools: dict, env: dict, store: str, crashes: str, work: str) -> bool:
    """Replace the corpus in `store` by its merge. False when it cannot be merged, so the caller must not save it."""
    out = os.path.join(work, "merged")
    spec = minimise_command(t, tools, store, out, crashes)
    if spec is None:
        return False
    if not os.listdir(store):
        return True
    argv, cwd = spec
    _empty_dir(out)
    if gha.run(argv, cwd=cwd, env=env) != 0:
        return False
    shutil.rmtree(store)
    shutil.move(out, store)
    return True


def project_jazzer(pkg_dir: str, root_abs: str) -> str:
    """The jazzer in node_modules/.bin at pkg_dir or the nearest directory above it, up to root; else empty."""
    d = os.path.abspath(pkg_dir)
    while True:
        candidate = os.path.join(d, "node_modules", ".bin", "jazzer")
        if os.path.isfile(candidate):
            return candidate
        if d == root_abs or os.path.dirname(d) == d:
            return ""
        d = os.path.dirname(d)


def use_project_jazzer(t: dict, tools: dict, run: Callable[..., int] = gha.run) -> bool:
    """Install the project's dependencies, then prefer the jazzer they provide. False when the install failed."""
    root_abs = os.path.abspath(t["root"])
    install = lint.js_install(t["dir"], root_abs)
    if install and run(install[0], cwd=install[1]) != 0:
        return False
    tools["jazzer"] = project_jazzer(t["dir"], root_abs) or tools["jazzer"]
    return True


def run_step() -> int:
    t = json.loads(gha.env("CIWF_TARGET"))
    engine = t["engine"]
    work = os.path.join(gha.env("RUNNER_TEMP", "."), "ciwf-fuzz", t["work"])
    store = os.path.join(work, t["store"]) if t["store"] else ""
    crashes = os.path.join(work, "crashes")
    _empty_dir(crashes)
    if store:
        os.makedirs(store, exist_ok=True)
    seed = t["seed"] if t["seed"] and os.path.isdir(t["seed"]) else ""
    if seed:
        seed = os.path.abspath(seed)
    tools = {
        "atheris": gha.env("ATHERIS_VERSION"),
        "schemathesis": gha.env("SCHEMATHESIS_VERSION"),
        "schema": gha.env("CIWF_SCHEMA"),
        "base_url": gha.env("CIWF_BASE_URL"),
        "jazzer": gha.env("CIWF_JAZZER"),
    }
    env = dict(os.environ)
    if engine in ("bolero", "cargo-fuzz"):
        env["RUSTUP_TOOLCHAIN"] = gha.env("FUZZ_NIGHTLY")
    if engine == "go":
        env["GOCACHE"] = os.path.join(work, "gocache")
    if engine == "jazzer" and not use_project_jazzer(t, tools):
        return _finish(t, work, 1, "error", [], False)
    go_testdata = os.path.join(t["dir"], "testdata", "fuzz", t["name"])
    if engine == "go":
        listing = os.path.join(work, "go-list.log")
        rc = _run_logged(["go", "test", "-list", f"^{t['name']}$", "."], t["dir"], env, listing)
        if rc != 0 or not go_registers(_read_log(listing), t["name"]):
            gha.annotate("error", f"{t['id']}: go test does not register {t['name']} in this build of package {t['dir']}")
            return _finish(t, work, rc or 1, "error", [], False)
    if engine == "bolero":
        listing = os.path.join(work, "bolero-list.log")
        rc = _run_logged(bolero_list_command(), t["dir"], env, listing)
        try:
            if rc != 0:
                raise CiwfError(f"cargo bolero list failed (exit {rc})")
            t = {**t, "test": bolero_test_name(_read_log(listing), t["name"])}
        except CiwfError as exc:
            gha.annotate("error", f"{t['id']}: {exc}")
            return _finish(t, work, rc or 1, "error", [], False)
    argv, cwd = fuzz_command(t, tools, store, seed, crashes)
    before = _snapshot(go_testdata) if engine == "go" else frozenset()
    go_log = os.path.join(work, "go-fuzz.log")
    if engine == "schemathesis":
        rc = _run_schemathesis(argv, cwd, gha.env("CIWF_COMMAND"), os.path.join(work, "service.log"))
    elif engine == "go":
        rc = _run_logged(argv, cwd, env, go_log)
    else:
        rc = gha.run(argv, cwd=cwd, env=env)
    if engine == "go":
        found = collect_go_crashes(t["name"], _read_log(go_log), go_testdata, before, crashes)
    else:
        found = collect_crashes(engine, crashes)
    status = status_of(engine, rc, found)
    if engine == "schemathesis" and status != "fail":
        _empty_dir(crashes)
        found = []
    saved = False
    if status != "error" and gha.env_bool("CIWF_SAVE", False) and store:
        saved = _minimise(t, tools, env, store, crashes, work)
        if not saved:
            gha.annotate("warning", f"{t['id']}: the corpus did not minimise, so it is not saved")
    return _finish(t, work, rc, status, found, saved)


def _finish(t: dict, work: str, rc: int, status: str, found: list[str], saved: bool) -> int:
    result = {
        "id": t["id"],
        "engine": t["engine"],
        "slug": t["slug"],
        "artifact": t["crash_artifact"],
        "status": status,
        "rc": rc,
        "crashes": found,
    }
    results = os.path.join(work, "result")
    _empty_dir(results)
    with open(os.path.join(results, f"{t['slug']}.json"), "w", encoding="utf-8") as f:
        json.dump(result, f)
    gha.write_outputs({"status": status, "crashes": str(len(found)), "save": str(saved).lower()})
    if status == "fail":
        gha.annotate(
            "error",
            f"{t['id']}: {len(found) or 'a'} crash(es). Add each input from the {t['crash_artifact']} artifact as a regression test.",
        )
    elif status == "error":
        gha.annotate("error", f"{t['id']}: the fuzzer failed without a crash (exit {rc})")
    return 1 if status != "pass" and gha.env_bool("CIWF_ENFORCE", True) else 0


def report_step() -> int:
    results = []
    directory = gha.env("CIWF_RESULTS_DIR")
    for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
        with open(os.path.join(directory, name), encoding="utf-8") as f:
            results.append(json.load(f))
    expected = json.loads(gha.env("CIWF_EXPECTED", "[]") or "[]")
    out = merge(gha.env("CIWF_PLAN_RESULT"), gha.env("CIWF_PLAN_VERDICT"), gha.env("CIWF_INVOCATION"), expected, results)
    gha.write_outputs(
        {
            "verdict": out["verdict"],
            "crashes": json.dumps(out["crashes"], separators=(",", ":")),
            "targets-run": json.dumps(out["targets_run"], separators=(",", ":")),
        }
    )
    lines = [f"### fuzz: {out['verdict']}", "", "| Target | Status | Crashes |", "|---|---|---|"]
    lines += [f"| `{r['id']}` | {r['status']} | {len(r['crashes'])} |" for r in results]
    lines += [f"| `{i}` | no result | 0 |" for i in out["missing"]]
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    return 1 if out["verdict"] in ("fail", "error") and gha.env_bool("CIWF_ENFORCE", True) else 0


STEPS = {"plan": plan_step, "run": run_step, "report": report_step}


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) == 2 else ""
    if arg not in STEPS:
        raise CiwfError(f"usage: python -m ciwf.fuzz {{{','.join(STEPS)}}}")
    return STEPS[arg]()


if __name__ == "__main__":
    gha.run_main(main)
