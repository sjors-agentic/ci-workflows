import json
import os
import pathlib
import signal
import subprocess

import pytest
import yaml
from ciwf import fuzz
from ciwf.gha import CiwfError

CFG = {
    "engine": "go",
    "rust_harness": "bolero",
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
    "invocation": "abc123",
}

GO_TEST = "package p\nfunc FuzzA(f *testing.F) {}\nfunc FuzzB(t *testing.F) {}\nfunc TestX(t *testing.T) {}\n"
FUZZ_TOML = '[package]\nname = "x-fuzz"\n[[bin]]\nname = "parse"\n[[bin]]\nname = "decode"\n'


def plan(files: dict[str, str], outer_go_mods: frozenset[str] = frozenset(), **over) -> dict:
    return fuzz.build_plan({**CFG, **over}, list(files), lambda p: files.get(p, ""), outer_go_mods)


@pytest.mark.parametrize(
    ("cache", "corpus", "event", "ref", "expected"),
    [
        (True, "cache", "schedule", "refs/heads/main", (True, True)),
        (True, "cache", "workflow_dispatch", "refs/heads/main", (True, False)),
        (True, "cache", "workflow_dispatch", "refs/heads/topic", (True, False)),
        (True, "cache", "push", "refs/heads/main", (True, False)),
        (True, "cache", "schedule", "refs/heads/other", (True, False)),
        (False, "cache", "schedule", "refs/heads/main", (False, False)),
        (True, "none", "schedule", "refs/heads/main", (False, False)),
    ],
)
def test_the_corpus_is_saved_only_by_a_default_branch_schedule_run(cache, corpus, event, ref, expected):
    assert fuzz.cache_plan(cache, corpus, event, ref, "main") == expected


def test_cache_keys_end_in_the_run_id_and_restore_by_prefix():
    key, prefix = fuzz.cache_keys("cargo-fuzz", "fuzz:parse", "refs/heads/main", "42")
    assert key == prefix + "42"
    assert prefix.startswith("fuzz-cargo-fuzz-fuzz-parse-") and prefix.endswith("-")


def test_the_same_target_has_a_cache_prefix_per_ref_so_a_ref_never_restores_another_refs_corpus():
    main = fuzz.cache_keys("bolero", "c:fuzz_add", "refs/heads/main", "1")
    topic = fuzz.cache_keys("bolero", "c:fuzz_add", "refs/heads/topic", "1")
    assert not main[0].startswith(topic[1]) and not topic[0].startswith(main[1])


def test_a_leg_restores_only_the_corpus_its_own_ref_saved():
    files = {"a_test.go": GO_TEST, "go.mod": ""}
    main = plan(files, ref="refs/heads/main")["legs"][0]
    topic = plan(files, ref="refs/heads/topic", event="workflow_dispatch")["legs"][0]
    assert main["restore_key"] != topic["restore_key"]
    assert main["work"] == topic["work"]


def test_a_cache_key_depends_on_the_target_and_not_on_the_other_selected_targets():
    files = {"a/b_test.go": "func FuzzX(f *testing.F) {}\n", "a-b_test.go": "func FuzzX(f *testing.F) {}\n", "go.mod": ""}
    ids = [t["id"] for t in plan(files)["legs"]]
    forward = {t["id"]: t["restore_key"] for t in plan(files, targets=json.dumps(ids))["legs"]}
    backward = {t["id"]: t["restore_key"] for t in plan(files, targets=json.dumps(ids[::-1]))["legs"]}
    alone = {t["id"]: t["restore_key"] for t in plan(files, targets=json.dumps(ids[1:]))["legs"]}
    assert forward == backward
    assert len(set(forward.values())) == 2
    assert alone[ids[1]] == forward[ids[1]]


def test_a_targets_cache_path_and_key_do_not_depend_on_the_other_selected_targets():
    files = {"a/b.fuzz.js": "", "a-b.fuzz.js": ""}
    ids = [t["id"] for t in plan(files, engine="jazzer")["legs"]]

    def stored(order):
        legs = plan(files, engine="jazzer", targets=json.dumps(order))["legs"]
        return {t["id"]: (t["work"], t["store"], t["key"]) for t in legs}

    assert stored(ids) == stored(ids[::-1]) == {**stored(ids[:1]), **stored(ids[1:])}
    assert len({v[0] for v in stored(ids).values()}) == 2

    def slugs(order):
        return {t["id"]: t["slug"] for t in plan(files, engine="jazzer", targets=json.dumps(order))["legs"]}

    assert slugs(ids) != slugs(ids[::-1])  # the slug still follows selection order, so the path must not use it


