import json

import pytest
from ciwf import typecheck


def write(root, files: dict[str, str]) -> list[str]:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return list(files)


def test_jsonc_drops_comments_and_trailing_commas_but_not_strings():
    text = '{\n  // c\n  "a": "http://x", /* b */\n  "b": [1, 2,],\n}\n'
    assert typecheck.jsonc(text) == {"a": "http://x", "b": [1, 2]}


def test_a_solution_config_runs_tsc_build_and_skips_its_references(tmp_path):
    files = write(
        tmp_path,
        {
            "package-lock.json": "{}",
            "tsconfig.json": '{"files": [], "references": [{"path": "./app"}]}',
            "app/tsconfig.json": "{}",
        },
    )
    checks, _ = typecheck.plan_ts(str(tmp_path), files)
    assert [(c["name"], c["cmd"][-1]) for c in checks] == [("js-install", "--prefer-offline"), ("tsc", "-b")]


def test_a_plain_project_runs_tsc_noemit_and_vue_tsc_for_vue_files(tmp_path):
    files = write(tmp_path, {"web/package-lock.json": "{}", "web/tsconfig.json": "{}", "web/src/App.vue": ""})
    checks, _ = typecheck.plan_ts(str(tmp_path), files)
    assert [c["name"] for c in checks] == ["js-install", "tsc", "vue-tsc"]
    assert checks[1]["cmd"][-3:] == ["--noEmit", "-p", "tsconfig.json"]


def test_the_package_typecheck_script_wins_with_its_package_manager(tmp_path):
    files = write(
        tmp_path,
        {"pnpm-lock.yaml": "", "tsconfig.json": "{}", "package.json": json.dumps({"scripts": {"typecheck": "tsc -b"}})},
    )
    checks, _ = typecheck.plan_ts(str(tmp_path), files)
    assert checks[-1]["cmd"] == ["pnpm", "run", "typecheck"]


@pytest.mark.parametrize(
    ("script", "refused"),
    [
        ("tsc --noEmit", True),
        ("tsc --noEmit -p tsconfig.json", True),
        ('tsc --noEmit -p "tsconfig.json"', True),
        ("tsc -b", False),
        ("tsc --noEmit -p app", False),
    ],
)
def test_tsc_noemit_on_a_solution_config_is_refused(tmp_path, script, refused):
    files = write(
        tmp_path,
        {
            "package-lock.json": "{}",
            "package.json": json.dumps({"scripts": {"typecheck": script}}),
            "tsconfig.json": '{"files": [], "references": [{"path": "./app"}]}',
            "app/tsconfig.json": "{}",
        },
    )
    checks, _ = typecheck.plan_ts(str(tmp_path), files)
    assert ("refuse" in checks[-1]) is refused


def test_no_tsconfig_is_not_run():
    assert typecheck.plan_ts(".", ["index.js"]) == ([], "no tsconfig.json")


@pytest.mark.parametrize(
    ("files", "want"),
    [
        ({"pyproject.toml": "[tool.pyright]\n"}, {"pyright": True}),
        ({"pyrightconfig.json": "{}"}, {"pyright": True}),
        ({"pyproject.toml": '[tool.mypy]\nfiles = ["src"]\n'}, {"mypy": True}),
        ({"mypy.ini": "[mypy]\nstrict = True\n"}, {"mypy": False}),
        ({"pyproject.toml": "[tool.ruff]\n"}, {}),
    ],
)
def test_python_checkers_from_configuration(tmp_path, files, want):
    write(tmp_path, files)
    assert typecheck.python_checkers(str(tmp_path)) == want


def test_python_uses_the_locked_checker_or_the_pin(tmp_path):
    write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pyright]\n\n[tool.mypy]\nstrict = true\n\n[tool.uv.workspace]\nmembers = []\n",
            "uv.lock": 'version = 1\n\n[[package]]\nname = "pyright"\n',
        },
    )
    checks, _ = typecheck.plan_python(str(tmp_path), {"pyright": "1.1.414", "mypy": "2.5.0"})
    assert [c["cmd"] for c in checks] == [
        ["uv", "sync", "--locked", "--all-packages"],
        ["uv", "run", "--locked", "pyright"],
        ["uv", "run", "--locked", "--with", "mypy==2.5.0", "mypy", "."],
    ]


def test_unconfigured_python_is_not_run(tmp_path):
    assert typecheck.plan_python(str(tmp_path), {"pyright": "1", "mypy": "1"})[0] == []


