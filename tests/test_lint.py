import json

import pytest
from ciwf import lint
from ciwf.gha import CiwfError


def cfg(root, languages, **over) -> dict:
    base = {
        "root": str(root),
        "languages": languages,
        "event": "push",
        "base_sha": "",
        "task": "",
        "task_listed": False,
        "ruff_version": "0.17.7",
        "pyright_version": "1.1.414",
    }
    base.update(over)
    return base


def test_js_runs_biome_ci_once_before_the_install_and_each_tsc(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package-lock.json").write_text("{}")
    files = ["web/package.json", "web/package-lock.json", "web/tsconfig.json", "tools/tsconfig.json"]
    checks = lint.plan_checks(cfg(tmp_path, ["js"]), files)
    names = [c["name"] for c in checks]
    assert names[0] == "biome" and names.count("biome") == 1
    assert sorted(names[1:]) == ["js-install", "tsc", "tsc"]
    assert checks[0]["cmd"][:2] == ["biome", "ci"] and checks[0]["cmd"][-1] == "."
    assert "--vcs-use-ignore-file=true" in checks[0]["cmd"]
    assert checks[0]["cwd"] == str(tmp_path)


def test_js_without_tsconfig_still_runs_biome(tmp_path):
    checks = lint.plan_checks(cfg(tmp_path, ["js"]), ["index.js", "package.json"])
    assert [c["name"] for c in checks] == ["biome"]


def test_a_listed_task_replaces_biome_and_the_other_built_ins(tmp_path):
    checks = lint.plan_checks(cfg(tmp_path, ["js"], task="lint", task_listed=True), ["package.json"])
    assert [c["name"] for c in checks] == ["task lint"]


def test_go_lints_every_module_including_nested_ones(tmp_path):
    files = ["go.mod", "main.go", "tools/go.mod", "tools/gen.go", "api/v2/go.mod"]
    checks = lint.plan_checks(cfg(tmp_path, ["go"]), files)
    vet_dirs = [c["cwd"] for c in checks if c["name"] == "go-vet"]
    assert vet_dirs == [str(tmp_path), f"{tmp_path}/api/v2", f"{tmp_path}/tools"]


def test_rust_lints_each_cargo_workspace_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    roots = {"Cargo.toml": ".", "crates/a/Cargo.toml": ".", "tools/gen/Cargo.toml": "tools/gen"}
    files = [*roots, "src/lib.rs"]
    checks = lint.plan_checks(
        cfg(".", ["rust"]), files, metadata=lambda m: {"workspace_root": str(tmp_path / roots[m.removeprefix("./")])}
    )
    assert [(c["name"], c["cwd"]) for c in checks] == [
        ("cargo-fmt", "."),
        ("clippy", "."),
        ("cargo-fmt", "tools/gen"),
        ("clippy", "tools/gen"),
    ]


def test_rust_cache_covers_every_nested_workspace_and_skips_a_failed_one(tmp_path, monkeypatch):
    """rust-cache gets one `<dir> -> target` line per workspace clippy builds, for a root with no Cargo.toml of its own."""
    monkeypatch.chdir(tmp_path)
    roots = {"core/Cargo.toml": "core", "cli/Cargo.toml": "cli", "cli/plugin/Cargo.toml": "cli"}

    def metadata(manifest: str) -> dict:
        if manifest == "broken/Cargo.toml":
            raise ValueError("bad manifest")
        return {"workspace_root": str(tmp_path / roots[manifest])}

    files = [*roots, "broken/Cargo.toml", "README.md"]
    assert lint.cache_workspaces(lint.rust_workspaces(".", files, metadata)) == "cli -> target\ncore -> target"


def test_parts_default_to_v1_and_reject_unknown_names():
    assert lint.parse_parts("") == ["prek", "lang"]
    assert lint.parse_parts('["config", "typecheck"]') == ["typecheck", "config"]
    with pytest.raises(CiwfError):
        lint.parse_parts('["header"]')


def test_the_tool_parts_join_parts_in_a_fixed_order_and_need_the_checkout():
    assert lint.parse_parts('["links", "shell", "lang"]') == ["lang", "shell", "links"]
    assert lint.V2_PARTS >= set(lint.CHECK_PARTS)


def test_the_verdict_covers_the_tool_parts(tmp_path, monkeypatch):
    fail = {"status": "fail", "reason": "", "checks": {"typos": {"status": "fail", "cwd": ".", "rc": 2}}}
    skipped = {"status": "not-run", "reason": "no sgconfig.yml", "checks": {}}
    for k, v in {
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "CIWF_LINT_VERDICT": "pass",
        "CIWF_LINT_RESULTS": "{}",
        "CIWF_CHECKS": json.dumps({"spell": fail, "patterns": skipped}),
        "CIWF_ENFORCE": "false",
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.final_verdict() == 0
    out = dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines())
    assert out["verdict"] == "fail"
    assert json.loads(out["results"]) == {"spell": fail, "patterns": skipped}


def test_the_verdict_reports_a_selected_part_whose_merge_output_is_missing_as_error(tmp_path, monkeypatch):
    # ciwf.checks merge never ran (the helper checkout failed), so CIWF_CHECKS is empty.
    for k, v in {
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "CIWF_LINT_VERDICT": "empty",
        "CIWF_LINT_RESULTS": "{}",
        "CIWF_CHECKS": "",
        "CIWF_PARTS": '["spell"]',
        "CIWF_ENFORCE": "false",
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.final_verdict() == 0
    out = dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines())
    assert out["verdict"] == "error"
    assert json.loads(out["results"])["spell"]["status"] == "error"
    monkeypatch.setenv("CIWF_RUST_BLOCKED", "true")
    lint.final_verdict()
    out = dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines())
    assert out["verdict"] == "empty"