def test_the_same_target_id_under_two_roots_has_two_cache_keys():
    files = {"svc/fuzz/Cargo.toml": FUZZ_TOML, "fuzz/Cargo.toml": FUZZ_TOML}
    under_svc = plan(files, engine="rust", rust_harness="cargo-fuzz", root="svc")["legs"][0]["restore_key"]
    at_top = plan(files, engine="rust", rust_harness="cargo-fuzz", root=".")["legs"][0]["restore_key"]
    assert under_svc != at_top


def test_artifact_names_carry_the_invocation_so_two_calls_in_one_run_do_not_collide():
    one = plan({"a_test.go": GO_TEST, "go.mod": ""}, invocation="aaa")["legs"][0]
    two = plan({"a_test.go": GO_TEST, "go.mod": ""}, invocation="bbb")["legs"][0]
    assert one["slug"] == two["slug"]
    assert len({one["crash_artifact"], two["crash_artifact"], one["result_artifact"], two["result_artifact"]}) == 4
    assert one["result_artifact"].startswith("fuzz-result-aaa-")


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
def test_a_pull_request_event_is_refused(event):
    with pytest.raises(CiwfError, match="does not run on"):
        plan({"a_test.go": GO_TEST}, event=event)


def test_go_targets_are_the_fuzz_functions_with_a_testing_f():
    p = plan({"pkg/a_test.go": GO_TEST, "go.mod": "", "vendor/x/y_test.go": GO_TEST})
    assert [t["id"] for t in p["legs"]] == ["pkg:FuzzA", "pkg:FuzzB"]
    leg = p["legs"][0]
    assert (leg["dir"], leg["go_mod"], leg["store"], leg["seed"]) == ("pkg", "go.mod", "", "")
    assert leg["key"] == leg["restore_key"] + "42"
    assert leg["restore_key"].startswith("fuzz-go-pkg-FuzzA-")


def test_a_go_function_defined_in_two_platform_files_is_one_target():
    src = "func FuzzA(f *testing.F) {}\n"
    p = plan({"pkg/a_linux_test.go": src, "pkg/a_windows_test.go": src, "go.mod": ""})
    assert [t["id"] for t in p["legs"]] == ["pkg:FuzzA"]


def test_go_has_no_minimiser_so_it_has_no_evolving_corpus_to_save():
    p = plan({"a_test.go": GO_TEST, "go.mod": ""})
    assert (p["restore"], p["save"]) == (False, False)
    assert {t["store"] for t in p["legs"]} == {""}
    t = leg("go", name="FuzzA")
    assert fuzz._minimise(t, TOOLS, {}, "/nowhere", "/c", "/w") is False


def test_a_go_root_inside_a_module_finds_the_go_mod_above_it():
    p = plan({"parse_test.go": GO_TEST}, root="internal/parse", outer_go_mods=frozenset({"go.mod"}))
    assert [(t["dir"], t["go_mod"]) for t in p["legs"]] == [("internal/parse", "go.mod")] * 2
    nearer = plan({"parse_test.go": GO_TEST}, root="internal/parse", outer_go_mods=frozenset({"go.mod", "internal/go.mod"}))
    assert nearer["legs"][0]["go_mod"] == "internal/go.mod"
    with pytest.raises(CiwfError, match="no go.mod"):
        plan({"parse_test.go": GO_TEST}, root="internal/parse")


def test_the_plan_step_reads_a_tracked_go_mod_above_root(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "internal" / "parse").mkdir(parents=True)
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / "internal" / "parse" / "a_test.go").write_text(GO_TEST)
    git("add", ".")
    out = tmp_path / "out"
    monkeypatch.chdir(tmp_path)
    for k, v in {"GITHUB_OUTPUT": str(out), "CIWF_ENGINE": "go", "CIWF_EVENT": "schedule", "CIWF_ROOT": "internal/parse"}.items():
        monkeypatch.setenv(k, v)
    assert fuzz.plan_step() == 0
    matrix = next(line for line in out.read_text().splitlines() if line.startswith("matrix="))
    assert [t["go_mod"] for t in json.loads(matrix[len("matrix=") :])["target"]] == ["go.mod", "go.mod"]


