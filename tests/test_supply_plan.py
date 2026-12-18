import datetime

import pytest
from ciwf import supply_plan
from ciwf.gha import CiwfError

NOW = datetime.datetime(2026, 12, 18, tzinfo=datetime.UTC)


def plan(files: dict[str, str], *, event="schedule", changed=None, **inputs):
    return supply_plan.build_plan(
        inputs=inputs,
        event=event,
        public=True,
        tracked=sorted(files),
        changed=changed,
        read=lambda p: files[p],
        now=NOW,
    )


def status(p, name):
    a = p["auditors"][name]
    return "run" if a["run"] else a["status"]


def test_merge_group_is_refused_with_the_owner_decision():
    with pytest.raises(CiwfError, match="does not run in merge_group"):
        plan({}, event="merge_group")


@pytest.mark.parametrize(
    ("toml", "active"),
    [
        ('[[IgnoredVulns]]\nid = "X-1"\neffectiveUntil = 2020-01-01\n', False),
        ('[[IgnoredVulns]]\nid = "X-1"\nignoreUntil = 2020-01-01\n', False),
        ('[[IgnoredVulns]]\nid = "X-1"\neffectiveUntil = 2030-01-01\nignoreUntil = 2020-01-01\n', True),
        ('[[IgnoredVulns]]\nid = "X-1"\n', True),
    ],
)
def test_waiver_expiry_follows_osv(toml, active):
    waivers = supply_plan.load_waivers("osv-scanner.toml", "", toml, NOW)
    assert bool(waivers) is active


def test_waiver_applies_only_inside_its_subtree():
    p = plan({"contracts/osv-scanner.toml": '[[IgnoredVulns]]\nid = "GHSA-x"\n', "contracts/package-lock.json": "{}"})
    [w] = p["waivers"]
    assert supply_plan.waiver_applies(w, "contracts/package-lock.json")
    assert not supply_plan.waiver_applies(w, "app/package-lock.json")
    assert not supply_plan.waiver_applies(w, "contracts-old/package-lock.json")


def test_name_status_parsing_keeps_both_rename_paths_and_spaces():
    out = "M\0a b/Cargo.lock\0R100\0old name.txt\0new/uv.lock\0D\0gone\0"
    assert supply_plan.parse_name_status(out) == ["a b/Cargo.lock", "old name.txt", "new/uv.lock", "gone"]


def test_pr_diff_runs_only_auditors_whose_files_changed():
    files = {"Cargo.toml": "", "Cargo.lock": "", "go.mod": "", "src/x.rs": ""}
    p = plan(files, event="pull_request", changed=["Cargo.lock"])
    assert not p["full"]
    assert status(p, "cargo-deny") == "run"
    assert status(p, "govulncheck") == "skipped"
    assert status(p, "osv-scanner") == "run"


def test_pr_diff_renamed_lockfile_selects_its_auditor():
    p = plan(
        {"go.mod": "", "go.sum": ""}, event="pull_request", changed=supply_plan.parse_name_status("R090\0old/go.sum\0go.sum\0")
    )
    assert status(p, "govulncheck") == "run"


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", ".github/actions/setup/action.yml", "mise.toml", "sub/osv-scanner.toml"]
)
def test_ci_and_policy_changes_force_full_mode(path):
    p = plan({"go.mod": "", "Cargo.toml": ""}, event="pull_request", changed=[path])
    assert p["full"]
    assert status(p, "govulncheck") == "run"


def test_full_scan_reason_forces_full_mode():
    p = plan({"go.mod": ""}, event="pull_request", changed=["README.md"], **{"full-scan-reason": "ci changed"})
    assert p["full"]


def test_missing_merge_commit_falls_back_to_full():
    p = plan({"go.mod": ""}, event="pull_request", changed=None)
    assert p["full"] and "HEAD^2" in p["why"]


def test_forced_language_without_inputs_is_an_error():
    p = plan({"Cargo.toml": ""}, languages='["go"]')
    assert status(p, "govulncheck") == "error"
    assert status(p, "cargo-deny") == "skipped"


