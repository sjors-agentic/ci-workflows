import json

import pytest
from ciwf import fuzz
from ciwf.gha import CiwfError

CFG = {
    "engine": "go",
    "targets": "auto",
    "seconds": "300",
    "sanitizer": "address",
    "seed_dir": "fuzz/corpus",
    "corpus": "cache",
    "cache": True,
    "schema": "",
    "root": ".",
    "event": "schedule",
    "ref": "refs/heads/main",
    "default_branch": "main",
    "run_id": "42",
}

GO_TEST = "package p\nfunc FuzzA(f *testing.F) {}\nfunc FuzzB(t *testing.F) {}\nfunc TestX(t *testing.T) {}\n"
FUZZ_TOML = '[package]\nname = "x-fuzz"\n[[bin]]\nname = "parse"\n[[bin]]\nname = "decode"\n'


def plan(files: dict[str, str], **over) -> dict:
    return fuzz.build_plan({**CFG, **over}, list(files), lambda p: files.get(p, ""))


@pytest.mark.parametrize(
    ("cache", "corpus", "event", "ref", "expected"),
    [
        (True, "cache", "schedule", "refs/heads/main", (True, True)),
        (True, "cache", "workflow_dispatch", "refs/heads/main", (True, True)),
        (True, "cache", "workflow_dispatch", "refs/heads/topic", (True, False)),
        (True, "cache", "push", "refs/heads/main", (True, False)),
        (True, "cache", "schedule", "refs/heads/other", (True, False)),
        (False, "cache", "schedule", "refs/heads/main", (False, False)),
        (True, "none", "schedule", "refs/heads/main", (False, False)),
    ],
)
def test_the_corpus_is_saved_only_by_default_branch_schedule_and_dispatch_runs(cache, corpus, event, ref, expected):
    assert fuzz.cache_plan(cache, corpus, event, ref, "main") == expected


def test_cache_keys_end_in_the_run_id_and_restore_by_prefix():
    key, prefix = fuzz.cache_keys("cargo-fuzz", "parse", "42")
    assert (key, prefix) == ("fuzz-cargo-fuzz-parse-42", "fuzz-cargo-fuzz-parse-")


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
def test_a_pull_request_event_is_refused(event):
    with pytest.raises(CiwfError, match="does not run on"):
        plan({"a_test.go": GO_TEST}, event=event)


def test_go_targets_are_the_fuzz_functions_with_a_testing_f():
    p = plan({"pkg/a_test.go": GO_TEST, "go.mod": "", "vendor/x/y_test.go": GO_TEST})
    assert [t["id"] for t in p["legs"]] == ["pkg:FuzzA", "pkg:FuzzB"]
    leg = p["legs"][0]
    assert (leg["dir"], leg["go_mod"], leg["store"], leg["seed"]) == ("pkg", "go.mod", "gocache/fuzz", "")
    assert (leg["key"], leg["restore_key"]) == ("fuzz-go-pkg-FuzzA-42", "fuzz-go-pkg-FuzzA-")


def test_a_go_target_without_a_go_mod_is_an_error():
    with pytest.raises(CiwfError, match="no go.mod"):
        plan({"a_test.go": GO_TEST})


def test_cargo_fuzz_targets_come_from_the_bins_of_each_fuzz_manifest():
    files = {"fuzz/Cargo.toml": FUZZ_TOML, "crates/c/fuzz/Cargo.toml": '[[bin]]\nname = "z"\n', "Cargo.toml": ""}
    p = plan(files, engine="cargo-fuzz", root=".")
    assert [t["id"] for t in p["legs"]] == ["crates/c:z", "decode", "parse"]
    z = p["legs"][0]
    assert (z["dir"], z["seed"], z["store"]) == ("crates/c", "crates/c/fuzz/corpus/z", "corpus")


def test_a_root_below_the_repository_prefixes_dirs_and_seeds():
    p = plan({"fuzz/Cargo.toml": FUZZ_TOML}, engine="cargo-fuzz", root="svc")
    assert (p["legs"][0]["dir"], p["legs"][0]["seed"], p["legs"][0]["root"]) == ("svc", "svc/fuzz/corpus/decode", "svc")


def test_atheris_and_jazzer_targets_are_files():
    files = {
        "fuzz/parse.py": "import atheris\natheris.Setup(argv, f)\n",
        "fuzz/helper.py": "x = 1\n",
        "fuzz/read.fuzz.js": "",
        "fuzz/other.js": "",
    }
    a = plan(files, engine="atheris")
    assert [(t["id"], t["seed"]) for t in a["legs"]] == [("fuzz/parse.py", "fuzz/corpus/parse")]
    j = plan(files, engine="jazzer")
    assert [(t["id"], t["seed"]) for t in j["legs"]] == [("fuzz/read.fuzz.js", "fuzz/corpus/read")]