def test_a_go_target_without_a_go_mod_is_an_error():
    with pytest.raises(CiwfError, match="no go.mod"):
        plan({"a_test.go": GO_TEST})


def test_cargo_fuzz_targets_come_from_the_bins_of_each_fuzz_manifest():
    files = {"fuzz/Cargo.toml": FUZZ_TOML, "crates/c/fuzz/Cargo.toml": '[[bin]]\nname = "z"\n', "Cargo.toml": ""}
    p = plan(files, engine="rust", rust_harness="cargo-fuzz", root=".")
    assert [t["id"] for t in p["legs"]] == ["crates/c:z", "decode", "parse"]
    z = p["legs"][0]
    assert (z["dir"], z["seed"], z["store"]) == ("crates/c", "crates/c/fuzz/corpus/z", "corpus")


BOLERO_SRC = """
use bolero::check;
#[test]
fn fuzz_add() {
    check!().with_type().for_each(|(a, b): &(u32, u32)| a.wrapping_add(*b) == b.wrapping_add(*a));
}
#[test]
fn plain() { assert_eq!(1 + 1, 2); }
#[test]
#[cfg_attr(kani, kani::proof)]
pub fn decode_roundtrip() {
    bolero::check!().with_type::<u8>().for_each(|b| *b == *b);
}
"""


def test_bolero_targets_are_the_tests_that_call_check_in_the_package_that_owns_them():
    files = {
        "Cargo.toml": "",
        "crates/c/Cargo.toml": "",
        "crates/c/src/lib.rs": BOLERO_SRC,
        "src/lib.rs": "#[test]\nfn other() { bolero::check!().for_each(|_| true); }\n",
        "src/helper.rs": "#[test]\nfn not_fuzz() { check!(1); }\n",
        "target/debug/x.rs": BOLERO_SRC,
    }
    p = plan(files, engine="rust")
    assert p["engine"] == "bolero"
    assert [(t["id"], t["dir"]) for t in p["legs"]] == [
        ("crates/c:decode_roundtrip", "crates/c"),
        ("crates/c:fuzz_add", "crates/c"),
        ("other", "."),
    ]
    assert {t["store"] for t in p["legs"]} == {"corpus"} and {t["seed"] for t in p["legs"]} == {""}


def test_a_package_with_an_ordinary_module_and_a_harness_plans_the_harness_only():
    files = {
        "Cargo.toml": "",
        "src/lib.rs": BOLERO_SRC,
        "src/note.rs": "// bolero harnesses are in tests/\n",
        "src/plain.rs": "#[test]\nfn only_plain() { assert!(true); }\n",
    }
    assert [t["id"] for t in plan(files, engine="rust")["legs"]] == ["decode_roundtrip", "fuzz_add"]


def test_a_bolero_macro_in_a_comment_or_a_string_or_a_helper_does_not_make_the_preceding_test_a_target():
    src = """
use bolero::check;
#[test]
fn ordinary() { assert!(true); }
// check!().for_each(|_| true);
/* nested /* bolero::check!() */ still a comment */
#[test]
fn quoted() { let _ = "check!(  }"; let _ = r#"{ check!() "#; let _ = '"'; }
fn helper() { check!().for_each(|_| true); }
#[test]
fn real() { check!().for_each(|_| true); }
"""
    assert fuzz.bolero_tests(src) == ["real"]


def test_a_test_that_gets_check_through_super_is_found_when_the_package_depends_on_bolero():
    child = "use super::*;\n#[test]\nfn fuzz_inner() { check!().for_each(|_| true); }\n"
    with_dep = {"Cargo.toml": '[dev-dependencies]\nbolero = "0.13"\n', "src/m.rs": child}
    assert [t["id"] for t in plan(with_dep, engine="rust")["legs"]] == ["fuzz_inner"]
    assert plan({"Cargo.toml": "", "src/m.rs": child}, engine="rust")["legs"] == []


