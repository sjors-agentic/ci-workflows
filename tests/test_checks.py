import json
import subprocess

import pytest
from ciwf import checks, gha, lint
from ciwf.gha import CiwfError


def cmds(planned: tuple[list[dict], str]) -> dict[str, list[str]]:
    return {c["name"]: c["cmd"] for c in planned[0]}


@pytest.mark.parametrize(
    "text",
    [
        '{"shell": {"shfmt-args": "-i 2 -ci"}, "links": {"online": "schedule"}, "docker": {"failure-threshold": "warning"}}',
        '{"spell": {}}',
        "",
    ],
)
def test_parts_config_accepts_the_documented_options(text):
    assert checks.parse_config(text) == (json.loads(text) if text else {})


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        '{"shell": "x"}',
        '{"typecheck": {}}',
        '{"shell": {"shfmt-arg": "-i 2"}}',
        '{"links": {"online": "always"}}',
        '{"docker": {"failure-threshold": 3}}',
    ],
)
def test_parts_config_rejects_unknown_parts_options_and_values(text):
    with pytest.raises(CiwfError):
        checks.parse_config(text)


@pytest.mark.parametrize(
    ("path", "head", "want"),
    [
        ("build.sh", "", "sh"),
        ("lib.bash", "", "bash"),
        ("bin/deploy", "#!/bin/sh\n", "sh"),
        ("bin/deploy", "#!/usr/bin/env bash\n", "bash"),
        ("bin/deploy", "#!/usr/bin/env -S bash -e\n", "bash"),
        ("bin/deploy", "#!/usr/bin/env FOO=1 dash\n", "dash"),
        ("bin/run", "#!/usr/bin/env python3\n", None),
        ("setup.sh", "#!/usr/bin/env zsh\n", None),
        ("README.md", "# Title\n", None),
        ("notes", "", None),
    ],
)
def test_a_script_is_found_by_shebang_or_extension(path, head, want):
    assert checks.script_shell(path, head) == want


def test_shell_runs_shellcheck_and_shfmt_on_the_same_scripts(tmp_path):
    heads = {"ci/run": "#!/bin/bash\n", "a.sh": "", "x.py": "#!/usr/bin/python\n"}
    for name, head in heads.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(head)
    planned = checks.plan_shell(str(tmp_path), list(heads), {"shfmt-args": "-i 2 -ci"}, lambda p: heads[p])
    assert cmds(planned) == {
        "shellcheck": ["shellcheck", "--", "ci/run", "a.sh"],
        "shfmt": ["shfmt", "-d", "-i", "2", "-ci", "--", "ci/run", "a.sh"],
    }


def test_shell_skips_a_symlink_to_a_file_outside_root(tmp_path):
    outside = tmp_path / "outside.sh"
    outside.write_text("#!/bin/sh\n")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "own.sh").write_text("#!/bin/sh\n")
    (root / "link.sh").symlink_to(outside)
    (root / "dirlink").symlink_to(tmp_path)
    reads = []

    def read(path):
        reads.append(path)
        return ""

    planned = checks.plan_shell(str(root), ["own.sh", "link.sh", "dirlink/outside.sh"], {}, read)
    assert cmds(planned)["shellcheck"] == ["shellcheck", "--", "own.sh"]
    assert reads == ["own.sh"]


def test_shell_without_scripts_is_not_run():
    assert checks.plan_shell(".", ["README.md"], {}, lambda p: "") == ([], "no shell scripts")  # fmt: skip


@pytest.mark.parametrize(
    ("path", "want"),
    [
        ("Dockerfile", True),
        ("svc/Dockerfile.dev", True),
        ("Containerfile", True),
        ("app.Dockerfile", True),
        ("Dockerfile.dockerignore", False),
        ("Dockerfile.dev.dockerignore", False),
        ("Containerfile.prod.dockerignore", False),
        ("Dockerfile.dev.md", False),
        ("Dockerfile.md", False),
        ("docs/Dockerfiles.txt", False),
    ],
)
def test_dockerfile_names(path, want):
    assert checks.is_dockerfile(path) is want


