import json

import pytest
from ciwf import languages, security


def cfg(tmp_path, **over) -> dict:
    base = {
        "root": ".",
        "languages": ["actions", "docker", "terraform", "k8s"],
        "excludes": [],
        "severity": "high",
        "scorecard": False,
        "actionlint": True,
        "pins": True,
        "trivy": True,
        "checkov": True,
        "enforce": True,
        "sarif": False,
        "sarif_dir": str(tmp_path / "sarif"),
        "event": "pull_request",
        "public": True,
        "repository": "o/r",
    }
    base.update(over)
    return base


@pytest.fixture
def scanner(tmp_path, monkeypatch):
    monkeypatch.setattr(languages, "list_files", lambda root, excludes: [])

    def make(**over):
        return security.Security(cfg(tmp_path, **over), str(tmp_path / "out"))

    return make


@pytest.mark.parametrize(
    ("check", "over", "reason"),
    [
        ("actionlint", {"actionlint": False}, "actionlint: false"),
        ("actionlint", {"languages": ["docker"]}, "actions not selected"),
        ("pins", {"pins": False}, "pins: false"),
        ("pins", {"languages": ["terraform"]}, "actions and docker not selected"),
        ("trivy", {"trivy": False}, "trivy: false"),
        ("trivy", {"languages": ["actions", "terraform"]}, "docker and k8s not selected"),
        ("checkov", {"checkov": False}, "checkov: false"),
        ("checkov", {"languages": ["actions", "docker", "k8s"]}, "terraform not selected"),
        ("scorecard", {"scorecard": False, "event": "schedule"}, "scorecard: false"),
        ("scorecard", {"scorecard": True, "event": "schedule", "public": False}, "scorecard runs on public repositories only"),
        ("scorecard", {"scorecard": True, "event": "pull_request"}, "scorecard runs on schedule and workflow_dispatch only"),
        ("scorecard", {"scorecard": True, "event": "push"}, "scorecard runs on schedule and workflow_dispatch only"),
    ],
)
def test_each_check_is_gated_by_its_switch_and_its_files(scanner, check, over, reason):
    r = getattr(scanner(**over), check)()
    assert (r["status"], r["reason"]) == ("skipped", reason)


def test_actionlint_with_no_workflows_is_empty(scanner):
    assert scanner().actionlint()["status"] == "empty"


def test_actionlint_reads_workflows_but_not_action_metadata(tmp_path, monkeypatch):
    files = [".github/workflows/ci.yml", "actions/setup/action.yml", "action.yaml", "sub/.github/workflows/x.yaml"]
    monkeypatch.setattr(languages, "list_files", lambda root, excludes: files)
    sec = security.Security(cfg(tmp_path), str(tmp_path / "out"))
    assert sec.workflows == [".github/workflows/ci.yml", "sub/.github/workflows/x.yaml"]


def test_actionlint_sarif_is_valid_sarif_with_one_result_per_error():
    errors = [{"kind": "expression", "message": "bad", "filepath": "w.yml", "line": 3, "column": 7}]
    sarif = security.actionlint_sarif(errors)
    assert sarif["version"] == "2.1.0"
    [run] = sarif["runs"]
    assert run["tool"]["driver"]["name"] == "actionlint"
    [res] = run["results"]
    assert res["ruleId"] == "expression"
    assert res["locations"][0]["physicalLocation"]["region"] == {"startLine": 3, "startColumn": 7}
    assert security.actionlint_sarif([])["runs"][0]["results"] == []


def test_checkov_failure_exit_without_a_report_is_an_error(scanner, monkeypatch):
    monkeypatch.setattr(security, "run", lambda cmd, **kw: (open(kw["stdout"], "w").close(), 1)[1])
    r = scanner().checkov()
    assert (r["status"], r["reason"]) == ("error", "checkov exited 1 but reported no failed checks")