def test_rust_runs_the_harness_that_rust_harness_names_and_refuses_another():
    files = {"Cargo.toml": "", "src/lib.rs": BOLERO_SRC, "fuzz/Cargo.toml": FUZZ_TOML}
    assert plan(files, engine="rust")["engine"] == "bolero"
    assert [t["id"] for t in plan(files, engine="rust", rust_harness="cargo-fuzz")["legs"]] == ["decode", "parse"]
    with pytest.raises(CiwfError, match="rust-harness must be"):
        plan(files, engine="rust", rust_harness="afl")
    with pytest.raises(CiwfError, match="engine must be"):
        plan(files, engine="cargo-fuzz")


def test_bolero_and_cargo_fuzz_targets_of_one_project_have_separate_cache_keys():
    a = fuzz.cache_keys("bolero", "crates/c:fuzz_add", "refs/heads/main", "1")[1]
    assert a != fuzz.cache_keys("cargo-fuzz", "crates/c:fuzz_add", "refs/heads/main", "1")[1]


def test_a_bolero_test_is_found_by_its_name_in_the_cargo_bolero_list():
    listing = (
        "   Compiling x v0.1.0\n"
        '{"package":"c","test":"parse::tests::fuzz_add"}\n'
        '{"package":"c","test":"decode_roundtrip"}\n'
        "not json\n"
    )
    assert fuzz.bolero_test_name(listing, "fuzz_add") == "parse::tests::fuzz_add"
    assert fuzz.bolero_test_name(listing, "decode_roundtrip") == "decode_roundtrip"
    with pytest.raises(CiwfError, match="no test 'add'"):
        fuzz.bolero_test_name(listing, "add")
    two = listing + '{"package":"c","test":"other::fuzz_add"}\n'
    with pytest.raises(CiwfError, match="several bolero tests"):
        fuzz.bolero_test_name(two, "fuzz_add")


def test_a_root_below_the_repository_prefixes_dirs_and_seeds():
    p = plan({"fuzz/Cargo.toml": FUZZ_TOML}, engine="rust", rust_harness="cargo-fuzz", root="svc")
    assert (p["legs"][0]["dir"], p["legs"][0]["seed"], p["legs"][0]["root"]) == ("svc", "svc/fuzz/corpus/decode", "svc")


def test_atheris_targets_are_files_that_call_setup_not_files_that_mention_it():
    files = {
        "a.py": "import atheris\natheris.Setup(sys.argv, f)\n",
        "b.py": "import atheris as at\nat.Setup(sys.argv, f)\n",
        "c.py": "from atheris import Setup\nSetup(sys.argv, f)\n",
        "d.py": 'EXAMPLE = "atheris.Setup(argv, f)"\n# atheris.Setup(argv, f)\n',
        "e.py": "import other\nother.Setup(argv, f)\n",
        "f.py": "atheris.Setup(argv\n",
    }
    assert [t["id"] for t in plan(files, engine="atheris")["legs"]] == ["a.py", "b.py", "c.py"]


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


def test_bolero_fuzzes_on_libfuzzer_into_the_cache_dir_and_the_crash_dir():
    t = leg("bolero", name="fuzz_add", test="tests::fuzz_add", sanitizer="none")
    argv, cwd = fuzz.fuzz_command(t, TOOLS, "/w/corpus", "", "/w/crashes")
    assert cwd == "d"
    assert argv == [
        *["cargo", "bolero", "test", "--engine", "libfuzzer", "--sanitizer", "NONE", "-T", "60s"],
        *["--corpus-dir", "/w/corpus", "--crashes-dir", "/w/crashes", "tests::fuzz_add"],
    ]
    assert fuzz.fuzz_command({**t, "sanitizer": "address"}, TOOLS, "/w/corpus", "", "/w/crashes")[0][6] == "address"


