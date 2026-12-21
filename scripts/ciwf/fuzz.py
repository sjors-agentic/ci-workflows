"""fuzz.yml: targets, command lines, the corpus cache rule, crash collection and the verdict (docs/fuzz.md).

    python -m ciwf.fuzz plan     # refuse a PR event, resolve targets, write the matrix and the cache decision
    python -m ciwf.fuzz run      # fuzz one target (one matrix leg), minimise its corpus when the run saves
    python -m ciwf.fuzz report   # merge the legs' results into the verdict, `crashes` and `targets-run`

A target is an `id` (root-relative) with an engine:

    cargo-fuzz     [<dir>:]<name>   a [[bin]] of <dir>/fuzz/Cargo.toml
    go             [<dir>:]<Fuzz>   a func Fuzz*(*testing.F) in a _test.go file of package <dir>
    atheris        <path>           a Python file that calls atheris.Setup
    jazzer         <path>           a *.fuzz.js, *.fuzz.cjs or *.fuzz.mjs file that exports `fuzz`
    schemathesis   schemathesis     the one OpenAPI or GraphQL service the caller starts
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable

from ciwf import gha, lint
from ciwf.gha import CiwfError

ENGINES = ("cargo-fuzz", "atheris", "go", "jazzer", "schemathesis")
FILE_ENGINES = ("atheris", "jazzer")
LIBFUZZER_ENGINES = ("cargo-fuzz", "atheris", "jazzer")
SANITIZERS = ("address", "leak", "memory", "thread", "none")
CORPORA = ("cache", "none")
# Fuzzing is for the nightly or the heavy tier. A PR check would run it on every push and, on a fork,
# on code the repository's owner has not read.
REFUSED_EVENTS = ("pull_request", "pull_request_target", "merge_group")
# The corpus cache is saved only by these events, and only on the default branch.
SAVE_EVENTS = ("schedule", "workflow_dispatch")
# GitHub's limit on the legs of one matrix.
MAX_TARGETS = 256
SKIP_PARTS = {"node_modules", "vendor", "testdata", "target"}
GO_FUZZ = re.compile(r"^func\s+(Fuzz\w*)\s*\(\s*\w+\s+\*testing\.F\s*\)", re.MULTILINE)
JAZZER_FILE = re.compile(r"\.fuzz\.[cm]?js$")
# libFuzzer names the input it stops on <kind>-<sha1>. slow-unit-* is a note, not a failure.
LIBFUZZER_CRASH = re.compile(r"^(crash|oom|timeout|leak)-[0-9a-f]{8,}$")


# --- the cache rule ---------------------------------------------------------------------------------


def cache_plan(cache: bool, corpus: str, event: str, ref: str, default_branch: str) -> tuple[bool, bool]:
    """(restore, save). Only schedule and dispatch runs on the default branch save the evolving corpus."""
    restore = cache and corpus == "cache"
    save = restore and event in SAVE_EVENTS and ref == f"refs/heads/{default_branch}"
    return restore, save


def cache_keys(engine: str, slug: str, run_id: str) -> tuple[str, str]:
    """(key, restore prefix): fuzz-<engine>-<target>-<run_id> and fuzz-<engine>-<target>-."""
    prefix = f"fuzz-{engine}-{slug}-"
    return prefix + run_id, prefix


# --- targets ----------------------------------------------------------------------------------------


def _skipped(path: str) -> bool:
    return any(part in SKIP_PARTS for part in path.split("/")[:-1])


def _target(engine: str, name: str, dir_: str) -> dict:
    return {"id": name if dir_ == "." else f"{dir_}:{name}", "engine": engine, "name": name, "dir": dir_}


def file_target(engine: str, path: str) -> dict:
    return {"id": path, "engine": engine, "name": os.path.basename(path), "dir": os.path.dirname(path) or "."}


def discover(engine: str, files: list[str], read: Callable[[str], str]) -> list[dict]:
    """Every target the engine's conventions name, from root-relative tracked files, sorted by id."""
    found: list[dict] = []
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
        elif (engine == "atheris" and path.endswith(".py") and "atheris.Setup(" in read(path)) or (
            engine == "jazzer" and JAZZER_FILE.search(base)
        ):
            found.append(file_target(engine, path))
    return sorted(found, key=lambda t: t["id"])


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


