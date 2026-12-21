"""ciwf.changed_list (actions/changed-files): the union of the tool's changed and type-changed lists."""

import json

import pytest
from ciwf import changed_list
from ciwf.gha import CiwfError


def tool_output(directory, all_changed, type_changed):
    (directory / "all_changed_files.json").write_text(json.dumps(all_changed))
    (directory / "type_changed_files.json").write_text(json.dumps(type_changed))


def run_main(directory, monkeypatch, capsys) -> dict[str, str]:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("CIWF_OUTPUT_DIR", str(directory))
    assert changed_list.main() == 0
    return dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())


def test_a_type_changed_path_alone_is_listed(tmp_path, monkeypatch, capsys):
    tool_output(tmp_path, [], ["src/tool.py"])
    out = run_main(tmp_path, monkeypatch, capsys)
    assert json.loads(out["files"]) == ["src/tool.py"]
    assert out["any-changed"] == "true"
    assert out["count"] == "1"


def test_both_lists_merge_sorted_without_duplicates(tmp_path, monkeypatch, capsys):
    tool_output(tmp_path, ["src/b.py", "src/a.py"], ["src/c.py", "src/a.py"])
    out = run_main(tmp_path, monkeypatch, capsys)
    assert json.loads(out["files"]) == ["src/a.py", "src/b.py", "src/c.py"]
    assert out["count"] == "3"


def test_no_files_is_an_empty_list(tmp_path, monkeypatch, capsys):
    tool_output(tmp_path, [], [])
    assert run_main(tmp_path, monkeypatch, capsys) == {"files": "[]", "any-changed": "false", "count": "0"}


def test_names_are_kept_verbatim(tmp_path, monkeypatch, capsys):
    names = ["é.py", "report(1).py", 'a"b.py']
    tool_output(tmp_path, names, [])
    assert json.loads(run_main(tmp_path, monkeypatch, capsys)["files"]) == sorted(names)


def test_a_missing_list_fails(tmp_path, monkeypatch):
    (tmp_path / "all_changed_files.json").write_text("[]")
    monkeypatch.setenv("CIWF_OUTPUT_DIR", str(tmp_path))
    with pytest.raises(CiwfError, match="type_changed_files.json"):
        changed_list.main()


@pytest.mark.parametrize("text", ["{", '{"a": 1}', "[1]"])
def test_a_malformed_list_fails(tmp_path, monkeypatch, text):
    tool_output(tmp_path, [], [])
    (tmp_path / "all_changed_files.json").write_text(text)
    monkeypatch.setenv("CIWF_OUTPUT_DIR", str(tmp_path))
    with pytest.raises(CiwfError, match="all_changed_files.json"):
        changed_list.main()