def test_bolero_minimises_by_merging_the_corpus_into_a_fresh_dir_without_the_crash_files():
    t = leg("bolero", name="fuzz_add", test="tests::fuzz_add")
    spec = fuzz.minimise_command(t, TOOLS, "/w/corpus", "/w/merged", "/w/crashes")
    assert spec is not None
    argv = spec[0]
    assert argv[argv.index("--corpus-dir") + 1] == "/w/merged"
    assert argv[argv.index("--crashes-dir") + 1] == "/w/merged.crashes"
    assert "--engine-args=-merge=1" in argv and "--engine-args=/w/corpus" in argv
    assert "/w/crashes" not in argv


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


def test_minimising_merges_into_a_fresh_dir_with_the_engines_own_runner():
    spec = fuzz.minimise_command(leg("cargo-fuzz", name="p"), TOOLS, "/w/corpus", "/w/merged", "/w/crashes")
    assert spec is not None
    argv, _ = spec
    assert argv == [
        "cargo", "fuzz", "run", "--sanitizer", "address", "p", "/w/merged", "/w/corpus",
        "--", "-merge=1", "-artifact_prefix=/w/crashes/",
    ]  # fmt: skip
    spec = fuzz.minimise_command(leg("jazzer", id="a.fuzz.js"), TOOLS, "/w/corpus", "/w/merged", "/w/crashes")
    assert spec is not None
    assert spec[0] == ["/t/jazzer", "a.fuzz.js", "/w/merged", "/w/corpus", "--", "-merge=1", "-artifact_prefix=/w/crashes/"]
    assert fuzz.minimise_command(leg("go"), TOOLS, "/w/c", "/w/m", "/w/x") is None


def test_a_failed_merge_leaves_the_corpus_alone_and_is_not_saved(tmp_path, monkeypatch):
    store = tmp_path / "corpus"
    store.mkdir()
    (store / "input").write_text("x")
    t = leg("jazzer", id="a.fuzz.js")

    def merge_that(rc):
        def run(argv, **_):
            (tmp_path / "merged" / "kept").write_text("y")
            return rc

        return run

    monkeypatch.setattr(fuzz.gha, "run", merge_that(1))
    assert fuzz._minimise(t, TOOLS, {}, str(store), "/c", str(tmp_path)) is False
    assert os.listdir(store) == ["input"]
    monkeypatch.setattr(fuzz.gha, "run", merge_that(0))
    assert fuzz._minimise(t, TOOLS, {}, str(store), "/c", str(tmp_path)) is True
    assert os.listdir(store) == ["kept"]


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
        ("schemathesis", 0, [], "pass"),
        ("schemathesis", 0, ["junit.xml"], "pass"),
        ("schemathesis", 1, ["junit.xml"], "fail"),
        ("schemathesis", 2, ["junit.xml"], "error"),
        ("schemathesis", 127, [], "error"),
    ],
)
def test_status_separates_a_crash_from_a_tool_failure(engine, rc, crashes, status):
    assert fuzz.status_of(engine, rc, crashes) == status


def result(id_, status, crashes=()):
    return {
        "id": id_, "engine": "go", "slug": id_, "artifact": f"fuzz-crashes-i-{id_}",
        "status": status, "rc": 0, "crashes": list(crashes),
    }  # fmt: skip


@pytest.mark.parametrize(
    ("plan_result", "plan_verdict", "invocation", "expected", "results", "verdict"),
    [
        ("success", "", "i", ["a", "b"], [result("a", "pass"), result("b", "pass")], "pass"),
        ("success", "", "i", ["a", "b"], [result("a", "pass"), result("b", "fail", ["c1"])], "fail"),
        ("success", "", "i", ["a", "b"], [result("a", "error"), result("b", "fail", ["c1"])], "error"),
        ("success", "", "i", ["a", "b"], [result("a", "pass")], "error"),
        ("success", "", "i", ["a", "b"], [result("a", "pass"), result("c", "pass")], "error"),
        ("success", "", "i", ["a", "b"], [result("a", "pass"), result("a", "pass")], "error"),
        ("success", "", "i", ["a"], [result("a", "pass"), result("b", "fail", ["c1"])], "error"),
        ("success", "", "i", [], [], "empty"),
        ("success", "error", "i", [], [], "error"),
        ("failure", "", "", [], [], "error"),
        ("success", "", "", [], [], "error"),
    ],
)
def test_the_verdict_covers_every_expected_target_and_the_plan(plan_result, plan_verdict, invocation, expected, results, verdict):
    assert fuzz.merge(plan_result, plan_verdict, invocation, expected, results)["verdict"] == verdict


