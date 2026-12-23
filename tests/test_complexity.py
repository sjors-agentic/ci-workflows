"""The complexity check's tool choice, parsers and rules (scripts/ciwf/complexity.py).

The tools run in fixtures/hygiene through self-test-hygiene.yml; the diff and baseline rules against a real git base
are in tests/test_hygiene.py.
"""

import json
import shutil
from pathlib import Path

import pytest
from ciwf import complexity as cx
from ciwf.gha import CiwfError


def fn(file: str, name: str, score: int, line: int = 1, tool: str = "lizard") -> dict:
    return cx.func(file, name, line, score, tool)


# --- the diff rules ------------------------------------------------------------------------------------------------


def test_a_new_function_over_the_limit_fails():
    v = cx.judge_diff([fn("a.py", "f", 16)], [], 15)
    assert [(e["key"], e["why"]) for e in v["failing"]] == [("a.py::f", "new over the limit")]


def test_a_function_that_rose_fails_whether_it_was_over_the_limit_or_not():
    v = cx.judge_diff([fn("a.py", "f", 18), fn("a.py", "g", 16)], [fn("a.py", "f", 17), fn("a.py", "g", 9)], 15)
    assert [(e["key"], e["why"]) for e in v["failing"]] == [("a.py::f", "rose from 17"), ("a.py::g", "rose from 9")]


def test_an_unchanged_or_lowered_function_passes_with_a_warning():
    v = cx.judge_diff([fn("a.py", "f", 20), fn("a.py", "g", 16)], [fn("a.py", "f", 20), fn("a.py", "g", 30)], 15)
    assert v["failing"] == []
    assert [(e["key"], e["why"]) for e in v["legacy"]] == [("a.py::f", "unchanged"), ("a.py::g", "lowered from 30")]


def test_a_renamed_file_keeps_its_functions_base_scores():
    v = cx.judge_diff([fn("new.py", "f", 20)], [fn("old.py", "f", 20)], 15, {"old.py": "new.py"})
    assert (v["failing"], [e["why"] for e in v["legacy"]]) == ([], ["unchanged"])


def test_a_repeated_name_in_one_file_is_told_apart_by_line_order():
    keys = cx.keyed([fn("a.go", "init", 3, line=40), fn("a.go", "init", 2, line=4), fn("b.go", "init", 1)])
    assert {k: f["line"] for k, f in keys.items()} == {"a.go::init": 4, "a.go::init#2": 40, "b.go::init": 1}


# --- the full rules ------------------------------------------------------------------------------------------------


def test_the_baseline_allows_its_score_and_no_more():
    head = [fn("a.py", "ok", 20), fn("a.py", "above", 18), fn("a.py", "missing", 16), fn("a.py", "small", 3)]
    v = cx.judge_full(head, {"a.py::ok": 20, "a.py::above": 17}, 15)
    assert [(e["key"], e["why"]) for e in v["failing"]] == [
        ("a.py::above", "above its baseline 17"),
        ("a.py::missing", "not in the baseline"),
    ]
    assert [e["key"] for e in v["legacy"]] == ["a.py::ok"]


def test_a_stale_baseline_entry_is_a_prune_warning():
    head = [fn("a.py", "fixed", 9), fn("a.py", "better", 18)]
    v = cx.judge_full(head, {"a.py::gone": 30, "a.py::fixed": 20, "a.py::better": 25}, 15)
    assert v["failing"] == []
    assert [(e["key"], e["why"]) for e in v["prune"]] == [
        ("a.py::better", "now 18, lower the entry from 25"),
        ("a.py::fixed", "now 9, at or under the limit 15"),
        ("a.py::gone", "gone"),
    ]


