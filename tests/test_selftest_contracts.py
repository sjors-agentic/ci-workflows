"""scripts/selftest_contracts.py groups the contracts cases into the jobs of self-test-contracts.yml:
every case runs in exactly one group, and the workflow matrix lists every group."""

import re

import pytest
import selftest_contracts as sc
from ciwf.gha import CiwfError

WORKFLOW = sc.REPO / ".github" / "workflows" / "self-test-contracts.yml"


def test_every_case_lands_in_one_listed_group():
    assert sc.all_cases()
    assert {sc.group_of(c) for c in sc.all_cases()} == set(sc.GROUPS)


def test_the_workflow_matrix_lists_every_group():
    match = re.search(r"^\s+group: \[([^\]]+)\]$", WORKFLOW.read_text(encoding="utf-8"), re.MULTILINE)
    assert match
    assert [g.strip() for g in match.group(1).split(",")] == list(sc.GROUPS)


def test_step_env_resolves_inputs_over_defaults():
    env = {"A": "${{ inputs.kinds }}", "B": "${{ inputs.required }}", "C": "static", "D": "${{ github.action_path }}"}
    got = sc.step_env(env, {"kinds": "auto", "required": "[]"}, {"kinds": '["cel"]'})
    assert got == {"A": '["cel"]', "B": "[]", "C": "static", "D": str(sc.ACTION.parent)}


def test_read_outputs_parses_lines_and_blocks(tmp_path):
    path = tmp_path / "out"
    path.write_text('verdict=pass\nresults<<CIWF_EOF\n{"a":\n1}\nCIWF_EOF\nproblems=[]\n', encoding="utf-8")
    assert sc.read_outputs(path) == {"verdict": "pass", "results": '{"a":\n1}', "problems": "[]"}


@pytest.mark.parametrize(
    "text",
    ["results<<CIWF_EOF\n{}\n", "verdict pass\n"],
    ids=["unterminated-block", "line-without-separator"],
)
def test_read_outputs_rejects_malformed_records(tmp_path, text):
    path = tmp_path / "out"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        sc.read_outputs(path)


@pytest.mark.parametrize("error", [ValueError("setup failed"), CiwfError("setup failed")], ids=["ValueError", "CiwfError"])
def test_a_broken_case_does_not_stop_the_group(monkeypatch, capsys, error):
    monkeypatch.setattr(sc, "all_cases", lambda: ["jsonrpc-a", "jsonrpc-b", "jsonrpc-c", "cel-x"])
    monkeypatch.setattr(sc, "load", lambda case: {"description": case})
    ran = []

    def fake_run_check(case):
        ran.append(case)
        if case == "jsonrpc-a":
            raise error
        return ["verdict fail, expected pass"] if case == "jsonrpc-b" else []

    monkeypatch.setattr(sc, "run_check", fake_run_check)
    assert sc.run_group("jsonrpc") == 1
    assert ran == ["jsonrpc-a", "jsonrpc-b", "jsonrpc-c"]
    out = capsys.readouterr().out
    assert f"jsonrpc-a: {type(error).__name__}: setup failed" in out
    assert "failed in group jsonrpc: jsonrpc-a, jsonrpc-b" in out
