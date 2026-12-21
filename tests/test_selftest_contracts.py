"""scripts/selftest_contracts.py groups the contracts cases into the jobs of self-test-contracts.yml:
every case runs in exactly one group, and the workflow matrix lists every group."""

import re

import selftest_contracts as sc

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