def test_rust_is_covered_when_clippy_ran():
    assert typecheck.plan_rust(".", ["Cargo.toml"], covered=True) == ([], "covered by clippy (lang part)")


def test_rust_runs_cargo_check_per_workspace(tmp_path):
    write(tmp_path, {"Cargo.lock": ""})
    meta = lambda _m: {"workspace_root": str(tmp_path)}
    checks, _ = typecheck.plan_rust(str(tmp_path), ["Cargo.toml"], covered=False, metadata=meta)
    assert checks[0]["cmd"] == ["cargo", "check", "--workspace", "--all-targets", "--locked"]


def test_go_runs_build_then_vet_per_module_or_the_work_pattern():
    checks, _ = typecheck.plan_go(".", ["a/go.mod", "b/go.mod"])
    assert [(c["name"], c["cwd"]) for c in checks] == [("go-build", "a"), ("go-vet", "a"), ("go-build", "b"), ("go-vet", "b")]
    checks, _ = typecheck.plan_go(".", ["go.work", "a/go.mod"])
    assert [c["cmd"] for c in checks] == [["go", "build", "work"], ["go", "vet", "work"]]


@pytest.mark.parametrize(
    ("path", "head", "want"),
    [
        ("x", "#!/usr/bin/env bash\n", "bash"),
        ("x", "#!/usr/bin/env -S zsh -f\n", "zsh"),
        ("x", "#!/bin/sh\n", "sh"),
        ("x.sh", "echo\n", "sh"),
        ("x.sh", "#!/usr/bin/env python3\n", None),
        ("x.py", "print()\n", None),
    ],
)
def test_shell_of(path, head, want):
    assert typecheck.shell_of(path, head) == want


def test_a_refusal_fails_without_running_and_other_checks_still_run():
    ran = []

    def runner(cmd, cwd):
        ran.append(cmd)
        return 1

    checks = [typecheck.refusal("typecheck-script", ".", "vacuous"), typecheck.check("tsc", ["tsc"], ".")]
    results = typecheck.run_checks(checks, runner)
    assert ran == [["tsc"]] and {k: v["status"] for k, v in results.items()} == {"typecheck-script": "fail", "tsc": "fail"}


def test_shell_with_no_scripts_records_nothing_but_python_without_a_checker_is_not_run():
    assert typecheck.language_result("shell", [], "no shell scripts", False) is None
    result = typecheck.language_result("python", [], "no config", False)
    assert result is not None and result["status"] == "not-run"


@pytest.mark.parametrize(
    ("entries", "required", "want"),
    [
        ({"python": {"status": "not-run"}}, False, "not-run"),
        ({"python": {"status": "not-run"}}, True, "fail"),
        ({"rust": {"status": "covered"}, "python": {"status": "not-run"}}, False, "pass"),
        ({"ts": {"status": "pass"}, "go": {"status": "error"}}, False, "error"),
        ({}, False, "empty"),
    ],
)
def test_merge(entries, required, want):
    assert typecheck.merge(entries, required)["status"] == want


def test_framework_checkers_run_beside_a_script_that_does_not_call_them(tmp_path):
    files = write(
        tmp_path,
        {
            "package-lock.json": "{}",
            "tsconfig.json": "{}",
            "package.json": json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}),
            "src/App.vue": "",
            "astro.config.mjs": "",
        },
    )
    names = [c["name"] for c in typecheck.plan_ts(str(tmp_path), files)[0]]
    assert names == ["js-install", "typecheck-script", "vue-tsc", "astro-check"]
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"typecheck": "astro sync && tsc --noEmit"}}))
    names = [c["name"] for c in typecheck.plan_ts(str(tmp_path), files)[0]]
    assert names == ["js-install", "typecheck-script", "vue-tsc", "astro-check"]  # astro sync checks nothing
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"typecheck": "vue-tsc --noEmit && astro check"}}))
    names = [c["name"] for c in typecheck.plan_ts(str(tmp_path), files)[0]]
    assert names == ["js-install", "typecheck-script"]


def test_rust_refuses_to_compile_when_the_target_guard_fails():
    def guard(roots):
        raise typecheck.CiwfError("target outside")

    meta = lambda _m: {"workspace_root": "/ws"}
    checks, _ = typecheck.plan_rust("/ws", ["Cargo.toml"], covered=False, metadata=meta, guard=guard)
    assert [(c["name"], c.get("refuse")) for c in checks] == [("cargo-target-dir", "target outside")]
