"""The complexity check's tool choice, parsers and rules (scripts/ciwf/complexity.py).

The tools run in fixtures/hygiene through self-test-hygiene.yml; the diff and baseline rules against a real git base
are in tests/test_hygiene.py.
"""

import json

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
        {"category": "lint/suspicious/noDebugger", "message": "x", "location": {"path": "src/a.ts"}},
    ]}  # fmt: skip
    (tmp_path / "b.json").write_text(json.dumps(report), encoding="utf-8")
    found = cx.parse_biome(str(tmp_path / "b.json"), str(tmp_path))
    assert [(f["name"], f["score"], f["line"]) for f in found] == [("arrow", 31, 1), ("hard", 17, 3)]


def test_a_tool_that_exits_badly_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(cx, "run", lambda cmd, **_: 2)
    monkeypatch.setattr(cx.shutil, "which", lambda name: f"/bin/{name}")
    with pytest.raises(CiwfError, match="lizard exited 2"):
        cx.measure("lizard", ["a.rs"], str(tmp_path), str(tmp_path / "w"), 15)