def test_a_listed_target_matches_by_id_or_unique_name():
    files = {"a/x_test.go": GO_TEST, "b/y_test.go": "func FuzzA(f *testing.F) {}\n", "go.mod": ""}
    assert [t["id"] for t in plan(files, targets='["a:FuzzA", "FuzzB"]')["legs"]] == ["a:FuzzA", "a:FuzzB"]
    with pytest.raises(CiwfError, match="ambiguous"):
        plan(files, targets='["FuzzA"]')
    with pytest.raises(CiwfError, match="no go target 'FuzzZ'"):
        plan(files, targets='["FuzzZ"]')


def test_a_file_engine_takes_any_listed_file_that_exists():
    files = {"h/odd.py": "", "h/other.py": ""}
    assert [t["id"] for t in plan(files, engine="atheris", targets='["h/odd.py"]')["legs"]] == ["h/odd.py"]
    with pytest.raises(CiwfError, match="no atheris target"):
        plan(files, engine="atheris", targets='["h/missing.py"]')


@pytest.mark.parametrize("targets", ["{}", "[1]", '[""]', "nope"])
def test_targets_must_be_auto_or_a_list_of_names(targets):
    with pytest.raises(CiwfError, match="targets must be"):
        plan({}, targets=targets)


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"engine": "afl"}, "engine must be"),
        ({"sanitizer": "ubsan"}, "sanitizer must be"),
        ({"corpus": "bucket"}, "corpus must be"),
        ({"seconds": "0"}, "seconds-per-target"),
        ({"seconds": "5m"}, "seconds-per-target"),
    ],
)
def test_bad_inputs_are_refused(over, message):
    with pytest.raises(CiwfError, match=message):
        plan({"go.mod": "", "a_test.go": GO_TEST}, **over)


def test_target_slugs_are_unique_and_safe_for_artifact_names():
    files = {"a/b_test.go": "func FuzzX(f *testing.F) {}\n", "a-b_test.go": "func FuzzX(f *testing.F) {}\n", "go.mod": ""}
    p = plan(files)
    slugs = [t["slug"] for t in p["legs"]]
    assert len(set(slugs)) == len(slugs)
    assert all(s.replace("-", "").isalnum() for s in slugs)


def test_schemathesis_is_one_target_without_a_corpus():
    p = plan({}, engine="schemathesis", schema="http://localhost:8000/openapi.json")
    assert [(t["id"], t["store"]) for t in p["legs"]] == [("schemathesis", "")]
    assert (p["restore"], p["save"]) == (False, False)
    with pytest.raises(CiwfError, match="needs the `schema` input"):
        plan({}, engine="schemathesis")


def test_too_many_targets_are_refused():
    src = "".join(f"func Fuzz{i}(f *testing.F) {{}}\n" for i in range(fuzz.MAX_TARGETS + 1))
    with pytest.raises(CiwfError, match="matrix legs"):
        plan({"go.mod": "", "a_test.go": src})


TOOLS = {"atheris": "3.1.0", "schemathesis": "4.36.4", "schema": "http://x/api.json", "base_url": "", "jazzer": "/t/jazzer"}


def leg(engine, **over):
    base = {"id": "t", "name": "t", "engine": engine, "root": ".", "dir": "d", "seconds": 60, "sanitizer": "address"}
    return {**base, **over}


def test_cargo_fuzz_writes_new_inputs_to_the_cache_dir_and_reads_the_seed_dir():
    argv, cwd = fuzz.fuzz_command(leg("cargo-fuzz", name="parse"), TOOLS, "/w/corpus", "/r/seed", "/w/crashes")
    assert cwd == "d"
    assert argv == [
        "cargo", "fuzz", "run", "--sanitizer", "address", "parse", "/w/corpus", "/r/seed",
        "--", "-max_total_time=60", "-artifact_prefix=/w/crashes/",
    ]  # fmt: skip


def test_go_fuzzes_one_function_in_its_package_for_the_time_budget():
    argv, cwd = fuzz.fuzz_command(leg("go", name="FuzzA"), TOOLS, "/w/c", "", "/w/crashes")
    assert (argv, cwd) == (["go", "test", "-run=^$", "-fuzz=^FuzzA$", "-fuzztime=60s", "."], "d")