def test_the_verdict_after_a_task_error_adds_no_absent_part_results(tmp_path, monkeypatch):
    # The steps after a required task's error are skipped, so the parts they would have run have no result.
    error = {"task-required": {"status": "error", "cwd": ".", "rc": None}}
    for k, v in {
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "CIWF_LINT_VERDICT": "error",
        "CIWF_LINT_RESULTS": json.dumps(error),
        "CIWF_CHECKS": "",
        "CIWF_PARTS": '["lang","spell","markdown"]',
        "CIWF_TASK_ERROR": "true",
        "CIWF_ENFORCE": "false",
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.final_verdict() == 0
    out = dict(line.split("=", 1) for line in (tmp_path / "out").read_text().splitlines())
    assert out["verdict"] == "error"
    assert json.loads(out["results"]) == error


def test_the_typecheck_part_takes_tsc_pyright_and_go_vet_out_of_lang(tmp_path):
    (tmp_path / "package-lock.json").write_text("{}")
    (tmp_path / "pyproject.toml").write_text("[tool.pyright]\n")
    (tmp_path / "uv.lock").write_text("")
    files = ["package-lock.json", "tsconfig.json", "pyproject.toml", "go.mod"]
    names = [c["name"] for c in lint.plan_checks(cfg(tmp_path, ["js", "python", "go"], parts=["lang", "typecheck"]), files)]
    assert names == ["biome", "ruff-check", "ruff-format", "golangci-lint"]


def test_skip_hooks_passes_skip_to_prek_only(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    checks = lint.plan_checks(
        cfg(tmp_path, ["js"], parts=["prek", "lang"], skip_hooks="cargo-deny, typos  lychee"), ["package.json"]
    )
    prek = next(c for c in checks if c["name"] == "prek")
    assert prek["env"]["SKIP"] == "cargo-deny,typos,lychee"
    assert all("env" not in c for c in checks if c["name"] != "prek")


def test_no_skip_hooks_leaves_the_environment_alone(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    prek = lint.prek_check(cfg(tmp_path, [], skip_hooks=""))
    assert prek is not None and "env" not in prek


def test_the_parts_step_refuses_a_bad_skip_hooks_before_any_setup(tmp_path, monkeypatch):
    # A JSON list (the format parts uses) is not a hook id; the parts step runs first, prek config or not.
    monkeypatch.chdir(tmp_path)
    for k, v in {
        "CIWF_ROOT": ".",
        "CIWF_PARTS": "",
        "CIWF_SKIP_HOOKS": '["lychee"]',
        "GITHUB_OUTPUT": str(tmp_path / "out"),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(lint.sys, "argv", ["lint", "parts"])
    with pytest.raises(CiwfError, match="skip-hooks"):
        lint.main()


def run_parts_step(tmp_path, monkeypatch, *, parts: str, task: str = "lint", required: str = "true", group: str = "all"):
    monkeypatch.chdir(tmp_path)
    for k, v in {
        "CIWF_ROOT": ".",
        "CIWF_PARTS": parts,
        "CIWF_GROUP": group,
        "CIWF_TASK": task,
        "CIWF_TASK_REQUIRED": required,
        "GITHUB_OUTPUT": str(tmp_path / "out"),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(lint.sys, "argv", ["lint", "parts"])
    return lint.main()


@pytest.mark.parametrize("parts", ['["prek"]', '["prek","typecheck"]', '["config"]'])
def test_the_parts_step_refuses_a_required_task_when_parts_omit_lang(tmp_path, monkeypatch, parts):
    # `task` only runs in the lang part: without it a required task would pass without running.
    group = "lint" if "typecheck" in parts else "all"
    with pytest.raises(CiwfError, match='task-required is true.*parts has no "lang"'):
        run_parts_step(tmp_path, monkeypatch, parts=parts, group=group)


@pytest.mark.parametrize(
    ("parts", "task", "required"),
    [
        ("", "lint", "true"),  # the default parts include lang
        ('["prek","lang"]', "lint", "true"),
        ('["prek"]', "lint", "false"),  # not required: the old behaviour
        ('["prek"]', "", "true"),  # no task: nothing to require
    ],
)
def test_the_parts_step_accepts_what_runs_the_required_task(tmp_path, monkeypatch, parts, task, required):
    assert run_parts_step(tmp_path, monkeypatch, parts=parts, task=task, required=required) == 0


@pytest.mark.parametrize("bad", ["a;b", "$(x)", "-x"])
def test_skip_hooks_refuses_what_is_not_a_hook_id(bad):
    with pytest.raises(CiwfError, match="skip-hooks"):
        lint.skip_hooks(bad)


def test_without_the_lang_part_only_prek_runs(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    checks = lint.plan_checks(cfg(tmp_path, ["js"], parts=["prek", "typecheck"]), ["package.json"])
    assert [c["name"] for c in checks] == ["prek"]


@pytest.mark.parametrize(
    ("lint_verdict", "parts", "want"),
    [
        ("empty", {"typecheck": "pass"}, "pass"),
        ("empty", {"typecheck": "not-run"}, "empty"),
        ("pass", {"typecheck": "fail", "config": "pass"}, "fail"),
        ("fail", {"config": "error"}, "error"),
        ("pass", {"spell": "not-run", "links": "pass"}, "pass"),
        ("empty", {"shell": "not-run"}, "empty"),
        ("pass", {"docker": "fail"}, "fail"),
    ],
)
def test_combine(lint_verdict, parts, want):
    assert lint.combine(lint_verdict, parts) == want


@pytest.mark.parametrize(
    ("group", "want"),
    [
        ("all", (["prek", "lang", "typecheck"], False)),
        ("lint", (["prek", "lang"], True)),
        ("typecheck", (["typecheck"], False)),
    ],
)
def test_typecheck_job_legs(group, want):
    assert lint.leg_parts(["prek", "lang", "typecheck"], group) == want


def test_typecheck_job_needs_the_typecheck_part():
    with pytest.raises(CiwfError):
        lint.leg_parts(["prek", "lang"], "lint")


def test_the_lint_leg_leaves_type_checks_to_the_typecheck_leg(tmp_path):
    (tmp_path / "package-lock.json").write_text("{}")
    files = ["package-lock.json", "tsconfig.json"]
    names = [c["name"] for c in lint.plan_checks(cfg(tmp_path, ["js"], parts=["lang"], typecheck_elsewhere=True), files)]
    assert names == ["biome"]


def test_a_blocked_rust_guard_runs_no_repository_command(tmp_path, monkeypatch, git_repo):
    git_repo.write("Cargo.toml", '[package]\nname = "c"\nversion = "0.0.0"\n')
    git_repo.write(".pre-commit-config.yaml", "repos: []\n")
    git_repo.write("Taskfile.yml", "version: '3'\ntasks:\n  lint:\n    cmds: [cargo build]\n")
    git_repo.commit()
    monkeypatch.setattr(lint, "run", lambda *a, **k: pytest.fail(f"ran {a}"))
    real_run = lint.subprocess.run

    def no_task(cmd, *a, **k):
        # Loading a Taskfile can run repository shell code, so the guard must stop task discovery too.
        assert cmd[0] != "task", f"ran {cmd}"
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(lint.subprocess, "run", no_task)
    out = tmp_path / "out"
    for k, v in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_ROOT": ".",
        "CIWF_LANGUAGES_RESOLVED": '["rust"]',
        "CIWF_PARTS": '["prek","lang","typecheck"]',
        "CIWF_RUST_BLOCKED": "true",
        "CIWF_TASK": "lint",
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.main() == 0
    text = out.read_text()
    assert 'results={"cargo-target-dir":{"status":"error","cwd":".","rc":null}}' in text
    assert 'languages=["rust"]' in text and "verdict=error" in text


def fake_task(monkeypatch, summary: str | None):
    """`task --list-all --json` lists the names in `summary`; None makes it fail, as a missing Taskfile does."""

    def run(cmd, **kwargs):
        assert cmd == ["task", "--list-all", "--json"]
        if summary is None:
            raise lint.subprocess.CalledProcessError(1, cmd)
        # A name can be a display label: `task` is what a caller types, and aliases are callable too.
        listing = {"tasks": [{"name": f"ns {n}", "task": n, "aliases": [f"{n}-alias"]} for n in summary.split()]}
        return lint.subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(listing))

    monkeypatch.setattr(lint.subprocess, "run", run)


@pytest.mark.parametrize(
    ("group", "task", "summary", "want"),
    [
        ("typecheck", "", "check lint", "true"),
        # A listed task replaces the built-in clippy, so the typecheck leg runs cargo check itself.
        ("typecheck", "lint", "check lint", "false"),
        ("typecheck", "lint-alias", "check lint", "false"),
        # A task the Taskfile does not list (or no Taskfile) falls back to the built-ins, so the
        # lint leg runs clippy and the typecheck leg must not run cargo check a second time.
        ("typecheck", "lint", "check test", "true"),
        ("typecheck", "lint", None, "true"),
        ("lint", "", "check lint", "false"),
        ("lint", "lint", "check test", "false"),
        ("all", "", "check lint", "false"),
    ],
)
def test_the_typecheck_leg_counts_on_the_lint_legs_clippy(tmp_path, monkeypatch, group, task, summary, want):
    out = tmp_path / "out"
    monkeypatch.chdir(tmp_path)
    fake_task(monkeypatch, summary)
    monkeypatch.setattr("sys.argv", ["lint", "clippy-elsewhere"])
    for k, v in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_ROOT": ".",
        "CIWF_PARTS": '["lang","typecheck"]',
        "CIWF_GROUP": group,
        "CIWF_TASK": task,
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.main() == 0
    assert f"clippy-elsewhere={want}" in out.read_text().splitlines()


def clippy_cmd(tmp_path, **over) -> list[str]:
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")
    meta = lambda manifest: {"workspace_root": str(tmp_path), "target_directory": str(tmp_path / "target")}
    checks = lint.plan_checks(cfg(tmp_path, ["rust"], parts=["lang"], **over), ["Cargo.toml"], meta)
    return next(c["cmd"] for c in checks if c["name"] == "clippy")


@pytest.mark.parametrize(
    ("text", "args"),
    [
        ("", []),
        ("  ", []),
        ("all", ["--all-features"]),
        ("serde", ["--features", "serde"]),
        ("serde, tokio  full", ["--features", "serde,tokio,full"]),
        ("café", ["--features", "café"]),
        ("cafe\u0301", ["--features", "cafe\u0301"]),
        ("l\u00b7l", ["--features", "l\u00b7l"]),
        ("1d", ["--features", "1d"]),
        ("dep/feat,pkg:feat", ["--features", "dep/feat,pkg:feat"]),
    ],
)
def test_clippy_feature_args(text, args):
    assert lint.clippy_feature_args(text) == args


@pytest.mark.parametrize("text", ["--all-features", "a;b", "$(x)", "-x", "a b'c"])
def test_clippy_feature_args_reject_flags_and_shell(text):
    with pytest.raises(CiwfError, match="clippy-features"):
        lint.clippy_feature_args(text)


def test_clippy_runs_the_default_features_unless_asked(tmp_path):
    want = ["cargo", "clippy", "--workspace", "--all-targets", "--locked", "--", "-D", "warnings"]
    assert clippy_cmd(tmp_path) == want
    assert clippy_cmd(tmp_path, clippy_features="") == want


def test_clippy_takes_the_feature_flags_before_the_lint_arguments(tmp_path):
    cmd = clippy_cmd(tmp_path, clippy_features="serde")
    assert cmd == ["cargo", "clippy", "--workspace", "--all-targets", "--locked", "--features", "serde", "--", "-D", "warnings"]


def run_main(
    tmp_path, monkeypatch, *, features: str, task: str = "", listed: bool = False, enforce: str = "true"
) -> list[list[str]]:
    """lint.main() on a Rust root, with every command recorded instead of run."""
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")
    ran: list[list[str]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lint.languages, "list_files", lambda root, excludes: ["Cargo.toml"])
    monkeypatch.setattr(lint, "run", lambda cmd, cwd: ran.append(cmd) or 0)
    monkeypatch.setattr(lint, "rust_workspaces", lambda root, files, metadata=None: [{"target": "."}])
    monkeypatch.setattr(lint, "task_listed", lambda task, root, required=False: listed)
    for k, v in {
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "CIWF_ROOT": ".",
        "CIWF_LANGUAGES_RESOLVED": '["rust"]',
        "CIWF_EVENT": "push",
        "CIWF_CLIPPY_FEATURES": features,
        "CIWF_TASK": task,
        "CIWF_ENFORCE": enforce,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("sys.argv", ["lint"])
    assert lint.main() == 0
    return ran


def test_main_runs_prek_with_skip_and_names_the_hooks_in_the_summary(tmp_path, monkeypatch):
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    envs: dict[str, dict | None] = {}

    def record(cmd, cwd, env=None):
        envs[cmd[0]] = env
        return 0

    monkeypatch.setenv("CIWF_SKIP_HOOKS", "cargo-deny, lychee")
    monkeypatch.setenv("CIWF_PARTS", '["prek","lang"]')
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lint.languages, "list_files", lambda root, excludes: ["Cargo.toml", ".pre-commit-config.yaml"])
    monkeypatch.setattr(lint, "run", record)
    monkeypatch.setattr(lint, "rust_workspaces", lambda root, files, metadata=None: [{"target": "."}])
    monkeypatch.setattr(lint, "task_listed", lambda task, root, required=False: False)
    for k, v in {
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "CIWF_ROOT": ".",
        "CIWF_LANGUAGES_RESOLVED": '["rust"]',
        "CIWF_EVENT": "push",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("sys.argv", ["lint"])
    assert lint.main() == 0
    prek_env = envs["prek"]
    assert prek_env is not None and prek_env["SKIP"] == "cargo-deny,lychee"
    assert envs["cargo"] is None  # the other checks keep the job's environment
    summary = (tmp_path / "summary").read_text()
    assert "`cargo-deny`" in summary and "`lychee`" in summary


def test_main_passes_all_features_to_clippy(tmp_path, monkeypatch):
    clippy = next(c for c in run_main(tmp_path, monkeypatch, features="all") if c[:2] == ["cargo", "clippy"])
    assert "--all-features" in clippy and clippy.index("--all-features") < clippy.index("--")


def test_main_without_features_keeps_the_default_clippy(tmp_path, monkeypatch):
    clippy = next(c for c in run_main(tmp_path, monkeypatch, features="") if c[:2] == ["cargo", "clippy"])
    assert "--all-features" not in clippy and "--features" not in clippy


def test_a_listed_task_ignores_a_bad_clippy_features_value(tmp_path, monkeypatch):
    ran = run_main(tmp_path, monkeypatch, features="--bad;value", task="lint", listed=True)
    assert ["task", "lint"] in ran
    assert not any(c[:2] == ["cargo", "clippy"] for c in ran)


def test_a_bad_clippy_features_value_is_an_error_verdict_not_a_crash(tmp_path, monkeypatch):
    ran = run_main(tmp_path, monkeypatch, features="--bad;value", task="lint", listed=False, enforce="false")
    assert not any(c[:2] == ["cargo", "clippy"] for c in ran)
    assert ["cargo", "fmt", "--all", "--check"] in ran
    out = (tmp_path / "out").read_text()
    assert "verdict=error" in out and '"clippy-features":{"status":"error"' in out


@pytest.mark.parametrize(("features", "want"), [("", "true"), ("all", "true"), ("--bad;value", "false")])
def test_the_typecheck_leg_runs_cargo_check_when_the_lint_leg_cannot_run_clippy(tmp_path, monkeypatch, features, want):
    out = tmp_path / "out"
    monkeypatch.chdir(tmp_path)
    fake_task(monkeypatch, "check")
    monkeypatch.setattr("sys.argv", ["lint", "clippy-elsewhere"])
    for k, v in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_ROOT": ".",
        "CIWF_PARTS": '["lang","typecheck"]',
        "CIWF_GROUP": "typecheck",
        "CIWF_CLIPPY_FEATURES": features,
    }.items():
        monkeypatch.setenv(k, v)
    assert lint.main() == 0
    assert f"clippy-elsewhere={want}" in out.read_text().splitlines()


def fake_task_listing(monkeypatch, *, stdout: str = "", fail_stderr: str | None = None):
    """Stand in for `task --list-all --json`: it prints stdout, or exits 1 with fail_stderr."""

    def run(cmd, **kwargs):
        assert cmd == ["task", "--list-all", "--json"]
        if fail_stderr is not None:
            raise lint.subprocess.CalledProcessError(1, cmd, stderr=fail_stderr)
        return lint.subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    monkeypatch.setattr(lint.subprocess, "run", run)


def test_task_listed_finds_a_task_or_an_alias(monkeypatch):
    fake_task_listing(monkeypatch, stdout='{"tasks":[{"task":"lint"},{"name":"ci","aliases":["verify"]}]}')
    assert lint.task_listed("lint", ".", required=True)
    assert lint.task_listed("verify", ".", required=True)


@pytest.mark.parametrize(
    "listing", [{"stdout": "{}"}, {"stdout": '{"tasks":[{"task":"build"}]}'}, {"fail_stderr": "fetch failed"}]
)
def test_task_listed_falls_back_by_default_when_the_task_cannot_be_found(monkeypatch, capsys, listing):
    fake_task_listing(monkeypatch, **listing)
    assert lint.task_listed("lint", ".") is False
    assert "using the built-in checks" in capsys.readouterr().out


def test_task_required_fails_when_the_listing_fails_and_names_the_cause(monkeypatch):
    fake_task_listing(monkeypatch, fail_stderr="task: Failed to fetch https://example.com/ci.yml\nexit status 1")
    with pytest.raises(
        lint.TaskUnavailable, match=r"`task --list-all --json` failed under '.' \(exit 1: exit status 1\); task-required is true"
    ):
        lint.task_listed("lint", ".", required=True)


def test_task_required_fails_when_the_task_is_not_in_the_taskfile(monkeypatch):
    fake_task_listing(monkeypatch, stdout='{"tasks":[{"task":"build"}]}')
    with pytest.raises(lint.TaskUnavailable, match="task 'lint' is not in the Taskfile under '.'; task-required is true"):
        lint.task_listed("lint", ".", required=True)


def test_task_required_without_a_task_changes_nothing(monkeypatch):
    assert lint.task_listed("", ".", required=True) is False


def unavailable_task(monkeypatch, tmp_path, *, enforce: str) -> tuple[int, list[list[str]], dict[str, str]]:
    """lint.main() on a Rust root with task-required and a task that cannot be listed."""
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")
    ran: list[list[str]] = []
    out = tmp_path / "out"

    def unlistable(task, root, required=False):
        raise lint.TaskUnavailable(f"task '{task}' requested but `task --list-all --json` failed under '{root}'")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lint.languages, "list_files", lambda root, excludes: ["Cargo.toml"])
    monkeypatch.setattr(lint, "run", lambda cmd, cwd: ran.append(cmd) or 0)
    monkeypatch.setattr(lint, "task_listed", unlistable)
    for k, v in {
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "CIWF_ROOT": ".",
        "CIWF_LANGUAGES_RESOLVED": '["rust"]',
        "CIWF_EVENT": "push",
        "CIWF_TASK": "lint",
        "CIWF_TASK_REQUIRED": "true",
        "CIWF_ENFORCE": enforce,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("sys.argv", ["lint"])
    rc = lint.main()
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return rc, ran, outputs


def test_task_required_with_an_unlistable_task_fails_the_job_and_runs_no_built_in_check(monkeypatch, tmp_path, capsys):
    rc, ran, outputs = unavailable_task(monkeypatch, tmp_path, enforce="true")
    assert rc == 1 and ran == []
    assert outputs["verdict"] == "error"
    assert json.loads(outputs["results"]) == {"task-required": {"status": "error", "cwd": ".", "rc": None}}
    assert outputs["task-error"] == "true"  # the typecheck, config and tool-part steps read this
    assert "::error::task 'lint' requested but `task --list-all --json` failed" in capsys.readouterr().out


def test_task_required_reports_error_without_failing_when_enforce_is_false(monkeypatch, tmp_path):
    rc, ran, outputs = unavailable_task(monkeypatch, tmp_path, enforce="false")
    assert (rc, ran, outputs["verdict"]) == (0, [], "error")
