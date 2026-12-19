import json
import shutil
import tomllib
from pathlib import Path

import pytest
from ciwf import stamp
from ciwf.gha import CiwfError

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "stamp" / "repo"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    dest = tmp_path / "repo"
    shutil.copytree(FIXTURE, dest)
    return dest


def run(repo: Path, version="1.2.3-rc.4", **kw) -> stamp.Stamper:
    s = stamp.Stamper(repo, version, stamp.pep440(version), kw.get("pep_mode", "auto"))
    s.auto()
    return s


@pytest.mark.parametrize(
    ("version", "want"),
    [("1.2.3", "1.2.3"), ("1.2.3-rc.4", "1.2.3rc4"), ("0.0.0-rc.0", "0.0.0rc0"), ("10.20.30-rc.11", "10.20.30rc11")],
)
def test_pep440_form(version, want):
    assert stamp.pep440(version) == want


@pytest.mark.parametrize(("version", "want"), [("1.2.3", "latest"), ("1.2.3-rc.4", "next")])
def test_npm_dist_tag(version, want):
    assert stamp.npm_dist_tag(version) == want


@pytest.mark.parametrize(
    "bad", ["1.2", "v1.2.3", "1.2.3-beta.1", "1.2.3-rc.01", "01.2.3", "1.2.3-rc", "1.2.3+build", "1.2.3-rc.1.2", "", "1.2.3 "]
)
def test_version_refused_with_the_fix(bad):
    with pytest.raises(CiwfError, match="X.Y.Z or X.Y.Z-rc.N"):
        stamp.parse_version(bad)


def test_cargo_workspace_version_keeps_comments_and_layout(repo):
    run(repo)
    text = (repo / "Cargo.toml").read_text()
    assert 'version = "1.2.3-rc.4"  # the release version\n' in text
    assert text.startswith("# Workspace root: formatting and comments here must survive a stamp.\n[workspace]")
    assert tomllib.loads(text)["workspace"]["package"]["version"] == "1.2.3-rc.4"


def test_literal_member_version_is_stamped(repo):
    run(repo)
    assert tomllib.loads((repo / "crates/core/Cargo.toml").read_text())["package"]["version"] == "1.2.3-rc.4"


def test_inherited_member_manifest_is_not_touched(repo):
    before = (repo / "crates/cli/Cargo.toml").read_text()
    run(repo)
    assert (repo / "crates/cli/Cargo.toml").read_text() == before


def test_cargo_lock_stamps_local_members_only_and_keeps_the_registry_crate(repo):
    run(repo)
    pkgs = {p["name"]: p["version"] for p in tomllib.loads((repo / "Cargo.lock").read_text())["package"]}
    assert pkgs == {
        "demo-cli": "1.2.3-rc.4",
        "demo-core": "1.2.3-rc.4",
        "demo-inherit": "1.2.3-rc.4",
        "serde": "0.1.0",
    }


def test_cargo_lock_registry_crate_of_the_same_name_is_left_alone():
    text = '[[package]]\nname = "x"\nversion = "1.0.0"\nsource = "registry+u"\n\n[[package]]\nname = "x"\nversion = "0.1.0"\n'
    out, count = stamp.lock_versions(text, {"x"}, "2.0.0")
    assert count == 1
    assert (
        out == '[[package]]\nname = "x"\nversion = "1.0.0"\nsource = "registry+u"\n\n[[package]]\nname = "x"\nversion = "2.0.0"\n'
    )


def test_single_package_root_manifest(tmp_path):
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "solo"\nversion = "0.1.0"\n')
    (tmp_path / "Cargo.lock").write_text('[[package]]\nname = "solo"\nversion = "0.1.0"\n')
    s = run(tmp_path, "2.0.0")
    assert s.changed == ["Cargo.toml", "Cargo.lock"]
    assert 'version = "2.0.0"' in (tmp_path / "Cargo.lock").read_text()