def test_the_ratchet_only_lowers_and_drops_unless_it_may_grow():
    head = [fn("a.py", "f", 18), fn("a.py", "g", 30), fn("a.py", "new", 20)]
    baseline = {"a.py::f": 25, "a.py::g": 22, "a.py::gone": 40}
    assert cx.updated_baseline(baseline, head, 15, grow=False) == {"a.py::f": 18, "a.py::g": 22}
    assert cx.updated_baseline(baseline, head, 15, grow=True) == {"a.py::f": 18, "a.py::g": 30, "a.py::new": 20}


def test_a_baseline_that_is_not_a_score_map_is_an_error(tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"functions": {"a.py::f": "high"}}), encoding="utf-8")
    with pytest.raises(CiwfError, match="must be an object with `functions`"):
        cx.load_baseline(str(path))
    assert cx.load_baseline(str(tmp_path / "absent.json")) == {}


# --- one tool per language -----------------------------------------------------------------------------------------


def test_each_language_gets_one_tool_and_the_linters_rule_decides_js_and_go(tmp_path):
    assert cx.select_tools(str(tmp_path), ["rust", "python", "js", "go"]) == {
        "python": "complexipy", "js": "lizard", "go": "lizard", "rust": "lizard", "other": "lizard",
    }  # fmt: skip
    (tmp_path / "biome.jsonc").write_text(
        '{ "$schema": "https://biomejs.dev/schemas/2.6.11/schema.json", // the rule is in the shared base\n'
        '  "extends": ["./.config/ciwf/biome-base.json"], }',
        encoding="utf-8",
    )
    (tmp_path / ".config" / "ciwf").mkdir(parents=True)
    rule = {"level": "error", "options": {"maxAllowedComplexity": 15}}
    base = {"linter": {"rules": {"complexity": {"noExcessiveCognitiveComplexity": rule}}}}
    (tmp_path / ".config" / "ciwf" / "biome-base.json").write_text(json.dumps(base), encoding="utf-8")
    (tmp_path / ".golangci.yml").write_text("version: '2'\nlinters:\n  default: standard\n  enable:\n    - gocognit\n", "utf-8")
    assert cx.select_tools(str(tmp_path), ["js", "go"]) == {"js": "biome", "go": "gocognit", "other": "lizard"}


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("linters:\n  enable: [gocyclo, gocognit]\n", True),
        ("linters:\n  default: all\n", True),
        ("linters:\n  default: all\n  disable:\n    - gocognit\n", False),
        ("linters:\n  enable:\n    - gocyclo\nsettings:\n  enable:\n    - gocognit\n", False),
    ],
)
def test_golangci_enables_gocognit_by_list_or_by_default_all(text, want):
    assert cx.golangci_yaml_enables(text) is want


def test_a_biome_rule_at_warn_or_off_leaves_js_to_lizard(tmp_path):
    (tmp_path / "biome.json").write_text(
        json.dumps({"linter": {"rules": {"complexity": {"noExcessiveCognitiveComplexity": "warn"}}}}), encoding="utf-8"
    )
    assert cx.select_tools(str(tmp_path), ["js"])["js"] == "lizard"


def test_generated_code_and_unknown_files_are_not_measured():
    files = ["src/a.py", "gen/x_pb2.py", "web/node_modules/m/i.js", "api/a.pb.go", "README.md", "src/Main.java"]
    assert cx.measured(files, cx.select_tools(".", ["python"])) == {"complexipy": ["src/a.py"], "lizard": ["src/Main.java"]}


# --- parsers -------------------------------------------------------------------------------------------------------


def test_lizard_rows_carry_the_cognitive_score_the_length_and_the_parameters(tmp_path):
    out = tmp_path / "l.csv"
    out.write_text(
        '2,1,9,1,2,"ok@1-2@./lz/ok.rs","./lz/ok.rs","ok","ok( a )",1,2,0\n'
        '90,10,72,6,95,"hard@1-95@lz/hard.rs","lz/hard.rs","Hard::run","run( a, b, c, d, e, f )",1,95,26\n',
        encoding="utf-8",
    )
    found = cx.parse_lizard_csv(str(out))
    assert [(f["file"], f["name"], f["score"]) for f in found] == [("lz/ok.rs", "ok", 0), ("lz/hard.rs", "Hard::run", 26)]
    assert [f["name"] for f in cx.report_only(found)] == ["Hard::run"]


