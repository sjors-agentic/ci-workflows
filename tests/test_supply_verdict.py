import json
from pathlib import Path

import pytest
from ciwf import supply_verdict as sv


def write(tmp_path: Path, name: str, data) -> str:
    p = tmp_path / name
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return str(p)


def base_plan(**over) -> dict:
    auditors = {n: {"run": False, "status": "skipped", "reason": "", "targets": []} for n in sv.AUDITORS}
    plan = {"severity": "high", "report_only": [], "excludes": [], "waivers": [], "auditors": auditors, "enforce": True}
    plan.update(over)
    return plan


def selected(plan: dict, name: str, targets=(".",)) -> dict:
    plan["auditors"][name] = {"run": True, "status": None, "reason": "test", "targets": list(targets)}
    return plan


def osv_json(cwd: Path, src: str, groups: list[dict]) -> dict:
    pkg = {"package": {"name": "lodash", "version": "4.17.20", "ecosystem": "npm"}, "groups": groups}
    return {"results": [{"source": {"path": str(cwd / src), "type": "lockfile"}, "packages": [pkg]}]}


def group(gid: str, sev: str | None, called: bool | None = None) -> dict:
    g = {"ids": [gid], "aliases": [], "max_severity": sev or ""}
    if called is not None:
        g["experimental_analysis"] = {gid: {"called": called}}
    return g


def osv_result(tmp_path, groups, plan=None, src="a/package-lock.json", rc=1):
    plan = selected(plan or base_plan(), "osv-scanner")
    out = write(tmp_path, "osv.json", osv_json(tmp_path, src, groups))
    return sv.evaluate(plan, {"osv-scanner": [{"target": ".", "rc": rc, "out": out}]}, str(tmp_path), {})["osv-scanner"]


def test_osv_threshold_and_unscored_and_uncalled(tmp_path):
    r = osv_result(
        tmp_path, [group("HI", "7.2"), group("LO", "5.3"), group("UNSCORED", None), group("UNCALLED", "9.8", called=False)]
    )
    assert (r["status"], r["count"], r["ids"]) == ("ran", 1, ["HI"])


def test_osv_unscored_counts_at_moderate(tmp_path):
    r = osv_result(tmp_path, [group("UNSCORED", None)], plan=base_plan(severity="moderate"))
    assert r["count"] == 1


def test_osv_waiver_scoped_to_subtree(tmp_path):
    waivers = [{"id": "HI", "scope": "b", "source": "b/osv-scanner.toml"}]
    r = osv_result(tmp_path, [group("HI", "7.2")], plan=base_plan(waivers=waivers), src="a/package-lock.json")
    assert (r["count"], r["waived"]) == (1, 0)
    r = osv_result(tmp_path, [group("HI", "7.2")], plan=base_plan(waivers=waivers), src="b/package-lock.json")
    assert (r["count"], r["waived"]) == (0, 1)


def test_osv_results_from_excluded_paths_are_dropped(tmp_path):
    r = osv_result(tmp_path, [group("HI", "9")], plan=base_plan(excludes=["fixtures/**"]), src="fixtures/x/package-lock.json")
    assert r["count"] == 0


@pytest.mark.parametrize(("rc", "expected"), [(128, "empty"), (127, "error"), (2, "error")])
def test_osv_exit_codes(tmp_path, rc, expected):
    assert osv_result(tmp_path, [], rc=rc)["status"] == expected


def test_osv_zero_packages_is_empty_not_pass(tmp_path):
    plan = selected(base_plan(), "osv-scanner")
    out = write(tmp_path, "osv.json", {"results": []})
    r = sv.evaluate(plan, {"osv-scanner": [{"target": ".", "rc": 0, "out": out}]}, str(tmp_path), {})["osv-scanner"]
    assert r["status"] == "empty"


SARIF_OK = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "zizmor"}}, "results": [
    {"ruleId": "zizmor/template-injection", "properties": {"zizmor/severity": "High"}, "message": {"text": "m"}},
    {"ruleId": "zizmor/artipacked", "properties": {"zizmor/severity": "Medium"}, "message": {"text": "m"}},
]}]}  # fmt: skip


def zizmor_result(tmp_path, content, rc=0, report_only=()):
    plan = selected(base_plan(report_only=list(report_only)), "zizmor")
    out = write(tmp_path, "z.sarif", content) if content is not None else str(tmp_path / "missing.sarif")
    return sv.evaluate(plan, {"zizmor": [{"target": ".", "rc": rc, "out": out}]}, str(tmp_path), {})["zizmor"]


