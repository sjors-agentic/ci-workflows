import json
import shutil
import subprocess
from pathlib import Path

import pytest
from ciwf import validate_config
from ciwf.gha import CiwfError


@pytest.mark.parametrize(
    ("pattern", "path", "want"),
    [
        ("**/action.{yml,yaml}", "action.yml", True),
        ("**/action.{yml,yaml}", "actions/setup/action.yaml", True),
        (".github/workflows/*.{yml,yaml}", ".github/workflows/ci.yaml", True),
        (".github/workflows/*.{yml,yaml}", ".github/workflows/sub/ci.yml", False),
        ("mise.*.toml", "mise.local.toml", True),
        ("mise.*.toml", "a/mise.local.toml", False),
    ],
)
def test_glob(pattern, path, want):
    assert bool(validate_config.glob_regex(pattern).match(path)) is want


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        ("/tmp/shared", True),
        ("~/target", True),
        ("$HOME/target", True),
        ("../target", True),
        ("${{ github.workspace }}/target", False),
        ("${{ github.workspace }}/../x", True),
        ("$GITHUB_WORKSPACE/target", False),
        ("target/ci", False),
        ("..cache", False),
        ("a/../../x", True),
        ("C:\\shared\\target", True),
        ("C:/shared", True),
        ("\\\\server\\share", True),
        ("%TEMP%\\t", True),
        ("..\\up", True),
        # POSIX reads `a\b` as one name, so two `..` leave; Windows reads two names, so they do not.
        ("a\\b/../..", True),
        ("a/b\\../..", False),
        ("a\\b\\..\\..", False),
        ("a\\b\\..\\..\\..", True),
        ("a\\..\\..", True),
        ("a/b/..", False),
        ("${{ github.workspace }}\\..\\x", True),
        ("", False),
    ],
)
def test_bad_target(value, bad):
    assert validate_config.bad_target(value) is bad


def test_env_maps_reach_workflow_job_step_and_action_levels():
    workflow = {"env": {"A": 1}, "jobs": {"j": {"env": {"B": 2}, "steps": [{"env": {"C": 3}}, {"run": "x"}]}}}
    action = {"runs": {"using": "composite", "steps": [{"env": {"D": 4}}]}}
    assert [list(m) for m in validate_config.env_maps(workflow)] == [["A"], ["B"], ["C"]]
    assert [list(m) for m in validate_config.env_maps(action)] == [["D"]]


def test_catalog_with_extra(tmp_path):
    (tmp_path / "cat").mkdir()
    (tmp_path / "cat" / "catalog.json").write_text(
        json.dumps({"entries": [{"files": ["a.yml"], "schema": "a.json", "resolve": ["b.json"]}]})
    )
    (tmp_path / "mine.json").write_text("{}")
    entries = validate_config.load_catalog(
        str(tmp_path / "cat" / "catalog.json"), '[{"glob": "x/*.toml", "schema": "mine.json"}]', str(tmp_path)
    )
    assert entries[0]["resolve"] == [str(tmp_path / "cat" / "b.json")]
    assert entries[1]["format"] == "toml" and entries[1]["schema"] == str(tmp_path / "mine.json")


@pytest.mark.parametrize("extra", ["{}", '[{"glob": "x"}]', '[{"glob": "x", "schema": "missing.json"}]', "nope"])
def test_bad_extra(tmp_path, extra):
    (tmp_path / "c.json").write_text('{"entries": []}')
    with pytest.raises(CiwfError):
        validate_config.load_catalog(str(tmp_path / "c.json"), extra, str(tmp_path))


def test_first_error_reads_sourcemeta_json():
    out = 'x.yml\n{"valid": false, "errors": [{"instanceLocation": "/bogus", "instancePosition": [2, 1, 2, 8], "error": "no"}]}'
    assert validate_config.first_error(out) == ("no at '/bogus'", 2)
    assert validate_config.first_error('{"error": "bad yaml", "line": 3}') == ("parse error: bad yaml", 3)