def test_docker_passes_the_threshold_and_adds_a_sarif_run_that_never_fails():
    planned = checks.plan_docker(".", ["Dockerfile", "a/Containerfile"], {"failure-threshold": "warning"}, "out/h.sarif")
    run = cmds(planned)
    assert run["hadolint"] == ["hadolint", "--no-color", "--failure-threshold", "warning", "--", "Dockerfile", "a/Containerfile"]
    assert run["hadolint-sarif"][:5] == ["hadolint", "--no-color", "--failure-threshold", "warning", "--no-fail"]
    assert "sarif" in run["hadolint-sarif"]
    assert [c.get("stdout") for c in planned[0]] == [None, "out/h.sarif"]


def test_docker_sends_a_dockerfile_but_not_its_ignore_file():
    planned = checks.plan_docker(".", ["Dockerfile.dev", "Dockerfile.dev.dockerignore"], {}, None)
    assert cmds(planned)["hadolint"] == ["hadolint", "--no-color", "--", "Dockerfile.dev"]


def test_docker_without_sarif_or_dockerfiles():
    assert list(cmds(checks.plan_docker(".", ["Dockerfile"], {}, None))) == ["hadolint"]
    assert checks.plan_docker(".", ["README.md"], {}, None)[1] == "no Dockerfile or Containerfile"


def test_patterns_need_an_sgconfig(tmp_path):
    assert checks.plan_patterns(str(tmp_path), "0.51.4") == ([], "no sgconfig.yml")
    (tmp_path / "sgconfig.yml").write_text("ruleDirs: [rules]\n")
    cmd = cmds(checks.plan_patterns(str(tmp_path), "0.51.4"))["ast-grep"]
    assert cmd[:4] == ["uvx", "--from", "ast-grep-cli==0.51.4", "ast-grep"] and cmd[-2:] == ["--format", "github"]


@pytest.mark.parametrize(
    ("name", "text", "want"),
    [
        (".importlinter", "[importlinter]\n", True),
        ("pyproject.toml", "[tool.importlinter]\nroot_package = 'a'\n", True),
        ("pyproject.toml", "[tool.importlinter]  # contracts below\nroot_package = 'a'\n", True),
        ("pyproject.toml", "[[tool.importlinter.contracts]]\nname = 'a'\n", True),
        ("setup.cfg", "[importlinter]\nroot_package = a\n", False),
        ("pyproject.toml", "[tool.ruff]\n", False),
        ("pyproject.toml", "[tool.importlinter\n", False),
    ],
)
def test_import_linter_configuration_is_found(tmp_path, name, text, want):
    (tmp_path / name).write_text(text)
    assert checks.importlinter_configured(str(tmp_path)) is want


def test_imports_without_configuration_are_not_run(tmp_path):
    assert checks.plan_imports(str(tmp_path), "2.18")[0] == []


def test_imports_run_in_the_project_environment_with_the_pinned_tool(tmp_path):
    (tmp_path / ".importlinter").write_text("[importlinter]\n")
    root = str(tmp_path)
    assert cmds(checks.plan_imports(root, "2.18"))["lint-imports"] == [
        "uv", "run", "--with", "import-linter==2.18", "lint-imports",
    ]  # fmt: skip
    # import-linter in uv.lock, but only in a group a plain `uv run` does not install
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "import-linter"\n')
    (tmp_path / "pyproject.toml").write_text("[dependency-groups]\nlint = ['import-linter']\n[tool.importlinter]\n")
    assert cmds(checks.plan_imports(root, "2.18"))["lint-imports"] == [
        "uv", "run", "--locked", "--with", "import-linter==2.18", "lint-imports",
    ]  # fmt: skip
    (tmp_path / "pyproject.toml").write_text("[tool.uv.workspace]\nmembers = ['a']\n[tool.importlinter]\n")
    assert cmds(checks.plan_imports(root, "2.18"))["lint-imports"] == [
        "uv", "run", "--locked", "--all-packages", "--with", "import-linter==2.18", "lint-imports",
    ]  # fmt: skip
    # a workspace without a lockfile still installs every member
    (tmp_path / "uv.lock").unlink()
    assert cmds(checks.plan_imports(root, "2.18"))["lint-imports"] == [
        "uv", "run", "--all-packages", "--with", "import-linter==2.18", "lint-imports",
    ]  # fmt: skip