def test_pyproject_gets_the_pep440_form_and_only_the_project_table(repo):
    run(repo)
    text = (repo / "pyproject.toml").read_text()
    assert 'version = "1.2.3rc4"\n' in text
    assert 'dependencies = ["pyyaml>=6"]  # not a version line' in text
    assert tomllib.loads(text)["tool"]["other"]["version"] == "9.9.9"


def test_pep440_off_writes_the_semver_string(repo):
    run(repo, pep_mode="off")
    assert tomllib.loads((repo / "pyproject.toml").read_text())["project"]["version"] == "1.2.3-rc.4"


def test_dynamic_version_in_pyproject_is_left_alone(tmp_path):
    text = '[project]\nname = "d"\ndynamic = ["version"]\n'
    (tmp_path / "pyproject.toml").write_text(text)
    run(tmp_path)
    assert (tmp_path / "pyproject.toml").read_text() == text


def test_package_json_keeps_indentation(repo):
    run(repo)
    assert (repo / "package.json").read_text() == (
        '{\n  "name": "demo",\n  "version": "1.2.3-rc.4",\n  "dependencies": {"left-pad": "1.0.0"}\n}\n'
    )


def test_tauri_conf_in_src_tauri_keeps_tabs(repo):
    run(repo)
    assert (repo / "src-tauri/tauri.conf.json").read_text() == '{\n\t"productName": "demo",\n\t"version": "1.2.3-rc.4"\n}\n'


def test_tauri_v1_conf_stamps_package_version(tmp_path):
    (tmp_path / "tauri.conf.json").write_text('{"package": {"version": "0.1.0"}}')
    run(tmp_path)
    assert json_load(tmp_path / "tauri.conf.json") == {"package": {"version": "1.2.3-rc.4"}}


def json_load(p: Path):
    return json.loads(p.read_text())


def test_auto_reports_each_file_once(repo):
    s = run(repo)
    assert s.changed == [
        "Cargo.toml",
        "crates/core/Cargo.toml",
        "Cargo.lock",
        "pyproject.toml",
        "package.json",
        "src-tauri/tauri.conf.json",
    ]


def test_stamping_twice_changes_nothing_the_second_time(repo):
    run(repo)
    assert run(repo).changed == []


@pytest.mark.parametrize(
    ("path", "want"),
    [
        ("$.a.b", [("key", "a"), ("key", "b")]),
        ("$['a-b'].c", [("key", "a-b"), ("key", "c")]),
        ("$.a[0]", [("key", "a"), ("idx", 0)]),
        ("$.package[?(@.name=='x')].version", [("key", "package"), ("filter", ["name"], "x"), ("key", "version")]),
        ('$.p[?(@.meta.id=="y")]', [("key", "p"), ("filter", ["meta", "id"], "y")]),
    ],
)
def test_parse_path(path, want):
    assert stamp.parse_path(path) == want


@pytest.mark.parametrize("bad", ["a.b", "$..a", "$.a[?(@.n>1)]", "$.a[1:2]"])
def test_parse_path_refuses_unsupported_syntax(bad):
    with pytest.raises(CiwfError):
        stamp.parse_path(bad)


def test_extra_json_filter_edits_only_the_matching_item(repo):
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    assert s.apply("other/manifest.json", stamp.parse_path("$.items[?(@.name=='x')].v"), required=True) == 1
    assert (repo / "other/manifest.json").read_text() == (
        '{"items": [{"name": "a", "v": "1"}, {"name": "x", "v": "3.0.0"}], "list": ["old"]}\n'
    )


def test_extra_json_array_index(repo):
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    s.apply("other/manifest.json", stamp.parse_path("$.list[0]"), required=True)
    assert json_load(repo / "other/manifest.json")["list"] == ["3.0.0"]


def test_extra_toml_filter_keeps_the_literal_quote_style(repo):
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    s.apply("other/pkgs.toml", stamp.parse_path("$.package[?(@.name=='x')].version"), required=True)
    assert (repo / "other/pkgs.toml").read_text().endswith("name = \"x\"\nversion = '3.0.0'\n")
    assert 'name = "a"\nversion = "1"' in (repo / "other/pkgs.toml").read_text()