def test_zizmor_counts_sarif_results_at_threshold(tmp_path):
    r = zizmor_result(tmp_path, SARIF_OK)
    assert (r["status"], r["count"], r["ids"]) == ("ran", 1, ["zizmor/template-injection"])


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        {"version": "2.1.0", "runs": []},
        {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "other"}}}]},
    ],
)
def test_zizmor_missing_or_malformed_sarif_is_an_error_even_report_only(tmp_path, content):
    r = zizmor_result(tmp_path, content, report_only=["zizmor"])
    assert r["status"] == "error"
    assert sv.verdict({"zizmor": r})[0] == "error"


def test_zizmor_nonzero_exit_is_an_error(tmp_path):
    assert zizmor_result(tmp_path, SARIF_OK, rc=1)["status"] == "error"


def test_pip_audit_skip_reason_is_unassessed_error(tmp_path):
    plan = selected(base_plan(), "pip-audit", targets=[{"kind": "uv", "path": "uv.lock"}])
    out = write(tmp_path, "pa.json", {"dependencies": [{"name": "x", "skip_reason": "could not find x on PyPI"}]})
    r = sv.evaluate(plan, {"pip-audit": [{"target": "uv.lock", "rc": 0, "out": out}]}, str(tmp_path), {})["pip-audit"]
    assert r["status"] == "error" and "could not assess" in r["reason"]


def test_pip_audit_crash_exit_is_an_error_even_with_a_report(tmp_path):
    plan = selected(base_plan(), "pip-audit", targets=[{"kind": "uv", "path": "uv.lock"}])
    out = write(tmp_path, "pa.json", {"dependencies": [{"name": "x", "version": "1", "vulns": []}]})
    r = sv.evaluate(plan, {"pip-audit": [{"target": "uv.lock", "rc": 2, "out": out}]}, str(tmp_path), {})["pip-audit"]
    assert r["status"] == "error"


def test_pip_audit_missing_report_is_an_error(tmp_path):
    plan = selected(base_plan(), "pip-audit", targets=[{"kind": "uv", "path": "uv.lock"}])
    rec = {"target": "uv.lock", "rc": 0, "out": str(tmp_path / "missing.json")}
    r = sv.evaluate(plan, {"pip-audit": [rec]}, str(tmp_path), {})["pip-audit"]
    assert r["status"] == "error"


def test_pip_audit_ids_include_aliases(tmp_path):
    plan = selected(base_plan(), "pip-audit")
    out = write(
        tmp_path,
        "pa.json",
        {
            "dependencies": [
                {"name": "jinja2", "version": "2.10", "vulns": [{"id": "PYSEC-2019-217", "aliases": ["GHSA-462w-v97r-4m45"]}]}
            ]
        },
    )
    r = sv.evaluate(plan, {"pip-audit": [{"target": "uv.lock", "rc": 1, "out": out}]}, str(tmp_path), {})["pip-audit"]
    assert r["ids"] == ["GHSA-462w-v97r-4m45", "PYSEC-2019-217"]


def test_govulncheck_counts_only_reachable_findings(tmp_path):
    stream = "\n".join(json.dumps(o) for o in [
        {"osv": {"id": "GO-2021-0113", "aliases": ["CVE-2021-38561"]}},
        {"finding": {"osv": "GO-2021-0113", "trace": [{"module": "golang.org/x/text", "function": "Parse"}]}},
        {"finding": {"osv": "GO-2022-1059", "trace": [{"module": "golang.org/x/text"}]}},
    ])  # fmt: skip
    plan = selected(base_plan(), "govulncheck")
    out = write(tmp_path, "gv.json", stream)
    r = sv.evaluate(plan, {"govulncheck": [{"target": ".", "goos": "linux", "rc": 0, "out": out}]}, str(tmp_path), {})[
        "govulncheck"
    ]
    assert (r["count"], r["ids"]) == (1, ["CVE-2021-38561", "GO-2021-0113"])


def test_bundler_audit_insecure_source_is_a_finding_not_an_error(tmp_path):
    data = {"results": [{"type": "insecure_source", "source": "http://rubygems.org/"},
                        {"type": "unpatched_gem", "gem": {"name": "rack", "version": "2.2.3"},
                         "advisory": {"id": "CVE-2022-30123", "cve": "2022-30123", "ghsa": "wq4h-7r42-5hrr"}}]}  # fmt: skip
    plan = selected(base_plan(), "bundler-audit")
    out = write(tmp_path, "ba.json", data)
    r = sv.evaluate(plan, {"bundler-audit": [{"target": "Gemfile.lock", "rc": 1, "out": out}]}, str(tmp_path), {})[
        "bundler-audit"
    ]
    assert (r["status"], r["count"]) == ("ran", 2)
    assert "GHSA-wq4h-7r42-5hrr" in r["ids"] and "insecure-source" in r["ids"]


