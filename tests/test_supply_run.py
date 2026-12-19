import json
import tomllib
from pathlib import Path

import pytest
from ciwf import supply_run


def plan(**auditors) -> dict:
    return {
        "root": ".",
        "sarif": False,
        "goos": ["linux"],
        "auditors": {name: {"targets": targets} for name, targets in auditors.items()},
    }


def test_targets_whose_slugs_collide_keep_separate_reports(tmp_path, monkeypatch):
    def fake_run(cmd, **kw):
        with open(kw["stdout"], "w") as f:
            json.dump({"cwd": kw.get("cwd")}, f)
        return 0

    monkeypatch.setattr(supply_run, "run", fake_run)
    runner = supply_run.Runner(plan(govulncheck=["svc/api", "svc-api"]), str(tmp_path / "out"), str(tmp_path / "sarif"))
    records = runner.govulncheck()
    assert len({r["out"] for r in records}) == 2
    assert [json.loads(Path(r["out"]).read_text())["cwd"] for r in records] == ["svc/api", "svc-api"]


def test_valid_sarif_requires_version_and_runs(tmp_path):
    good, bad = tmp_path / "good.sarif", tmp_path / "bad.sarif"
    good.write_text(json.dumps({"version": "2.1.0", "runs": []}))
    bad.write_text("")
    assert supply_run.valid_sarif(str(good))
    assert not supply_run.valid_sarif(str(bad))


def test_cargo_deny_sarif_for_colliding_slugs_keeps_each_workspace(tmp_path, monkeypatch):
    def fake_run(cmd, **kw):
        target = cmd[cmd.index("--manifest-path") + 1].removesuffix("/Cargo.toml")
        if "sarif" in cmd:
            sarif = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "cargo-deny"}}, "results": [{"ruleId": target}]}]}
            with open(kw["stdout"], "w") as f:
                json.dump(sarif, f)
        else:
            Path(kw["stderr"]).write_text("")
        return 1

    workspaces = [{"target": t, "locked": True} for t in ("svc/api", "svc-api")]
    monkeypatch.setattr(supply_run, "cargo_workspaces", lambda targets, metadata, cwd: workspaces)
    monkeypatch.setattr(supply_run, "run", fake_run)
    monkeypatch.chdir(tmp_path)
    p = plan(**{"cargo-deny": ["svc/api/Cargo.toml", "svc-api/Cargo.toml"]}) | {"sarif": True}
    runner = supply_run.Runner(p, str(tmp_path / "out"), str(tmp_path / "sarif"))
    runner.cargo_deny()
    files = sorted((tmp_path / "sarif").glob("cargo-deny-*.sarif"))
    assert len(files) == 2
    rules = sorted(json.loads(f.read_text())["runs"][0]["results"][0]["ruleId"] for f in files)
    assert rules == ["svc-api", "svc/api"]


PYLOCK = """\
lock-version = "1.0"
created-by = "uv"

[[packages]]
name = "local-contracts"
directory = { path = "../contracts", editable = true }

[[packages]]
name = "jinja2"
version = "3.1.6"
wheels = [
    { url = "https://example.test/jinja2.whl", hashes = { sha256 = "aa" } },
]

[[packages]]
name = "from-git"

[packages.vcs]
type = "git"
url = "https://example.test/x.git"
commit-id = "abc"

[[packages]]
name = "markupsafe"
version = "3.0.4"

[[packages.wheels]]
url = "https://example.test/markupsafe.whl"
hashes = { sha256 = "bb" }

[[packages.wheels]]
url = "https://example.test/markupsafe2.whl"
hashes = { sha256 = "cc" }
"""


def test_drop_unversioned_packages_keeps_versioned_ones(tmp_path):
    lock = tmp_path / "pylock.toml"
    lock.write_text(PYLOCK)
    assert supply_run.drop_unversioned_packages(str(lock)) == (["local-contracts", "from-git"], 2)
    out = tomllib.loads(lock.read_text())
    assert [p["name"] for p in out["packages"]] == ["jinja2", "markupsafe"]
    assert out["lock-version"] == "1.0"
    assert "wheels" in out["packages"][0]
    assert len(out["packages"][1]["wheels"]) == 2


def test_drop_unversioned_packages_leaves_a_clean_lock_alone(tmp_path):
    lock = tmp_path / "pylock.toml"
    text = PYLOCK.split('[[packages]]\nname = "jinja2"')[0].split("[[packages]]")[0] + '[[packages]]\nname = "a"\nversion = "1"\n'
    lock.write_text(text)
    assert supply_run.drop_unversioned_packages(str(lock)) == ([], 1)
    assert lock.read_text() == text


