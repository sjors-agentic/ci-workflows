import json

import pytest
from ciwf import languages, security


def cfg(tmp_path, **over) -> dict:
    base = {
        "root": ".",
        "languages": ["actions", "docker", "terraform", "k8s"],
        "excludes": [],
        "severity": "high",
        "scorecard": "off",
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
        ("scorecard", {"scorecard": "off"}, "scorecard: off"),
        (
            "scorecard",
            {"scorecard": "auto", "event": "schedule", "public": False},
            "auto: public repositories on schedule or workflow_dispatch only",
        ),
        (
            "scorecard",
            {"scorecard": "auto", "event": "pull_request"},
            "auto: public repositories on schedule or workflow_dispatch only",
        ),
    ],
)
def test_each_check_is_gated_by_its_switch_and_its_files(scanner, check, over, reason):
    r = getattr(scanner(**over), check)()
    assert (r["status"], r["reason"]) == ("skipped", reason)


def test_actionlint_with_no_workflows_is_empty(scanner):
    assert scanner().actionlint()["status"] == "empty"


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