def test_markdown_passes_each_file_as_a_literal_and_ignores_the_globs_setting():
    planned = checks.plan_markdown(".", ["README.md", "docs/a.MD", "src/x.py", "notes.markdown"], "0.25.0")
    assert cmds(planned)["markdownlint-cli2"] == [
        "npx", "--yes", "markdownlint-cli2@0.25.0", "--no-globs", ":README.md", ":docs/a.MD", ":notes.markdown",
    ]  # fmt: skip
    assert checks.plan_markdown(".", ["a.py"], "0.25.0") == ([], "no Markdown files")


@pytest.mark.parametrize(
    ("event", "options", "want"),
    [
        ("schedule", {}, True),
        ("workflow_dispatch", {"online": "schedule"}, True),
        ("schedule", {"online": "never"}, False),
        ("pull_request", {}, False),
        ("merge_group", {"online": "schedule"}, False),
        ("push", {}, False),
        ("", {}, False),
    ],
)
def test_links_go_online_only_on_schedule_and_dispatch(event, options, want):
    assert checks.links_online(event, options) is want


def test_links_are_offline_on_a_pull_request_and_cached_online_on_schedule(tmp_path):
    files = ["README.md", "docs/index.html", "src/main.rs"]
    pr = cmds(checks.plan_links(str(tmp_path), files, "pull_request", {}))["lychee"]
    assert "--offline" in pr and "--cache" not in pr
    assert pr[pr.index("--") + 1 :] == ["README.md", "docs/index.html"]
    nightly = cmds(checks.plan_links(str(tmp_path), files, "schedule", {}))["lychee"]
    assert "--cache" in nightly and "--offline" not in nightly
    assert nightly[nightly.index("--root-dir") + 1] == str(tmp_path)


def test_links_merge_the_shared_base_then_the_repository_config(tmp_path):
    def configs(cmd):
        return [cmd[i + 1] for i, word in enumerate(cmd) if word == "--config"]

    cmd = cmds(checks.plan_links(str(tmp_path), ["a.md"], "push", {}))["lychee"]
    assert len(configs(cmd)) == 1 and configs(cmd)[0].endswith("presets/lychee/lychee.toml")
    (tmp_path / "lychee.toml").write_text("")
    cmd = cmds(checks.plan_links(str(tmp_path), ["a.md"], "push", {}))["lychee"]
    assert len(configs(cmd)) == 2 and configs(cmd)[0].endswith("presets/lychee/lychee.toml")
    assert configs(cmd)[1] == "lychee.toml"


def test_a_part_with_nothing_to_check_is_not_run_and_never_passes():
    assert checks.entry([], "no shell scripts") == {"status": "not-run", "reason": "no shell scripts", "checks": {}}


def test_a_part_reports_its_worst_check():
    planned = [checks.check("a", ["a"], "."), checks.check("b", ["b"], ".")]
    result = checks.entry(planned, "", runner=lambda cmd, cwd: {"a": 0, "b": 2}[cmd[0]])
    assert result["status"] == "fail"
    assert {k: v["status"] for k, v in result["checks"].items()} == {"a": "pass", "b": "fail"}
    assert checks.entry(planned, "", runner=lambda cmd, cwd: 127)["status"] == "error"


def test_a_sarif_run_writes_its_output_to_the_named_file():
    seen = []
    planned = checks.plan_docker(".", ["Dockerfile"], {}, "h.sarif")[0]
    checks.entry(planned, "", runner=lambda cmd, cwd, **kw: seen.append(kw) or 0)
    assert seen == [{}, {"stdout": "h.sarif"}]


def test_merge_orders_the_parts_and_reports_sarif(tmp_path):
    store = {"links": {"status": "pass"}, "shell": {"status": "fail"}}
    expected = ["shell", "links"]
    assert list(checks.merge(store, str(tmp_path / "none"), expected)[0]) == ["shell", "links"]
    assert checks.merge(store, str(tmp_path), expected)[1] is False
    (tmp_path / "h.sarif").write_text("{}")
    assert checks.merge(store, str(tmp_path), expected)[1] is True