def test_extra_yaml_quoted_value_keeps_quotes_and_comment(repo):
    pytest.importorskip("yaml")
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    s.apply("other/info.yaml", stamp.parse_path("$.app.version"), required=True)
    assert '  version: "3.0.0"  # quoted\n' in (repo / "other/info.yaml").read_text()


def test_extra_yaml_plain_number_like_value_becomes_a_quoted_string(repo):
    pytest.importorskip("yaml")
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    s.apply("other/info.yaml", stamp.parse_path("$.plain.version"), required=True)
    assert "  version: 3.0.0\n" in (repo / "other/info.yaml").read_text()


def test_extra_entry_that_matches_nothing_names_the_fix(repo):
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    with pytest.raises(CiwfError, match="matched nothing"):
        s.apply("other/manifest.json", stamp.parse_path("$.nope"), required=True)


def test_extra_file_missing_is_an_error(repo):
    s = stamp.Stamper(repo, "3.0.0", "3.0.0")
    with pytest.raises(CiwfError, match="does not exist"):
        s.apply("missing.json", stamp.parse_path("$.a"), required=True)


def test_extra_array_member_in_toml_cannot_be_edited_in_place(tmp_path):
    with pytest.raises(CiwfError, match="cannot edit in place"):
        stamp.edit_values('a = ["x"]\n', "toml", stamp.parse_path("$.a[0]"), "1.0.0")


def test_parse_extra_skips_blank_and_comment_lines():
    text = "\n# note\npackage.json:$.version\n  a/b.toml:$.x.y \n"
    assert stamp.parse_extra(text) == [("package.json", "$.version"), ("a/b.toml", "$.x.y")]


def test_parse_extra_entry_without_a_path_is_refused():
    with pytest.raises(CiwfError, match="<file>:<jsonpath>"):
        stamp.parse_extra("package.json")


def test_toml_tree_handles_multiline_values_before_the_target():
    text = 'desc = """\n[fake]\nversion = "no"\n"""\nlist = [\n  "a", # c\n  "b",\n]\n[p]\nversion = "0.1.0"\n'
    out, count = stamp.edit_values(text, "toml", stamp.parse_path("$.p.version"), "1.0.0")
    assert count == 1
    assert out == text.replace('version = "0.1.0"', 'version = "1.0.0"')


def test_stamp_command_receives_both_versions(repo, monkeypatch, capsys):
    monkeypatch.setenv("CIWF_VERSION", "1.2.3-rc.4")
    monkeypatch.setenv("CIWF_WORKDIR", str(repo))
    monkeypatch.setenv("CIWF_STAMP_COMMAND", 'echo "$CIWF_VERSION $CIWF_PEP440" > got.txt')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert stamp.stamp() == 0
    assert (repo / "got.txt").read_text() == "1.2.3-rc.4 1.2.3rc4\n"
    assert (repo / "Cargo.toml").read_text().count("0.1.0") == 1  # built-in writers did not run
    assert '"npm-dist-tag": ' not in capsys.readouterr().out  # outputs are key=value lines


def test_stamp_outputs(repo, monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("CIWF_VERSION", "1.2.3")
    monkeypatch.setenv("CIWF_WORKDIR", str(repo))
    monkeypatch.setenv("CIWF_FILES", "none")
    monkeypatch.setenv("CIWF_EXTRA", "package.json:$.version")
    assert stamp.stamp() == 0
    assert out.read_text().splitlines() == ["version=1.2.3", "pep440=1.2.3", "npm-dist-tag=latest", 'files=["package.json"]']


def test_stamp_refuses_a_bad_version_before_touching_anything(repo, monkeypatch):
    monkeypatch.setenv("CIWF_VERSION", "1.2")
    monkeypatch.setenv("CIWF_WORKDIR", str(repo))
    before = (repo / "Cargo.toml").read_text()
    with pytest.raises(CiwfError):
        stamp.stamp()
    assert (repo / "Cargo.toml").read_text() == before