def test_schemastore_matches_root_relative_globs_and_annotates_workspace_paths(capsys):
    entries = [{"files": [".github/workflows/*.yml"], "exclude": [], "schema": "/s/wf.json", "resolve": [], "format": "yaml"}]
    calls = []

    def run(cmd, cwd):
        calls.append(cmd[-1])
        return 2, '{"errors": [{"instanceLocation": "", "instancePosition": [1], "error": "bad"}]}'

    paths = {"fx/.github/workflows/a.yml": ".github/workflows/a.yml", "fx/other.yml": "other.yml"}
    r = validate_config.run_schemastore(paths, entries, "/ws", run)
    assert calls == ["fx/.github/workflows/a.yml"] and r == {
        "status": "fail",
        "files": 1,
        "failed": ["fx/.github/workflows/a.yml"],
    }
    assert "::error file=fx/.github/workflows/a.yml,line=1::schema wf.json: bad" in capsys.readouterr().out


def test_verdict_ignores_off_and_empty_never_passes():
    assert validate_config.verdict({"a": {"status": "off"}, "b": {"status": "empty"}}) == "empty"
    assert validate_config.verdict({"a": {"status": "pass"}, "b": {"status": "fail"}}) == "fail"


def sourcemeta() -> bool:
    """Sourcemeta's CLI has a `version` command; the Python jsonschema CLI of the same name does not."""
    if shutil.which("jsonschema") is None:
        return False
    return subprocess.run(["jsonschema", "version"], check=False, capture_output=True).returncode == 0


@pytest.mark.skipif(not sourcemeta(), reason="needs Sourcemeta jsonschema")
def test_vendored_workflow_schema_reads_yaml_1_2(tmp_path):
    """`on:` stays a string key (YAML 1.2), so a workflow whose only trigger is `on: push` passes."""
    wf = tmp_path / "a.yml"
    wf.write_text("on: push\njobs:\n  a:\n    runs-on: x\n    steps: [{run: a}]\n")
    schema = str(validate_config.__file__).replace("scripts/ciwf/validate_config.py", "presets/schemas/github-workflow.json")
    assert validate_config.capture(["jsonschema", "validate", schema, str(wf)], str(tmp_path))[0] == 0


def test_default_excludes_match_at_the_root_too():
    excludes = validate_config.DEFAULT_EXCLUDE.split(",")
    for path in ("fixtures/a.yml", "x/fixtures/b.yml", "archive/c.yml", "web/node_modules/p/action.yml"):
        assert validate_config.matches(path, excludes), path
    assert not validate_config.matches("src/fixtures.yml", excludes)


def test_yamllint_failing_without_a_file_finding_is_an_error():
    r = validate_config.run_yamllint(["a.yml"], "missing.yml", "/ws", lambda cmd, cwd: (1, "FileNotFoundError: missing.yml"))
    assert r["status"] == "error"
    assert validate_config.verdict({"yamllint": r}) == "error"


def test_toml_as_json_parses_or_fails(tmp_path, capsys):
    good, bad = tmp_path / "a.toml", tmp_path / "b.toml"
    good.write_text('[package]\nname = "x"\n')
    bad.write_text("[package\n")
    out = validate_config.toml_as_json(str(good), str(tmp_path))
    assert out is not None and json.loads(Path(out).read_text()) == {"package": {"name": "x"}}
    assert validate_config.toml_as_json(str(bad), str(tmp_path)) is None
    assert "TOML parse error" in capsys.readouterr().out


def test_pyproject_goes_to_validate_pyproject(capsys):
    entries = [
        {
            "files": ["**/pyproject.toml"],
            "exclude": [],
            "schema": "",
            "resolve": [],
            "format": "tool",
            "tool": "validate-pyproject",
        }
    ]
    calls = []

    def run(cmd, cwd):
        calls.append(cmd[1:])
        return 1, "validate_pyproject.error_reporting.ValidationError: `project.dependencies` must be array"

    r = validate_config.run_schemastore({"x/pyproject.toml": "pyproject.toml"}, entries, "/ws", run)
    assert calls == [["-I", "-m", "validate_pyproject", "x/pyproject.toml"]] and r["failed"] == ["x/pyproject.toml"]
    assert "`project.dependencies` must be array" in capsys.readouterr().out


def test_validators_run_isolated_from_the_caller_workspace():
    calls = []

    def run(cmd, cwd):
        calls.append(cmd[1:3])
        return 0, ""

    validate_config.run_yamllint(["a.yml"], "cfg.yml", "/ws", run)
    entries = [
        {"files": ["pyproject.toml"], "exclude": [], "schema": "", "resolve": [], "format": "tool", "tool": "validate-pyproject"}
    ]
    validate_config.run_schemastore({"pyproject.toml": "pyproject.toml"}, entries, "/ws", run)
    assert calls == [["-I", "-m"], ["-I", "-m"]]