def test_merge_reports_a_selected_part_that_left_no_result_as_an_error():
    store = {"spell": {"status": "pass", "reason": "", "checks": {}}}
    parts, _ = checks.merge(store, "none", ["shell", "spell"])
    assert {k: v["status"] for k, v in parts.items()} == {"shell": "error", "spell": "pass"}
    assert lint.combine("pass", {k: v["status"] for k, v in parts.items()}) == "error"


def test_merge_leaves_out_parts_the_cargo_guard_skipped():
    assert checks.merge({}, "none", ["shell", "spell"], blocked=True)[0] == {}


def test_sarif_uris_become_repository_relative_under_a_nested_root():
    def report():
        return {"runs": [{"results": [{"locations": [{"physicalLocation": {"artifactLocation": {"uri": "svc/Dockerfile"}}}]}]}]}

    def uri(r):
        return r["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]

    assert uri(checks.localize_sarif(report(), "fixtures/lint/parts/bad")) == "fixtures/lint/parts/bad/svc/Dockerfile"
    assert uri(checks.localize_sarif(report(), ".")) == "svc/Dockerfile"


def finished(tmp_path, content, status):
    path = tmp_path / "h.sarif"
    path.write_text(content)
    checks.finish_sarif(str(path), "sub", {"checks": {"hadolint-sarif": {"status": status}}})
    return path


def sarif_report(version="2.1.0", runs=None):
    location = {"physicalLocation": {"artifactLocation": {"uri": "Dockerfile"}}}
    run = {"results": [{"locations": [location]}]}
    return json.dumps({"version": version, "runs": [run] if runs is None else runs})


def test_a_sarif_file_is_kept_only_for_a_passing_run_with_a_report(tmp_path):
    kept = finished(tmp_path, sarif_report(), "pass")
    location = json.loads(kept.read_text())["runs"][0]["results"][0]["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == "sub/Dockerfile"
    assert not finished(tmp_path, "", "pass").exists()  # the runner opened the file; hadolint never wrote it
    assert not finished(tmp_path, "[]", "pass").exists()
    assert not finished(tmp_path, sarif_report(), "error").exists()


def test_a_sarif_file_the_uploader_would_reject_is_dropped(tmp_path):
    assert not finished(tmp_path, json.dumps({"runs": []}), "pass").exists()
    assert not finished(tmp_path, sarif_report(runs=[]), "pass").exists()
    assert not finished(tmp_path, sarif_report(version="2.0.0"), "pass").exists()
    assert not finished(tmp_path, json.dumps({"version": "2.1.0"}), "pass").exists()


def test_a_spell_only_call_with_an_unknown_option_errors_and_merges_as_error(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    store = tmp_path / "checks.json"
    for k, v in {
        "CIWF_CHECKS_FILE": str(store),
        "CIWF_PARTS_CONFIG": '{"spell": {"nonsense": "x"}}',
        "CIWF_ROOT": ".",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("sys.argv", ["checks", "spell"])
    with pytest.raises(SystemExit) as exit_info:
        gha.run_main(checks.main)
    assert exit_info.value.code == 1
    assert "spell has no option nonsense" in capsys.readouterr().out
    parts, _ = checks.merge(checks.load(str(store)), str(tmp_path / "none"), ["spell"])
    assert parts["spell"]["status"] == "error"
    assert lint.combine("empty", {k: v["status"] for k, v in parts.items()}) == "error"


@pytest.mark.parametrize(
    ("event", "config", "want"),
    [
        ("schedule", "", "true"),
        ("workflow_dispatch", '{"links": {"online": "schedule"}}', "true"),
        ("schedule", '{"links": {"online": "never"}}', "false"),
        ("pull_request", "", "false"),
        ("schedule", '{"links": {"nonsense": "x"}}', "false"),
    ],
)
def test_the_lychee_cache_is_restored_only_when_the_links_part_runs_online(tmp_path, monkeypatch, event, config, want):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("CIWF_EVENT", event)
    monkeypatch.setenv("CIWF_PARTS_CONFIG", config)
    monkeypatch.setattr("sys.argv", ["checks", "links-online"])
    assert checks.main() == 0
    assert output.read_text().strip() == f"online={want}"