def test_pip_audit_skips_local_package_with_a_notice(tmp_path, monkeypatch, capsys):
    (tmp_path / "pylock.toml").write_text(PYLOCK)
    calls = []

    def fake_run(args, **kw):
        calls.append(args)
        lock = Path(args[-1]) / "pylock.toml"
        assert [p["name"] for p in tomllib.loads(lock.read_text())["packages"]] == ["jinja2", "markupsafe"]
        return 0

    monkeypatch.setattr(supply_run, "run", fake_run)
    runner = supply_run.Runner(
        plan(**{"pip-audit": [{"kind": "pylock", "path": str(tmp_path / "pylock.toml")}]}), str(tmp_path / "out"), ""
    )
    (rec,) = runner.pip_audit()
    assert rec["rc"] == 0 and len(calls) == 1
    out = capsys.readouterr().out
    assert "pip-audit skips local package local-contracts (no version); osv-scanner still reads the lock" in out
    assert "pip-audit skips local package from-git (no version)" in out
    assert tomllib.loads((tmp_path / "pylock.toml").read_text())["packages"][0]["name"] == "local-contracts"


def test_pip_audit_failure_still_reports_its_exit_code(tmp_path, monkeypatch):
    (tmp_path / "pylock.toml").write_text(PYLOCK)
    monkeypatch.setattr(supply_run, "run", lambda args, **kw: 2)
    runner = supply_run.Runner(
        plan(**{"pip-audit": [{"kind": "pylock", "path": str(tmp_path / "pylock.toml")}]}), str(tmp_path / "out"), ""
    )
    (rec,) = runner.pip_audit()
    assert rec["rc"] == 2


INDENTED = """\
lock-version = "1.0"

  [[packages]]
  name = "local-contracts"
  directory = { path = "../contracts" }

[tool.uv]
note = "kept"

  [[packages]]
  name = "jinja2"
  version = "3.1.6"

[["packages"]]
name = ""
directory = { path = "../nameless" }

[packages . vcs-less]
x = 1
"""

SPLIT = """\
[[packages]]
name = "local-contracts"
directory = { path = "../contracts" }

[ packages . directory-extra ]
note = "belongs to local-contracts"

[tool.uv]
note = "kept"

[[packages]]
name = "jinja2"
version = "3.1.6"
"""


def test_drop_unversioned_packages_handles_indented_headers_and_keeps_tool_tables(tmp_path):
    lock = tmp_path / "pylock.toml"
    lock.write_text(SPLIT)
    assert supply_run.drop_unversioned_packages(str(lock)) == (["local-contracts"], 1)
    out = tomllib.loads(lock.read_text())
    assert [p["name"] for p in out["packages"]] == ["jinja2"]
    assert out["tool"]["uv"]["note"] == "kept"


def test_drop_unversioned_packages_keeps_nameless_entries_for_pip_audit(tmp_path):
    lock = tmp_path / "pylock.toml"
    lock.write_text(INDENTED.split("[packages . vcs-less]")[0])
    assert supply_run.drop_unversioned_packages(str(lock)) == (["local-contracts"], 2)
    out = tomllib.loads(lock.read_text())
    assert [p["name"] for p in out["packages"]] == ["jinja2", ""]
    assert out["tool"]["uv"]["note"] == "kept"


def test_a_source_key_set_to_false_is_not_a_source(tmp_path):
    lock = tmp_path / "pylock.toml"
    lock.write_text('[[packages]]\nname = "a"\ndirectory = false\n')
    assert supply_run.drop_unversioned_packages(str(lock)) == ([], 1)


def test_an_unfilterable_lock_is_a_record_error_and_later_targets_still_run(tmp_path, monkeypatch):
    (tmp_path / "bad.toml").write_text("[[packages]]\nname = \n")
    (tmp_path / "pylock.toml").write_text(PYLOCK)
    monkeypatch.setattr(supply_run, "run", lambda args, **kw: 0)
    targets = [{"kind": "pylock", "path": str(tmp_path / n)} for n in ("bad.toml", "pylock.toml")]
    runner = supply_run.Runner(plan(**{"pip-audit": targets}), str(tmp_path / "out"), "")
    bad, good = runner.pip_audit()
    assert "cannot filter" in bad["error"] and good["rc"] == 0


def test_pip_audit_with_only_local_packages_writes_an_empty_report(tmp_path, monkeypatch):
    (tmp_path / "pylock.toml").write_text(PYLOCK.split('[[packages]]\nname = "jinja2"')[0])
    monkeypatch.setattr(supply_run, "run", lambda args, **kw: pytest.fail("pip-audit must not run on an empty lock"))
    runner = supply_run.Runner(
        plan(**{"pip-audit": [{"kind": "pylock", "path": str(tmp_path / "pylock.toml")}]}), str(tmp_path / "out"), ""
    )
    (rec,) = runner.pip_audit()
    assert rec["rc"] == 0 and json.loads(Path(rec["out"]).read_text())["dependencies"] == []
