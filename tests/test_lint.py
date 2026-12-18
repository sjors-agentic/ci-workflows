from ciwf import lint


def cfg(root, languages, **over) -> dict:
    base = {
        "root": str(root),
        "languages": languages,
        "event": "push",
        "base_sha": "",
        "recipe": "",
        "recipe_listed": False,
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


def test_a_listed_recipe_replaces_biome_and_the_other_built_ins(tmp_path):
    checks = lint.plan_checks(cfg(tmp_path, ["js"], recipe="lint", recipe_listed=True), ["package.json"])
    assert [c["name"] for c in checks] == ["just lint"]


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