def build_plan(cfg: dict, files: list[str], read: Callable[[str], str]) -> dict:
    """The matrix and the cache decision. `files` are tracked and root-relative; `read` takes such a path."""
    engine, root = cfg["engine"], cfg["root"]
    if cfg["event"] in REFUSED_EVENTS:
        raise CiwfError(
            f"fuzz.yml does not run on {cfg['event']}. Call it from a schedule or workflow_dispatch job "
            "(the nightly or the heavy tier), never from a pull request check."
        )
    if engine not in ENGINES:
        raise CiwfError(f"engine must be one of {', '.join(ENGINES)}, not '{engine}'")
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
    has_corpus = engine != "schemathesis"
    restore, save = cache_plan(cfg["cache"] and has_corpus, cfg["corpus"], cfg["event"], cfg["ref"], cfg["default_branch"])
    taken: set[str] = set()
    legs = []
    for t in chosen:
        slug = unique_slug(t["id"], taken)
        go_mod = nearest(have, t["dir"], "go.mod") if engine == "go" else ""
        if engine == "go" and not go_mod:
            raise CiwfError(f"no go.mod at or above {t['dir']} for {t['id']}")
        key, restore_key = cache_keys(engine, slug, cfg["run_id"])
        legs.append(
            {
                **t,
                "root": root,
                "dir": os.path.normpath(gha.from_root(t["dir"], root)),
                "slug": slug,
                "store": {"go": "gocache/fuzz", "schemathesis": ""}.get(engine, "corpus"),
                "seed": seed_dir(engine, root, t["dir"], cfg["seed_dir"], t["name"]),
                "seconds": seconds,
                "sanitizer": cfg["sanitizer"],
                "go_mod": gha.from_root(go_mod, root) if go_mod else "",
                "key": key,
                "restore_key": restore_key,
            }
        )
    return {"legs": legs, "restore": restore, "save": save}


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


def fuzz_command(t: dict, tools: dict, store: str, seed: str, crashes: str) -> tuple[list[str], str]:
    """(argv, cwd) that fuzzes the target for its time budget. `seed` is a directory or empty."""
    engine = t["engine"]
    if engine == "go":
        return ["go", "test", "-run=^$", f"-fuzz=^{t['name']}$", f"-fuzztime={t['seconds']}s", "."], t["dir"]
    if engine == "schemathesis":
        cmd = ["uvx", f"schemathesis@{tools['schemathesis']}", "run", tools["schema"]]
        cmd += ["--max-time", str(t["seconds"]), "--wait-for-schema", "60", "--no-color"]
        cmd += ["--report", "junit,pytest", "--report-dir", crashes]
        if tools["base_url"]:
            cmd += ["--url", tools["base_url"]]
        return cmd, t["root"]
    flags = [f"-max_total_time={t['seconds']}", f"-artifact_prefix={crashes}/"]
    return libfuzzer_command(t, tools, flags, [store, *([seed] if seed else [])])


def minimise_command(t: dict, tools: dict, store: str, out: str, crashes: str) -> tuple[list[str], str, bool] | None:
    """(argv, cwd, in_place) that shrinks the evolving corpus to the inputs covering it; None when the engine cannot."""
    if t["engine"] == "cargo-fuzz":
        return ["cargo", "fuzz", "cmin", "--sanitizer", t["sanitizer"], t["name"], store], t["dir"], True
    if t["engine"] in FILE_ENGINES:
        argv, cwd = libfuzzer_command(t, tools, ["-merge=1", f"-artifact_prefix={crashes}/"], [out, store])
        return argv, cwd, False
    return None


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
    """pass, fail (a crash) or error (the tool failed without one). schemathesis exits 1 on a failed check."""
    if crashes:
        return "fail"
    if engine == "schemathesis" and rc == 1:
        return "fail"
    return "pass" if rc == 0 else "error"


# --- the verdict ------------------------------------------------------------------------------------


def merge(plan_result: str, plan_verdict: str, count: int, results: list[dict]) -> dict:
    """The workflow outputs from the plan job and the legs' result files."""
    statuses = [r["status"] for r in results]
    if plan_result != "success" or plan_verdict == "error":
        verdict = "error"
    elif count == 0:
        verdict = "empty"
    elif len(results) < count or "error" in statuses:
        verdict = "error"
    elif "fail" in statuses:
        verdict = "fail"
    else:
        verdict = "pass"
    crashes = [
        {"target": r["id"], "engine": r["engine"], "artifact": f"fuzz-crashes-{r['slug']}", "files": r["crashes"]}
        for r in results
        if r["crashes"] or r["status"] == "fail"
    ]
    return {"verdict": verdict, "crashes": crashes, "targets_run": [r["id"] for r in results if r["status"] != "error"]}


# --- the steps --------------------------------------------------------------------------------------


def _read_text(root: str) -> Callable[[str], str]:
    def read(path: str) -> str:
        try:
            with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    return read


