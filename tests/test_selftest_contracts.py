"""scripts/selftest_contracts.py run-group fails when self-test-contracts.yml's matrix would leave a case unrun."""

import pytest
import selftest_contracts as sc
import yaml


@pytest.fixture
def cases_pass(monkeypatch):
    monkeypatch.setattr(sc, "run_check", lambda case: [])


def test_the_workflow_matrix_runs_every_case(monkeypatch):
    visited: list[str] = []
    monkeypatch.setattr(sc, "run_check", lambda case: visited.append(case) or [])
    listed = yaml.safe_load(sc.WORKFLOW.read_text(encoding="utf-8"))["jobs"]["cases"]["strategy"]["matrix"]["group"]
    assert [sc.run_group(group) for group in listed] == [0] * len(listed)
    assert sorted(visited) == sc.all_cases()


@pytest.mark.parametrize("dropped", sc.GROUPS)
def test_a_group_missing_from_the_matrix_fails_every_other_group(cases_pass, monkeypatch, tmp_path, capsys, dropped):
    doc = yaml.safe_load(sc.WORKFLOW.read_text(encoding="utf-8"))
    listed = doc["jobs"]["cases"]["strategy"]["matrix"]["group"]
    listed.remove(dropped)
    workflow = tmp_path / sc.WORKFLOW.name
    workflow.write_text(yaml.safe_dump(doc), encoding="utf-8")
    monkeypatch.setattr(sc, "WORKFLOW", workflow)
    assert sc.run_group(listed[0]) == 1
    (unrun, *_) = [c for c in sc.all_cases() if sc.group_of(c) == dropped]
    assert unrun in capsys.readouterr().out