def test_complexipy_and_gocognit_reports_become_functions(tmp_path):
    (tmp_path / "c.json").write_text(
        json.dumps([{"path": "src/a.py", "function_name": "K::hard", "line_start": 5, "complexity": 24}]), encoding="utf-8"
    )
    (tmp_path / "g.json").write_text(
        json.dumps([{"PkgName": "main", "FuncName": "(*T).Run", "Complexity": 21, "Pos": {"Filename": "./cmd/t.go", "Line": 9}}]),
        encoding="utf-8",
    )
    assert [(f["file"], f["name"], f["score"]) for f in cx.parse_complexipy(str(tmp_path / "c.json"))] == [
        ("src/a.py", "K::hard", 24)
    ]
    assert [(f["file"], f["name"], f["line"]) for f in cx.parse_gocognit(str(tmp_path / "g.json"))] == [
        ("cmd/t.go", "(*T).Run", 9)
    ]


def test_biome_diagnostics_name_the_function_or_the_variable_an_arrow_is_bound_to(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text(
        "export const arrow = (xs: number[]) => {\n}\nclass K { hard(xs: number[]) {\n} }\n", encoding="utf-8"
    )
    diag = "lint/complexity/noExcessiveCognitiveComplexity"
    report = {"diagnostics": [
        {"category": diag, "message": "Excessive complexity of 31 detected (max: 15).",
         "location": {"path": "src/a.ts", "start": {"line": 1, "column": 38}}},
        {"category": diag, "message": "Excessive complexity of 17 detected (max: 15).",
         "location": {"path": "src/a.ts", "start": {"line": 3, "column": 11}}},
    ]}  # fmt: skip
    (tmp_path / "b.json").write_text(json.dumps(report), encoding="utf-8")
    found = cx.parse_biome(str(tmp_path / "b.json"), str(tmp_path))
    assert [(f["name"], f["score"], f["line"]) for f in found] == [("arrow", 31, 1), ("hard", 17, 3)]


def fake_tool(monkeypatch, rc: int, stdout: str = "", stderr: str = "", on_path=("complexipy", "lizard", "gocognit", "biome")):
    """Every tool run exits `rc` and writes `stdout` and `stderr`; `on_path` are the commands `which` finds."""
    calls: list[list[str]] = []

    def run(cmd, *, cwd=None, stdout=None, stderr=None, **_):
        calls.append(cmd)
        out = cmd[cmd.index("--output") + 1] if "--output" in cmd else stdout
        if out:
            Path(out).write_text(stdout_text, encoding="utf-8")
        if stderr:
            Path(stderr).write_text(stderr_text, encoding="utf-8")
        return rc

    stdout_text, stderr_text = stdout, stderr
    # A local run: in CI (the suite's own job) biome_cmd takes only CIWF_BIOME_BIN.
    for name in ("CI", "GITHUB_ACTIONS", "CIWF_BIOME_BIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cx, "run", run)
    monkeypatch.setattr(cx.shutil, "which", lambda name: f"/bin/{name}" if name in on_path else None)
    return calls


def test_complexipy_exiting_1_on_a_file_it_cannot_parse_is_an_error_not_its_partial_output(tmp_path, monkeypatch):
    partial = json.dumps([{"path": "a.py", "function_name": "f", "line_start": 1, "complexity": 3}])
    fake_tool(monkeypatch, 1, partial, "error: failed to parse b.py")
    with pytest.raises(CiwfError, match="complexipy exited 1: error: failed to parse b.py"):
        cx.measure("complexipy", ["a.py", "b.py"], str(tmp_path), str(tmp_path / "w"), 15)


def test_lizard_exiting_non_zero_is_an_error(tmp_path, monkeypatch):
    fake_tool(monkeypatch, 1, "", "Traceback (most recent call last):")
    with pytest.raises(CiwfError, match="lizard exited 1: Traceback"):
        cx.measure("lizard", ["a.rs"], str(tmp_path), str(tmp_path / "w"), 15)


def test_a_failed_go_run_build_of_gocognit_is_an_error_not_zero_findings(tmp_path, monkeypatch):
    calls = fake_tool(monkeypatch, 1, "", "go: github.com/uudashr/gocognit@v1.3.0: dial tcp: lookup proxy.golang.org", on_path=())
    with pytest.raises(CiwfError, match="gocognit exited 1: go: github.com/uudashr/gocognit@v1.3.0: dial tcp"):
        cx.measure("gocognit", ["a.go"], str(tmp_path), str(tmp_path / "w"), 15)
    assert calls[0][:2] == ["go", "run"] and "-over" not in calls[0]


def test_gocognit_reports_every_scored_function_so_the_diff_rule_sees_a_rise(tmp_path, monkeypatch):
    report = [{"PkgName": "m", "FuncName": "low", "Complexity": 4, "Pos": {"Filename": "a.go", "Line": 3}}]
    fake_tool(monkeypatch, 0, json.dumps(report))
    assert [f["score"] for f in cx.measure("gocognit", ["a.go"], str(tmp_path), str(tmp_path / "w"), 15)] == [4]


def biome_report(*diagnostics: dict) -> str:
    return json.dumps({"diagnostics": list(diagnostics)})


def test_a_biome_parse_diagnostic_is_an_error_not_a_clean_file(tmp_path, monkeypatch):
    """Biome 2.6.11 exits 1 with a `parse` diagnostic, and no rule one, for a TS file it cannot parse."""
    fake_tool(monkeypatch, 1, biome_report({"category": "parse", "message": "expected `)`", "location": {"path": "bad.ts"}}))
    with pytest.raises(CiwfError, match="biome could not analyse 1 file\\(s\\): parse in bad.ts"):
        cx.measure("biome", ["bad.ts"], str(tmp_path), str(tmp_path / "w"), 15)


def test_biome_exiting_1_without_a_finding_is_an_error(tmp_path, monkeypatch):
    fake_tool(monkeypatch, 1, biome_report(), "Error: configuration resulted in errors")
    with pytest.raises(CiwfError, match="biome exited 1 with no finding: Error: configuration resulted in errors"):
        cx.measure("biome", ["a.ts"], str(tmp_path), str(tmp_path / "w"), 15)


def test_ci_never_runs_a_repository_biome(tmp_path, monkeypatch):
    """A fork's pull request controls node_modules/.bin; CI runs only the Biome actions/hygiene checked."""
    local = tmp_path / "node_modules" / ".bin" / "biome"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\n", encoding="utf-8")
    local.chmod(0o755)
    monkeypatch.setattr(cx.shutil, "which", lambda name: None)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert cx.biome_cmd(str(tmp_path)) == [str(local)]
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("CIWF_BIOME_BIN", raising=False)
    assert cx.biome_cmd(str(tmp_path)) is None
    with pytest.raises(CiwfError, match="no Biome in CIWF_BIOME_BIN, the install actions/hygiene checked"):
        cx.measure("biome", ["a.ts"], str(tmp_path), str(tmp_path / "w"), 15)
    monkeypatch.setenv("CIWF_BIOME_BIN", str(local))
    assert cx.biome_cmd(str(tmp_path)) == [str(local)]


def test_a_malformed_biome_config_is_an_error(tmp_path):
    (tmp_path / "biome.json").write_text('{"extends": true}', encoding="utf-8")
    with pytest.raises(CiwfError, match="Biome `extends` is a string or a list of strings"):
        cx.select_tools(str(tmp_path), ["js"])
    (tmp_path / "biome.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(CiwfError, match="Biome config does not parse"):
        cx.select_tools(str(tmp_path), ["js"])


# lizard 1.26.2 -Ecognitive --csv on the review's probe function, recorded: it reads `.ts` and writes no row, with
# exit 0, for the same source in `.mts` or `.cts` (lizard-mts-probe.sh).
LIZARD_TS_ROW = '44,25,287,3,44,"hard@1-44@{path}","{path}","hard","hard ( a , b , c )",1,44,56\n'


def recorded_lizard(calls: list[list[str]]):
    def run(cmd, *, cwd=None, stdout: str = "", stderr: str = "", **_):
        calls.append(cmd)
        rows = [LIZARD_TS_ROW.format(path=a) for a in cmd if a.endswith(".ts")]
        Path(stdout).write_text("".join(rows), encoding="utf-8")
        if stderr:
            Path(stderr).write_text("", encoding="utf-8")
        return 0

    return run


def test_lizard_measures_mts_and_cts_through_a_ts_copy_and_reports_the_original_path(tmp_path, monkeypatch):
    for name in ("web/a.ts", "web/b.mts", "web/c.cts"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("export function hard() {}\n", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(cx, "run", recorded_lizard(calls))
    monkeypatch.setattr(cx.shutil, "which", lambda name: f"/bin/{name}")
    found = cx.measure("lizard", ["web/a.ts", "web/b.mts", "web/c.cts"], str(tmp_path), str(tmp_path / "w"), 15)
    assert sorted((f["file"], f["name"], f["score"]) for f in found) == [
        ("web/a.ts", "hard", 56), ("web/b.mts", "hard", 56), ("web/c.cts", "hard", 56),
    ]  # fmt: skip
    assert not any(a.endswith((".mts", ".cts")) for a in calls[0])


@pytest.mark.skipif(shutil.which("lizard") is None, reason="lizard is not on PATH")
def test_real_lizard_scores_an_mts_file(tmp_path):
    body = ["export function hard(a: number, b: number, c: number): number {", "  let r = 0"]
    for i in range(8):
        body += [
            f"  if (a > {i}) {{",
            f"    if (b > {i}) {{",
            f"      if (c > {i}) {{ r += {i} }} else {{ r -= 1 }}",
            "    }",
            "  }",
        ]
    (tmp_path / "b.mts").write_text("\n".join([*body, "  return r", "}"]) + "\n", encoding="utf-8")
    (f,) = cx.measure("lizard", ["b.mts"], str(tmp_path), str(tmp_path / "w"), 15)
    assert (f["file"], f["score"]) == ("b.mts", 56)


def test_a_golangci_config_of_the_wrong_type_is_an_error_only_when_go_is_measured(tmp_path):
    """The review's probe: `{"linters":{"enable":true}}` raised TypeError even for Python-only complexity."""
    (tmp_path / ".golangci.json").write_text('{"linters":{"enable":true}}', encoding="utf-8")
    assert cx.select_tools(str(tmp_path), ["python"]) == {"python": "complexipy", "other": "lizard"}
    with pytest.raises(CiwfError, match="`linters.enable` is a list of strings"):
        cx.select_tools(str(tmp_path), ["python", "go"])


@pytest.mark.parametrize(
    "config",
    [
        '{"linter": []}',
        '{"linter": {"rules": {"complexity": []}}}',
        '{"linter": {"rules": {"complexity": {"noExcessiveCognitiveComplexity": 3}}}}',
        '{"linter": {"rules": {"complexity": {"noExcessiveCognitiveComplexity": {"level": 2}}}}}',
    ],
)
def test_a_biome_config_value_of_the_wrong_type_is_an_error(tmp_path, config):
    (tmp_path / "biome.json").write_text(config, encoding="utf-8")
    with pytest.raises(CiwfError, match="biome.json: "):
        cx.select_tools(str(tmp_path), ["js"])
    assert cx.select_tools(str(tmp_path), ["python"])["python"] == "complexipy"