def test_crashes_name_the_artifact_and_targets_run_skips_errors():
    out = fuzz.merge("success", "", "i", ["a", "b"], [result("a", "fail", ["crash-1"]), result("b", "error")])
    assert out["crashes"] == [{"target": "a", "engine": "go", "artifact": "fuzz-crashes-i-a", "files": ["crash-1"]}]
    assert out["targets_run"] == ["a"]
    json.dumps(out)


def test_a_target_with_no_result_is_listed_as_missing():
    assert fuzz.merge("success", "", "i", ["a", "b"], [result("a", "pass")])["missing"] == ["b"]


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


@pytest.mark.parametrize("env", [{"CIWF_ROOT": "../outside"}, {"CIWF_CACHE": "maybe"}, {"CIWF_EVENT": "pull_request"}])
def test_input_failures_are_a_report_only_error_verdict(tmp_path, monkeypatch, env):
    out = tmp_path / "out"
    for k, v in {"GITHUB_OUTPUT": str(out), "CIWF_ENGINE": "go", "CIWF_ENFORCE": "false", **env}.items():
        monkeypatch.setenv(k, v)
    assert fuzz.plan_step() == 0
    assert "verdict=error" in out.read_text()
    monkeypatch.setenv("CIWF_ENFORCE", "true")
    assert fuzz.plan_step() == 1


def test_each_plan_gets_its_own_invocation_id(tmp_path, monkeypatch):
    ids = []
    for n in range(2):
        out = tmp_path / f"out{n}"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        monkeypatch.setenv("CIWF_ENGINE", "schemathesis")
        monkeypatch.setenv("CIWF_SCHEMA", "http://x/s.json")
        monkeypatch.setenv("CIWF_EVENT", "schedule")
        assert fuzz.plan_step() == 0
        ids.append(next(line for line in out.read_text().splitlines() if line.startswith("invocation=")))
    assert ids[0] != ids[1] and len(ids[0]) > len("invocation=")


def test_go_registers_only_a_function_the_active_build_lists():
    assert fuzz.go_registers("FuzzA\nok  \tex\t0.003s\n", "FuzzA")
    assert not fuzz.go_registers("FuzzAB\nok  \tex\t0.003s\n", "FuzzA")
    assert not fuzz.go_registers("ok  \tex\t0.003s\n", "FuzzW")


def test_a_failing_committed_seed_is_collected_though_go_wrote_no_file(tmp_path):
    testdata, crashes = tmp_path / "FuzzA", tmp_path / "crashes"
    testdata.mkdir()
    crashes.mkdir()
    (testdata / "seedfile").write_text("go test fuzz v1\n")
    out = "fuzz: elapsed: 0s\nfailure while testing seed corpus entry: FuzzA/seedfile\n--- FAIL: FuzzA\n"
    got = fuzz.collect_go_crashes("FuzzA", out, str(testdata), frozenset({"seedfile"}), str(crashes))
    assert got == ["seedfile"]
    assert (crashes / "seedfile").read_text() == "go test fuzz v1\n"
    assert fuzz.status_of("go", 1, got) == "fail"


def test_a_failing_inline_seed_keeps_the_go_output(tmp_path):
    testdata, crashes = tmp_path / "missing", tmp_path / "crashes"
    crashes.mkdir()
    out = "failure while testing seed corpus entry: FuzzA/seed#0\n--- FAIL: FuzzA\n"
    got = fuzz.collect_go_crashes("FuzzA", out, str(testdata), frozenset(), str(crashes))
    assert got == ["go-test.log"]
    assert "seed#0" in (crashes / "go-test.log").read_text()


def test_a_go_failure_with_no_seed_diagnostic_and_no_new_file_has_no_crash(tmp_path):
    crashes = tmp_path / "crashes"
    crashes.mkdir()
    assert (
        fuzz.collect_go_crashes("FuzzA", "FAIL\texample [build failed]\n", str(tmp_path / "t"), frozenset(), str(crashes)) == []
    )