def test_forced_language_runs_on_a_pr_without_a_diff_hit():
    p = plan({"go.mod": "", "README.md": ""}, event="pull_request", changed=["README.md"], languages='["auto","go"]')
    assert status(p, "govulncheck") == "run"


def test_excluded_language_is_skipped():
    p = plan({"Cargo.toml": ""}, languages='["auto","!rust"]')
    assert status(p, "cargo-deny") == "skipped"
    assert p["auditors"]["cargo-deny"]["reason"] == "excluded by languages"


def test_detected_language_with_nothing_to_audit_is_empty():
    p = plan({"tool.py": ""})
    assert status(p, "pip-audit") == "empty"


def test_malformed_python_lock_is_not_read_when_python_is_excluded():
    files = {"pylock.toml": "not toml [", "requirements.txt": "-r missing.txt\n"}
    p = plan(files, languages='["auto","!python"]')
    assert status(p, "pip-audit") == "skipped"


def test_root_and_exclude_paths_scope_the_inputs():
    files = {"fixtures/a/Cargo.toml": "", "fixtures/b/Cargo.toml": "", "Cargo.toml": ""}
    p = plan(files, root="fixtures", **{"exclude-paths": "fixtures/b/**\n"})
    assert p["auditors"]["cargo-deny"]["targets"] == ["fixtures/a/Cargo.toml"]


def test_vendored_manifests_are_not_audited():
    p = plan({"vendor/x/go.mod": "", "go.mod": ""})
    assert p["auditors"]["govulncheck"]["targets"] == ["."]


def test_dependency_review_only_on_public_or_code_security_prs():
    assert status(plan({}, event="pull_request", changed=[]), "dependency-review") == "run"
    assert status(plan({}, event="schedule"), "dependency-review") == "skipped"
    assert status(plan({}, event="pull_request", changed=[], **{"dependency-review": "off"}), "dependency-review") == "skipped"


@pytest.mark.parametrize(
    ("files", "kinds"),
    [
        ({"uv.lock": ""}, [("uv", "uv.lock")]),
        ({"pylock.toml": "", "pylock.dev.toml": ""}, [("pylock", "pylock.dev.toml"), ("pylock", "pylock.toml")]),
        (
            {"requirements.txt": "requests==2.0 ; python_version >= '3'\nidna==3.1 --hash=sha256:abc\n"},
            [("requirements", "requirements.txt")],
        ),
        (
            {"requirements.txt": "-r requirements/base.txt\n", "requirements/base.txt": "x==1\n"},
            [("requirements", "requirements.txt")],
        ),
        ({"requirements.txt": "requests>=2\n"}, []),
        ({"requirements.txt": "-r requirements-base.txt\n", "requirements-base.txt": "flask\n"}, []),
        ({"poetry.lock": ""}, []),
    ],
)
def test_pip_audit_targets(files, kinds):
    targets, _ = supply_plan.pip_targets(sorted(files), lambda p: files[p])
    assert sorted((t["kind"], t["path"]) for t in targets) == sorted(kinds)


def test_goos_must_be_a_json_list():
    with pytest.raises(CiwfError, match="goos"):
        plan({}, goos="linux")


def test_step_outputs_list_only_selected_taiki_tools():
    p = plan({"Cargo.toml": ""})
    out = supply_plan.step_outputs(p, {"osv-scanner": "2.7.1", "cargo-deny": "0.22.3", "zizmor": "1.33.1"})
    assert out["tools"] == "osv-scanner@2.7.1,cargo-deny@0.22.3"
    assert out["run-zizmor"] == "false"


def test_pr_changes_reads_the_test_merge_commit(git_repo):
    git_repo.write("README.md", "x")
    git_repo.commit("base")
    git_repo.git("checkout", "-q", "-b", "feature")
    git_repo.write("dir with space/Cargo.lock", "x")
    git_repo.commit("feature")
    git_repo.git("checkout", "-q", "main")
    git_repo.git("merge", "-q", "--no-ff", "-m", "merge", "feature")
    assert supply_plan.pr_changes() == ["dir with space/Cargo.lock"]


def test_pr_changes_without_a_merge_commit_is_none(git_repo):
    git_repo.write("a", "x")
    git_repo.commit()
    assert supply_plan.pr_changes() is None