def test_bundler_audit_without_ruby_reports_the_routing_fix(tmp_path):
    plan = selected(base_plan(), "bundler-audit")
    msg = "Ruby auditing needs a hosted runner or ruby on PATH; route this call to ubuntu-latest"
    r = sv.evaluate(plan, {"bundler-audit": [{"target": ".", "error": msg}]}, str(tmp_path), {})["bundler-audit"]
    assert (r["status"], r["reason"]) == ("error", msg)


def test_cargo_deny_json_diagnostics(tmp_path):
    lines = [
        {"type": "log", "fields": {"level": "WARN", "message": "no config"}},
        {"type": "diagnostic", "fields": {"severity": "error", "code": "vulnerability", "message": "Buffer overflow",
         "advisory": {"id": "RUSTSEC-2021-0003", "aliases": ["CVE-2021-25900"]}}},
        {"type": "diagnostic", "fields": {"severity": "warning", "code": "unmaintained", "message": "m"}},
    ]  # fmt: skip
    plan = selected(base_plan(), "cargo-deny")
    out = write(tmp_path, "cd.jsonl", "\n".join(json.dumps(x) for x in lines))
    r = sv.evaluate(plan, {"cargo-deny": [{"target": "core", "rc": 1, "out": out}]}, str(tmp_path), {})["cargo-deny"]
    assert (r["count"], r["ids"]) == (1, ["CVE-2021-25900", "RUSTSEC-2021-0003"])


def test_cargo_deny_failure_without_findings_is_an_error(tmp_path):
    plan = selected(base_plan(), "cargo-deny")
    out = write(tmp_path, "cd.jsonl", "error: failed to parse manifest\n")
    r = sv.evaluate(plan, {"cargo-deny": [{"target": "core", "rc": 2, "out": out}]}, str(tmp_path), {})["cargo-deny"]
    assert r["status"] == "error"


def test_selected_auditor_whose_step_did_not_run_is_an_error(tmp_path):
    r = sv.evaluate(selected(base_plan(), "zizmor"), {}, str(tmp_path), {})["zizmor"]
    assert r["status"] == "error"


@pytest.mark.parametrize(
    ("dr", "status", "count"),
    [
        ({"outcome": "success", "vulns": "[]"}, "ran", 0),
        ({"outcome": "failure", "vulns": '[{"advisory_ghsa_id": "GHSA-1"}]'}, "ran", 1),
        ({"outcome": "failure", "vulns": ""}, "error", 0),
    ],
)
def test_dependency_review_outcomes(tmp_path, dr, status, count):
    r = sv.evaluate(selected(base_plan(), "dependency-review"), {}, str(tmp_path), dr)["dependency-review"]
    assert (r["status"], r["count"]) == (status, count)


def test_dependency_review_reads_advisories_nested_under_each_change(tmp_path):
    change = {
        "name": "lodash",
        "version": "4.17.20",
        "vulnerabilities": [{"advisory_ghsa_id": "GHSA-aaaa"}, {"advisory_ghsa_id": "GHSA-bbbb"}],
    }
    dr = {"outcome": "failure", "vulns": json.dumps([change])}
    r = sv.evaluate(selected(base_plan(), "dependency-review"), {}, str(tmp_path), dr)["dependency-review"]
    assert (r["status"], r["count"], r["ids"]) == ("ran", 2, ["GHSA-aaaa", "GHSA-bbbb"])


def test_dependency_review_skips_excluded_manifests_and_scoped_waivers(tmp_path):
    def change(manifest, *ghsas):
        return {"manifest": manifest, "vulnerabilities": [{"advisory_ghsa_id": g} for g in ghsas]}

    dr = {
        "outcome": "failure",
        "vulns": json.dumps(
            [
                change("fixtures/ts/package-lock.json", "GHSA-fix"),
                change("contracts/package-lock.json", "GHSA-waived", "GHSA-kept"),
                change("app/package-lock.json", "GHSA-waived"),
            ]
        ),
    }
    plan = base_plan(excludes=["fixtures/**"], waivers=[{"id": "GHSA-waived", "scope": "contracts"}])
    r = sv.evaluate(selected(plan, "dependency-review"), {}, str(tmp_path), dr)["dependency-review"]
    assert (r["count"], r["ids"], r["waived"]) == (2, ["GHSA-kept", "GHSA-waived"], 1)


def res(status="ran", count=0, report_only=False):
    return {"status": status, "count": count, "report_only": report_only}


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({"a": res(), "b": res(status="skipped")}, ("pass", [])),
        ({"a": res(count=2)}, ("fail", ["a"])),
        ({"a": res(count=2, report_only=True)}, ("pass", [])),
        ({"a": res(count=2), "b": res(status="error")}, ("error", ["a", "b"])),
        ({"a": res(status="empty"), "b": res(status="skipped")}, ("empty", [])),
    ],
)
def test_verdict(results, expected):
    assert sv.verdict(results) == expected