def test_scorecard_token_reaches_only_the_scorecard_process(scanner, monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw.get("env")
        with open(kw["stdout"], "w") as f:
            json.dump({"score": 7.5, "checks": [{"name": "Pinned-Dependencies", "score": 3}]}, f)
        return 0

    monkeypatch.setattr(security, "run", fake_run)
    sec = scanner(scorecard=True, event="schedule", scorecard_token="tok")
    r = sec.scorecard()
    assert (r["status"], r["ids"], r["report_only"]) == ("ran", ["Pinned-Dependencies"], True)
    assert seen["env"]["GITHUB_AUTH_TOKEN"] == "tok"


@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: [r, {"check_type": "kubernetes", "results": {"failed_checks": []}}]])
def test_parse_checkov_reads_failed_checks_from_one_or_many_reports(tmp_path, wrap):
    report = {
        "check_type": "terraform",
        "results": {"failed_checks": [{"check_id": "CKV_AWS_24", "file_path": "/infra/main.tf", "file_line_range": [2, 12]}]},
    }
    p = tmp_path / "checkov.json"
    p.write_text(json.dumps(wrap(report)))
    assert security.parse_checkov(str(p)) == [("infra/main.tf", 2, "CKV_AWS_24")]


def test_parse_checkov_treats_empty_output_as_no_findings(tmp_path):
    p = tmp_path / "checkov.json"
    p.write_text("")
    assert security.parse_checkov(str(p)) == []


def test_parse_trivy_keeps_only_failures(tmp_path):
    p = tmp_path / "trivy.json"
    p.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "Dockerfile",
                        "Misconfigurations": [{"ID": "DS-0002", "Status": "FAIL"}, {"ID": "DS-0001", "Status": "PASS"}],
                    }
                ]
            }
        )
    )
    assert security.parse_trivy(str(p)) == [("Dockerfile", "DS-0002")]


def test_checkov_drops_findings_under_exclude_paths(scanner, monkeypatch):
    report = {
        "check_type": "terraform",
        "results": {
            "failed_checks": [
                {"check_id": "CKV_AWS_24", "file_path": "/fixtures/open/main.tf", "file_line_range": [1, 9]},
                {"check_id": "CKV_AWS_24", "file_path": "/infra/main.tf", "file_line_range": [3, 9]},
            ]
        },
    }

    def fake_run(cmd, **kw):
        with open(kw["stdout"], "w") as f:
            json.dump(report, f)
        return 1

    monkeypatch.setattr(security, "run", fake_run)
    r = scanner(excludes=["fixtures/**"]).checkov()
    assert (r["status"], r["count"]) == ("ran", 1)


def test_checkov_sarif_under_a_subdirectory_root_drops_excluded_results(scanner, monkeypatch, tmp_path):
    # checkov reports JSON paths relative to -d, and SARIF URIs relative to the working directory.
    report = {
        "check_type": "terraform",
        "results": {
            "failed_checks": [
                {"check_id": "CKV_AWS_24", "file_path": "/fixtures/main.tf", "file_line_range": [1, 9]},
                {"check_id": "CKV_AWS_24", "file_path": "/main.tf", "file_line_range": [3, 9]},
            ]
        },
    }
    sarif_results = [
        {"ruleId": "CKV_AWS_24", "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}]}
        for uri in ("infra/fixtures/main.tf", "infra/main.tf")
    ]

    def fake_run(cmd, **kw):
        if "sarif" in cmd:
            out_dir = cmd[cmd.index("--output-file-path") + 1]
            (tmp_path / out_dir).mkdir(parents=True, exist_ok=True)
            sarif = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "Checkov"}}, "results": sarif_results}]}
            (tmp_path / out_dir / "results_sarif.sarif").write_text(json.dumps(sarif))
            return 1
        with open(kw["stdout"], "w") as f:
            json.dump(report, f)
        return 1

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(security, "run", fake_run)
    (tmp_path / "sarif").mkdir()
    r = scanner(root="infra", sarif=True, excludes=["infra/fixtures/**"]).checkov()
    assert (r["status"], r["count"]) == ("ran", 1)
    uploaded = json.loads((tmp_path / "sarif" / "checkov-infra.sarif").read_text())
    uris = [res["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for res in uploaded["runs"][0]["results"]]
    assert uris == ["infra/main.tf"]