def test_atheris_runs_in_the_locked_project_environment(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    assert fuzz.atheris_prefix(str(root), "3.1.0") == ["uv", "run", "--with", "atheris==3.1.0", "python"]
    (root / "uv.lock").write_text("")
    assert fuzz.atheris_prefix(str(root), "3.1.0")[2] == "--frozen"
    assert fuzz.atheris_prefix(str(tmp_path), "3.1.0")[2] == "--no-project"


def test_jazzer_passes_libfuzzer_flags_after_the_double_dash():
    t = leg("jazzer", id="fuzz/read.fuzz.js")
    argv, cwd = fuzz.fuzz_command(t, TOOLS, "/w/corpus", "", "/w/crashes")
    assert argv == ["/t/jazzer", "fuzz/read.fuzz.js", "/w/corpus", "--", "-max_total_time=60", "-artifact_prefix=/w/crashes/"]
    assert cwd == "."


def test_schemathesis_is_time_boxed_and_reports_into_the_crash_dir():
    argv, _ = fuzz.fuzz_command(leg("schemathesis"), {**TOOLS, "base_url": "http://svc"}, "", "", "/w/crashes")
    assert argv[:4] == ["uvx", "schemathesis@4.36.4", "run", "http://x/api.json"]
    assert argv[argv.index("--max-time") + 1] == "60"
    assert argv[argv.index("--report-dir") + 1] == "/w/crashes"
    assert argv[argv.index("--url") + 1] == "http://svc"


def test_minimising_merges_into_a_fresh_dir_except_cargo_fuzz_which_has_cmin():
    spec = fuzz.minimise_command(leg("cargo-fuzz", name="p"), TOOLS, "/w/corpus", "/w/merged", "/w/crashes")
    assert spec is not None
    argv, _, in_place = spec
    assert (argv[:3], in_place) == (["cargo", "fuzz", "cmin"], True)
    assert argv[-1] == "/w/corpus"
    spec = fuzz.minimise_command(leg("jazzer", id="a.fuzz.js"), TOOLS, "/w/corpus", "/w/merged", "/w/crashes")
    assert spec is not None
    argv, _, in_place = spec
    assert argv == ["/t/jazzer", "a.fuzz.js", "/w/merged", "/w/corpus", "--", "-merge=1", "-artifact_prefix=/w/crashes/"]
    assert in_place is False
    assert fuzz.minimise_command(leg("go"), TOOLS, "/w/c", "/w/m", "/w/x") is None


def test_libfuzzer_crash_files_are_collected_but_not_slow_units_or_corpus_files(tmp_path):
    for name in (
        "crash-" + "a" * 40,
        "oom-" + "b" * 40,
        "timeout-" + "c" * 40,
        "leak-" + "d" * 40,
        "slow-unit-" + "e" * 40,
        "f" * 40,
    ):
        (tmp_path / name).write_text("x")
    (tmp_path / ("crash-" + "9" * 40)).mkdir()
    got = fuzz.collect_crashes("cargo-fuzz", str(tmp_path))
    assert got == sorted(["crash-" + "a" * 40, "leak-" + "d" * 40, "oom-" + "b" * 40, "timeout-" + "c" * 40])
    assert fuzz.collect_crashes("cargo-fuzz", str(tmp_path), frozenset({"crash-" + "a" * 40})) == got[1:]


def test_go_crashes_are_the_files_the_run_added(tmp_path):
    (tmp_path / "seed1").write_text("x")
    (tmp_path / "43177111511bfda0").write_text("x")
    assert fuzz.collect_crashes("go", str(tmp_path), frozenset({"seed1"})) == ["43177111511bfda0"]
    assert fuzz.collect_crashes("go", str(tmp_path / "missing")) == []


@pytest.mark.parametrize(
    ("engine", "rc", "crashes", "status"),
    [
        ("cargo-fuzz", 0, [], "pass"),
        ("cargo-fuzz", 1, ["crash-x"], "fail"),
        ("cargo-fuzz", 101, [], "error"),
        ("go", 1, [], "error"),
        ("schemathesis", 1, [], "fail"),
        ("schemathesis", 2, [], "error"),
    ],
)
def test_status_separates_a_crash_from_a_tool_failure(engine, rc, crashes, status):
    assert fuzz.status_of(engine, rc, crashes) == status


def result(id_, status, crashes=()):
    return {"id": id_, "engine": "go", "slug": id_, "status": status, "rc": 0, "crashes": list(crashes)}


@pytest.mark.parametrize(
    ("plan_result", "plan_verdict", "count", "results", "verdict"),
    [
        ("success", "", 2, [result("a", "pass"), result("b", "pass")], "pass"),
        ("success", "", 2, [result("a", "pass"), result("b", "fail", ["c1"])], "fail"),
        ("success", "", 2, [result("a", "error"), result("b", "fail", ["c1"])], "error"),
        ("success", "", 2, [result("a", "pass")], "error"),
        ("success", "", 0, [], "empty"),
        ("success", "error", 0, [], "error"),
        ("failure", "", 0, [], "error"),
    ],
)
def test_the_verdict_covers_every_leg_and_the_plan(plan_result, plan_verdict, count, results, verdict):
    assert fuzz.merge(plan_result, plan_verdict, count, results)["verdict"] == verdict


def test_crashes_name_the_artifact_and_targets_run_skips_errors():
    out = fuzz.merge("success", "", 2, [result("a", "fail", ["crash-1"]), result("b", "error")])
    assert out["crashes"] == [{"target": "a", "engine": "go", "artifact": "fuzz-crashes-a", "files": ["crash-1"]}]
    assert out["targets_run"] == ["a"]
    json.dumps(out)


def test_plan_step_writes_an_error_verdict_and_fails_only_when_enforced(tmp_path, monkeypatch):
    out = tmp_path / "out"
    env = {"GITHUB_OUTPUT": str(out), "CIWF_ENGINE": "go", "CIWF_EVENT": "pull_request", "CIWF_ROOT": "."}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CIWF_ENFORCE", "false")
    assert fuzz.plan_step() == 0
    assert "verdict=error" in out.read_text() and "count=0" in out.read_text()
    monkeypatch.setenv("CIWF_ENFORCE", "true")
    assert fuzz.plan_step() == 1