def plan_step() -> int:
    enforce = gha.env_bool("CIWF_ENFORCE", True)
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    cfg = {
        "engine": gha.env("CIWF_ENGINE"),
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
    }
    try:
        files = [rel for p in gha.tracked_files(root) if (rel := gha.to_root(p, root)) is not None]
        plan = build_plan(cfg, files, _read_text(root))
    except CiwfError as exc:
        gha.annotate("error", str(exc))
        gha.write_outputs({"matrix": '{"target":[]}', "count": "0", "restore": "false", "save": "false", "verdict": "error"})
        return 1 if enforce else 0
    gha.write_outputs(
        {
            "matrix": json.dumps({"target": plan["legs"]}, separators=(",", ":")),
            "count": str(len(plan["legs"])),
            "restore": str(plan["restore"]).lower(),
            "save": str(plan["save"]).lower(),
            "verdict": "",
        }
    )
    ids = ", ".join(t["id"] for t in plan["legs"]) or "none"
    print(f"fuzz targets ({cfg['engine']}): {ids}; restore {plan['restore']}, save {plan['save']}")
    if not plan["legs"]:
        gha.annotate("warning", f"no {cfg['engine']} fuzz targets found under {root}")
    return 0


def _empty_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)


def _snapshot(path: str) -> frozenset[str]:
    return frozenset(os.listdir(path)) if os.path.isdir(path) else frozenset()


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
            try:
                os.killpg(server.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            server.wait()


def _minimise(t: dict, tools: dict, env: dict, store: str, crashes: str, work: str) -> bool:
    """Shrink the corpus in `store`. False when the minimiser failed, so the caller must not save it."""
    out = os.path.join(work, "merged")
    spec = minimise_command(t, tools, store, out, crashes)
    if spec is None or not os.listdir(store):
        return True
    argv, cwd, in_place = spec
    _empty_dir(out)
    if gha.run(argv, cwd=cwd, env=env) != 0:
        return False
    if not in_place:
        shutil.rmtree(store)
        shutil.move(out, store)
    return True


def run_step() -> int:
    t = json.loads(gha.env("CIWF_TARGET"))
    engine = t["engine"]
    work = os.path.join(gha.env("RUNNER_TEMP", "."), "ciwf-fuzz", t["slug"])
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
    if engine == "cargo-fuzz":
        env["RUSTUP_TOOLCHAIN"] = gha.env("FUZZ_NIGHTLY")
    if engine == "go":
        env["GOCACHE"] = os.path.join(work, "gocache")
    if engine == "jazzer":
        project_bin = os.path.join(os.path.abspath(t["root"]), "node_modules", ".bin", "jazzer")
        if os.path.isfile(project_bin):
            tools["jazzer"] = project_bin
        install = lint.js_install(t["dir"], os.path.abspath(t["root"]))
        if install and gha.run(install[0], cwd=install[1]) != 0:
            return _finish(t, work, 1, "error", [], False)
    argv, cwd = fuzz_command(t, tools, store, seed, crashes)
    go_testdata = os.path.join(t["dir"], "testdata", "fuzz", t["name"])
    before = _snapshot(go_testdata) if engine == "go" else frozenset()
    if engine == "schemathesis":
        rc = _run_schemathesis(argv, cwd, gha.env("CIWF_COMMAND"), os.path.join(work, "service.log"))
    else:
        rc = gha.run(argv, cwd=cwd, env=env)
    if engine == "go":
        new = collect_crashes(engine, go_testdata, before)
        for name in new:
            shutil.copy(os.path.join(go_testdata, name), os.path.join(crashes, name))
        found = new
    else:
        found = collect_crashes(engine, crashes)
    status = status_of(engine, rc, found)
    if engine == "schemathesis" and status != "fail":
        _empty_dir(crashes)
    saved = False
    if status != "error" and gha.env_bool("CIWF_SAVE", False) and store:
        saved = _minimise(t, tools, env, store, crashes, work)
        if not saved:
            gha.annotate("warning", f"{t['id']}: the corpus did not minimise, so it is not saved")
    return _finish(t, work, rc, status, found, saved)


def _finish(t: dict, work: str, rc: int, status: str, found: list[str], saved: bool) -> int:
    result = {"id": t["id"], "engine": t["engine"], "slug": t["slug"], "status": status, "rc": rc, "crashes": found}
    results = os.path.join(work, "result")
    _empty_dir(results)
    with open(os.path.join(results, f"{t['slug']}.json"), "w", encoding="utf-8") as f:
        json.dump(result, f)
    gha.write_outputs({"status": status, "crashes": str(len(found)), "save": str(saved).lower()})
    if status == "fail":
        gha.annotate(
            "error",
            f"{t['id']}: {len(found) or 'a'} crash(es). Add each input from the fuzz-crashes-{t['slug']} artifact as a regression test.",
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
    out = merge(gha.env("CIWF_PLAN_RESULT"), gha.env("CIWF_PLAN_VERDICT"), int(gha.env("CIWF_COUNT", "0") or 0), results)
    gha.write_outputs(
        {
            "verdict": out["verdict"],
            "crashes": json.dumps(out["crashes"], separators=(",", ":")),
            "targets-run": json.dumps(out["targets_run"], separators=(",", ":")),
        }
    )
    lines = [f"### fuzz: {out['verdict']}", "", "| Target | Status | Crashes |", "|---|---|---|"]
    lines += [f"| `{r['id']}` | {r['status']} | {len(r['crashes'])} |" for r in results]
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
