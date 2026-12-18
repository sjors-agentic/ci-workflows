import json
from pathlib import Path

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