def test_jazzer_comes_from_the_project_after_its_install_and_from_the_nested_package(tmp_path, monkeypatch):
    (tmp_path / "pkgs" / "a").mkdir(parents=True)
    (tmp_path / "package-lock.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    t = {"root": ".", "dir": "pkgs/a"}
    installed = tmp_path / "node_modules" / ".bin"

    def npm_ci(argv, cwd):
        installed.mkdir(parents=True)
        (installed / "jazzer").write_text("")
        return 0

    tools = {"jazzer": "/pinned/jazzer"}
    assert fuzz.use_project_jazzer(t, tools, run=npm_ci) is True
    assert tools["jazzer"] == str(installed / "jazzer")
    nested = {"jazzer": "/pinned/jazzer"}
    nested_bin = tmp_path / "pkgs" / "a" / "node_modules" / ".bin"
    nested_bin.mkdir(parents=True)
    (nested_bin / "jazzer").write_text("")
    assert fuzz.use_project_jazzer(t, nested, run=lambda argv, cwd: 0) is True
    assert nested["jazzer"] == str(nested_bin / "jazzer")


def test_jazzer_falls_back_to_the_pinned_binary_when_the_project_has_none_or_the_install_fails(tmp_path, monkeypatch):
    (tmp_path / "package-lock.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    t = {"root": ".", "dir": "."}
    tools = {"jazzer": "/pinned/jazzer"}
    assert fuzz.use_project_jazzer(t, tools, run=lambda argv, cwd: 0) is True
    assert tools["jazzer"] == "/pinned/jazzer"
    assert fuzz.use_project_jazzer(t, tools, run=lambda argv, cwd: 1) is False


class FakeServiceGroup:
    """A process group and a clock the test controls: `sleep` advances the clock, signals change the group."""

    def __init__(self, ignores_term: bool):
        self.ignores_term = ignores_term
        self.now = 0.0
        self.alive = True
        self.sent: list[tuple[signal.Signals, float]] = []
        self.polls = 0
        self.waited = False
        self.pid = 4242

    def killpg(self, pgid: int, sig: int) -> None:
        assert pgid == self.pid
        if not self.alive:
            raise ProcessLookupError
        if sig:
            self.sent.append((signal.Signals(sig), self.now))
        if sig == signal.SIGKILL or (sig == signal.SIGTERM and not self.ignores_term):
            self.alive = False

    def poll(self) -> None:
        self.polls += 1

    def wait(self) -> None:
        self.waited = True

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def stop(self, grace: float) -> list[signal.Signals]:
        fuzz.stop_service(self, grace, killpg=self.killpg, monotonic=lambda: self.now, sleep=self.sleep)
        return [sig for sig, _ in self.sent]


def test_a_service_child_that_ignores_sigterm_is_killed_only_after_the_grace_period():
    group = FakeServiceGroup(ignores_term=True)
    assert group.stop(grace=10) == [signal.SIGTERM, signal.SIGKILL]
    assert group.sent[1][1] >= 10
    assert group.polls > 0 and group.waited


def test_a_service_that_exits_on_sigterm_is_stopped_without_escalating_to_sigkill():
    group = FakeServiceGroup(ignores_term=False)
    assert group.stop(grace=10) == [signal.SIGTERM]
    assert group.sent[0][1] == 0
    assert group.polls > 0 and not group.waited


def test_a_service_group_that_is_already_gone_is_not_signalled_twice():
    group = FakeServiceGroup(ignores_term=False)
    group.alive = False
    assert group.stop(grace=10) == []
    assert not group.waited


def test_the_report_job_returns_an_error_verdict_and_no_crashes_when_the_report_step_never_ran():
    workflow = yaml.safe_load(
        pathlib.Path(__file__).parent.parent.joinpath(".github/workflows/fuzz.yml").read_text(encoding="utf-8")
    )
    outputs = workflow["jobs"]["report"]["outputs"]
    nothing_ran = fuzz.merge("failure", "", "", [], [])

    def fallback(name):
        return outputs[name].rsplit("||", 1)[1].strip(" }'")

    assert fallback("verdict") == nothing_ran["verdict"] == "error"
    assert json.loads(fallback("crashes")) == nothing_ran["crashes"]
    assert json.loads(fallback("targets-run")) == nothing_ran["targets_run"]
