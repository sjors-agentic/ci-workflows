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


def osv_runner(tmp_path, **extra):
    p = plan() | {"ignore_file": "", "excludes": [], "osv_call_analysis": True, "go_call_analysis": True} | extra
    return supply_run.Runner(p, str(tmp_path / "out"), str(tmp_path / "sarif"))


def fake_osv(monkeypatch, codes, have_go=True):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return codes[len(calls) - 1]

    monkeypatch.setattr(supply_run, "run", fake_run)
    monkeypatch.setattr(supply_run.shutil, "which", lambda n: f"/bin/{n}" if have_go or n != "go" else None)
    return calls


@pytest.mark.parametrize(
    ("rc", "retry"), [(0, False), (1, False), (2, False), (128, False), (130, False), (-9, False), (-11, False), (127, True)]
)
def test_osv_tool_error_is_only_the_general_error_127(rc, retry):
    assert supply_run.osv_tool_error(rc) is retry


@pytest.mark.parametrize("rc", [0, 1, 2, 128, 130, -9])
def test_osv_scanner_is_not_retried_except_on_127(tmp_path, monkeypatch, rc):
    calls = fake_osv(monkeypatch, [rc])
    [rec] = osv_runner(tmp_path).osv_scanner()
    assert len(calls) == 1 and supply_run.NO_GO_CALL_ANALYSIS not in calls[0]
    assert rec["rc"] == rc and "first_rc" not in rec


def test_osv_scanner_tool_error_retries_once_without_go_call_analysis(tmp_path, monkeypatch, capsys):
    calls = fake_osv(monkeypatch, [127, 0])
    [rec] = osv_runner(tmp_path).osv_scanner()
    assert len(calls) == 2
    assert supply_run.NO_GO_CALL_ANALYSIS not in calls[0] and supply_run.NO_GO_CALL_ANALYSIS in calls[1]
    assert rec["rc"] == 0 and rec["first_rc"] == 127  # the verdict judges the re-run
    out = capsys.readouterr().out
    assert "::warning::osv-scanner exited 127; Go call analysis may have failed to load a package" in out
    assert "re-running with --no-call-analysis=go" in out


def test_osv_scanner_retry_that_finds_advisories_keeps_exit_1(tmp_path, monkeypatch):
    fake_osv(monkeypatch, [127, 1])
    assert osv_runner(tmp_path).osv_scanner()[0]["rc"] == 1


def test_osv_scanner_retry_that_fails_again_is_a_tool_error_for_the_verdict(tmp_path, monkeypatch):
    calls = fake_osv(monkeypatch, [127, 127])
    assert osv_runner(tmp_path).osv_scanner()[0]["rc"] == 127
    assert len(calls) == 2


@pytest.mark.parametrize(("have_go", "enabled"), [(False, True), (True, False)])
def test_osv_scanner_skips_call_analysis_up_front_and_does_not_retry(tmp_path, monkeypatch, have_go, enabled):
    calls = fake_osv(monkeypatch, [127], have_go=have_go)
    [rec] = osv_runner(tmp_path, osv_call_analysis=enabled).osv_scanner()
    assert len(calls) == 1 and supply_run.NO_GO_CALL_ANALYSIS in calls[0]
    assert rec["rc"] == 127 and "first_rc" not in rec


def test_osv_scanner_sarif_comes_from_the_retry_arguments(tmp_path, monkeypatch):
    calls = fake_osv(monkeypatch, [127, 1, 1])
    osv_runner(tmp_path, sarif=True).osv_scanner()
    assert len(calls) == 3 and "sarif" in calls[2] and supply_run.NO_GO_CALL_ANALYSIS in calls[2]


def test_osv_scanner_is_not_retried_when_the_plan_has_no_go_call_analysis(tmp_path, monkeypatch):
    calls = fake_osv(monkeypatch, [127])
    [rec] = osv_runner(tmp_path, go_call_analysis=False).osv_scanner()
    assert len(calls) == 1 and rec["rc"] == 127 and "first_rc" not in rec