def test_merge_group_no_op_is_skipped_and_succeeds(tmp_path, monkeypatch):
    why = "merge_group: nothing to audit"
    plan = base_plan(languages=["rust"], root=".", full=False, noop=True, why=why, sarif=False)
    write(tmp_path, "plan.json", plan)
    gh_out, summary = tmp_path / "gh_out", tmp_path / "summary"
    monkeypatch.setenv("CIWF_OUT", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.chdir(tmp_path)
    assert sv.main() == 0
    assert "verdict=skipped" in gh_out.read_text()
    assert why in summary.read_text()


def test_main_writes_outputs_before_failing(tmp_path, monkeypatch):
    plan = selected(base_plan(languages=["actions"], root=".", full=True, why="t", sarif=False), "zizmor")
    (tmp_path / "runs").mkdir()
    out = write(tmp_path, "z.sarif", SARIF_OK)
    write(tmp_path, "plan.json", plan)
    write(tmp_path, "runs/zizmor.json", [{"target": ".", "rc": 0, "out": out}])
    gh_out = tmp_path / "gh_out"
    monkeypatch.setenv("CIWF_OUT", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.chdir(tmp_path)
    assert sv.main() == 1
    text = gh_out.read_text()
    assert "verdict=fail" in text and "failed=zizmor" in text


def test_enforce_false_reports_without_failing(tmp_path, monkeypatch):
    plan = selected(base_plan(languages=[], root=".", full=True, why="t", sarif=False, enforce=False), "zizmor")
    (tmp_path / "runs").mkdir()
    out = write(tmp_path, "z.sarif", SARIF_OK)
    write(tmp_path, "plan.json", plan)
    write(tmp_path, "runs/zizmor.json", [{"target": ".", "rc": 0, "out": out}])
    monkeypatch.setenv("CIWF_OUT", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_out"))
    monkeypatch.chdir(tmp_path)
    assert sv.main() == 0
    assert "verdict=fail" in (tmp_path / "gh_out").read_text()


def test_osv_sarif_drops_results_under_exclude_paths(tmp_path):
    from ciwf import results

    def result(uri):
        return {"ruleId": "X", "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}]}

    sarif = tmp_path / "osv.sarif"
    sarif.write_text(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [
                    {
                        "results": [
                            result(f"file://{tmp_path}/fixtures/a/package-lock.json"),
                            result("fixtures/b/uv.lock"),
                            result(f"file://{tmp_path}/app/package-lock.json"),
                        ]
                    }
                ],
            }
        )
    )
    assert results.drop_excluded_results(str(sarif), ["fixtures/**"], str(tmp_path)) == 2
    [kept] = json.loads(sarif.read_text())["runs"][0]["results"]
    assert kept["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].endswith("/app/package-lock.json")


def test_sarif_locations_under_the_scan_root_lose_the_checkout_directory(tmp_path):
    """The checks run in caller/ beside .ci-workflows/: an absolute URI would name caller/, which the
    uploader's checkout lacks. Under the root it becomes repository-relative; anything else stays."""
    from ciwf import results

    caller = tmp_path / "ws" / "caller"
    (caller / "app dir").mkdir(parents=True)

    def loc(uri):
        return {"physicalLocation": {"artifactLocation": {"uri": uri, "uriBaseId": "ROOT"}}}

    sarif = tmp_path / "osv.sarif"
    sarif.write_text(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [
                    {
                        "results": [
                            {"ruleId": "A", "locations": [loc(f"file://{caller}/app%20dir/package-lock.json")]},
                            {"ruleId": "B", "locations": [loc(f"{caller}/Cargo.lock")]},
                            {"ruleId": "C", "locations": [loc("fixtures/b/uv.lock")]},
                            {"ruleId": "D", "locations": [loc("file:///home/runner/.cargo/registry/x/Cargo.toml")]},
                        ],
                        "artifacts": [{"location": {"uri": f"file://{caller}/Cargo.lock"}}],
                    }
                ],
            }
        )
    )
    assert results.rebase_sarif_locations(str(sarif), str(caller)) == 3
    run_ = json.loads(sarif.read_text())["runs"][0]
    uris = [r["locations"][0]["physicalLocation"]["artifactLocation"] for r in run_["results"]]
    assert [u["uri"] for u in uris] == [
        "app%20dir/package-lock.json",
        "Cargo.lock",
        "fixtures/b/uv.lock",
        "file:///home/runner/.cargo/registry/x/Cargo.toml",
    ]
    assert "uriBaseId" not in uris[0] and uris[2]["uriBaseId"] == "ROOT"
    assert run_["artifacts"][0]["location"]["uri"] == "Cargo.lock"
    assert all("caller" not in u["uri"] for u in uris[:3])
