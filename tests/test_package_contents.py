"""ciwf.package_contents: the deny list, the allow globs, the modes, and what each lister reads and runs.

The real cargo, npm and uv run against fixtures/package-contents in self-test.yml (the static-checks cases) and
self-test-publish.yml; here their output is stubbed through `package_contents.tool`.
"""

import io
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import ClassVar

import pytest
from ciwf import package_contents as pc
from ciwf.gha import CiwfError

REPO = Path(__file__).resolve().parent.parent


def write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tar_gz(path: Path, names: list[str], links: dict[str, tuple[bytes, str]] | None = None) -> Path:
    """A gzipped tar of one-byte files, plus `links`: member name -> (tarfile.SYMTYPE or LNKTYPE, target)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        for name, (kind, target) in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            tar.addfile(info)
    return path


def wheel(path: Path, names: list[str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name in names:
            zf.writestr(name, "x")
    return path


@pytest.fixture
def run(tmp_path, monkeypatch):
    """The step environment in tmp_path: `run.outputs()` reads GITHUB_OUTPUT, `run.summary()` the job summary,
    and `run.tools` sets what each stubbed command prints (a key is the command's first two words)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    for name in ("CIWF_MODE", "CIWF_ALLOW", "CIWF_PATHS", "CIWF_PLAN", "CIWF_PACKAGES", "CIWF_DIST_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    (tmp_path / "rt").mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "rt"))  # block mode packs here, never in the system temp
    monkeypatch.setattr(pc, "repo_root", lambda: repo)

    class Run:
        root = repo
        calls: ClassVar[list[tuple[list[str], Path]]] = []
        tools: ClassVar[dict[str, object]] = {}

        @staticmethod
        def outputs() -> dict[str, str]:
            path = tmp_path / "output"
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            return {key: value for key, _, value in (line.partition("=") for line in text.splitlines() if "=" in line)}

        @staticmethod
        def summary() -> str:
            path = tmp_path / "summary"
            return path.read_text(encoding="utf-8") if path.exists() else ""

    def fake(cmd: list[str], cwd: Path) -> str:
        Run.calls.append((cmd, Path(cwd)))
        answer = Run.tools[" ".join(cmd[:2])]
        return str(answer(cmd, Path(cwd)) if callable(answer) else answer)

    monkeypatch.setattr(pc, "tool", fake)
    return Run


def listing(files: list[str], name: str = "probe", ecosystem: str = "cargo", where: str = "crates/probe") -> pc.Listing:
    return pc.Listing(name=name, ecosystem=ecosystem, where=where, files=files)


# --- defaults --------------------------------------------------------------------------------


def test_an_unset_mode_is_off_and_runs_no_lister(run):
    write(run.root, "Cargo.toml", '[package]\nname = "probe"\n')
    assert pc.cmd_check() == 0
    assert run.calls == []
    assert run.outputs()["verdict"] == "off"


def test_an_unknown_mode_is_an_error(run, monkeypatch):
    monkeypatch.setenv("CIWF_MODE", "true")
    with pytest.raises(CiwfError, match="package-contents must be off, report or block, not 'true'"):
        pc.cmd_check()


# --- the deny list ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "ecosystem", "rule"),
    [
        (".pi/settings.json", "cargo", ".pi/"),
        (".github/workflows/ci.yml", "npm", ".github/"),
        ("sub/.claude/settings.json", "python", ".claude/"),
        ("AGENTS.md", "npm", "AGENTS.md"),
        ("Taskfile.yml", "cargo", "Taskfile.yml"),
        (".taskrc.yml", "cargo", ".taskrc*"),
        (".mise.toml", "npm", ".mise*"),
        ("renovate.json5", "npm", "renovate.json*"),
        (".gitignore", "python", ".gitignore"),
        ("tests/integration.rs", "cargo", "tests/"),
        ("src/x/__fuzz__/corpus/a", "cargo", "**/__fuzz__/**"),
        ("tests/a.test.js", "npm", None),
        ("src/tests/mod.rs", "cargo", None),
        ("src/lib.rs", "cargo", None),
        ("Cargo.toml.orig", "cargo", None),
        (".cargo_vcs_info.json", "cargo", None),
        ("tsconfig.base.json", "npm", None),
    ],
)
def test_the_deny_list(path, ecosystem, rule):
    found = pc.denied_by(path, ecosystem)
    assert (found.pattern if found else None) == rule


def test_the_root_gitignore_of_a_python_sdist_is_the_one_exception():
    """hatchling always writes the repository's .gitignore at the sdist root, even with only-include and exclude."""
    assert pc.denied_by(".gitignore", "python", sdist=True) is None
    assert getattr(pc.denied_by("src/pkg/.gitignore", "python", sdist=True), "pattern", None) == ".gitignore"
    for ecosystem in ("python", "npm", "cargo"):  # python without sdist: a wheel
        assert getattr(pc.denied_by(".gitignore", ecosystem), "pattern", None) == ".gitignore"


def test_publish_pypi_exempts_only_the_sdist_root_gitignore(run, monkeypatch):
    dist = run.root / "dist"
    dist.mkdir()
    tar_gz(dist / "probe-1.0.tar.gz", ["probe-1.0/.gitignore", "probe-1.0/src/probe/.gitignore"])
    wheel(dist / "probe-1.0-py3-none-any.whl", [".gitignore"])
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_DIST_DIR", "dist")
    assert pc.cmd_dists() == 1
    denied = {r["package"]: [d["path"] for d in r["denied"]] for r in json.loads(run.outputs()["results"])}
    assert denied == {"probe-1.0-py3-none-any.whl": [".gitignore"], "probe-1.0.tar.gz": ["src/probe/.gitignore"]}


def test_an_allow_glob_keeps_a_denied_path_out_of_the_findings():
    item = listing(["AGENTS.md", ".github/CODEOWNERS", ".pi/settings.json", "src/lib.rs"])
    allow = ["AGENTS.md", "crates/probe/.github/**"]
    assert [(path, rule.pattern) for path, rule in pc.findings(item, allow)] == [(".pi/settings.json", ".pi/")]


# --- modes and output ------------------------------------------------------------------------


def test_block_fails_and_names_each_denied_path_with_its_package_and_rule(run, capsys):
    write(run.root, "crates/probe/.pi/settings.json")  # an annotation points at a file that exists; CODEOWNERS does not
    item = listing(["Cargo.toml", ".pi/settings.json", ".github/CODEOWNERS", "src/lib.rs"])
    assert pc.report([item], "block", []) == 1
    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error")]
    assert len(errors) == 2
    assert errors[0].startswith("::error file=crates/probe/.pi/settings.json::cargo package probe would ship .pi/settings.json")
    assert "deny rule .pi/ " in errors[0]
    assert (
        errors[1].startswith("::error::cargo package probe would ship .github/CODEOWNERS") and "deny rule .github/ " in errors[1]
    )
    out = run.outputs()
    assert (out["verdict"], out["denied"]) == ("fail", "2")
    assert json.loads(out["results"]) == [
        {
            "package": "probe",
            "ecosystem": "cargo",
            "where": "crates/probe",
            "files": 4,
            "denied": [{"path": ".pi/settings.json", "rule": ".pi/"}, {"path": ".github/CODEOWNERS", "rule": ".github/"}],
        }
    ]
    assert "| probe | cargo | 4 | `.pi/settings.json`<br>`.github/CODEOWNERS` |" in run.summary()


def test_report_warns_per_denied_path_and_passes(run, capsys):
    assert pc.report([listing([".pi/settings.json"])], "report", []) == 0
    assert capsys.readouterr().out.count("::warning") == 1
    assert run.outputs()["verdict"] == "warn"


def test_a_clean_package_passes_block(run):
    assert pc.report([listing(["Cargo.toml", "src/lib.rs"])], "block", []) == 0
    assert (run.outputs()["verdict"], run.outputs()["denied"]) == ("pass", "0")


def test_a_lister_error_fails_block_and_only_warns_in_report(run, capsys):
    broken = pc.Listing(name="probe", ecosystem="cargo", where="crates/probe", error="cargo is not on PATH")
    assert pc.report([broken], "report", []) == 0
    assert "::warning::cargo package probe: cargo is not on PATH" in capsys.readouterr().out
    assert pc.report([broken], "block", []) == 1
    assert run.outputs()["verdict"] == "error"


# --- what each lister runs -------------------------------------------------------------------


def test_cargo_lists_each_publishable_member_under_the_path_and_skips_publish_false(run, monkeypatch, capsys):
    write(run.root, "Cargo.toml", "[workspace]\n")
    meta = {
        "packages": [
            {"name": "keep", "publish": None, "manifest_path": str(run.root / "crates/keep/Cargo.toml")},
            {"name": "private", "publish": [], "manifest_path": str(run.root / "crates/private/Cargo.toml")},
            {"name": "outside", "publish": None, "manifest_path": str(run.root.parent / "other/Cargo.toml")},
        ]
    }
    run.tools = {"cargo metadata": json.dumps(meta), "cargo package": "Cargo.toml\n.pi/settings.json\nsrc/lib.rs\n"}
    monkeypatch.setenv("CIWF_MODE", "report")
    assert pc.cmd_check() == 0
    assert [c for c, _ in run.calls][1] == ["cargo", "package", "--list", "--allow-dirty", "-p", "keep"]
    assert len(run.calls) == 2
    assert "private: publish = false; skipped" in capsys.readouterr().out
    assert [(r["package"], r["where"], r["files"]) for r in json.loads(run.outputs()["results"])] == [("keep", "crates/keep", 3)]


def test_npm_lists_the_root_and_its_workspaces_but_no_private_package(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root", "private": True, "workspaces": ["packages/*"]}))
    write(run.root, "packages/web/package.json", json.dumps({"name": "web"}))
    write(run.root, "packages/tool/package.json", json.dumps({"name": "tool", "private": True}))
    run.tools = {"npm pack": json.dumps([{"name": "web", "files": [{"path": "index.js"}, {"path": ".claude/x.json"}]}])}
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    assert run.calls == [(["npm", "pack", "--dry-run", "--json", "--ignore-scripts"], run.root / "packages/web")]
    assert json.loads(run.outputs()["results"])[0]["denied"] == [{"path": ".claude/x.json", "rule": ".claude/"}]


def test_pnpm_workspace_packages_are_read(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root", "private": True}))
    write(
        run.root,
        "pnpm-workspace.yaml",
        "# monorepo\npackages:\n  - 'libs/*'\n  - \"!libs/skip\"\nonlyBuiltDependencies:\n  - esbuild\n",
    )
    write(run.root, "libs/a/package.json", json.dumps({"name": "a"}))
    write(run.root, "libs/skip/package.json", json.dumps({"name": "skip"}))
    run.tools = {"npm pack": json.dumps([{"name": "a", "files": [{"path": "index.js"}]}])}
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 0
    assert [cwd for _, cwd in run.calls] == [run.root / "libs/a"]


def test_python_builds_each_project_with_a_build_system_and_deletes_the_archives(run, monkeypatch):
    build = '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
    write(run.root, "pyproject.toml", '[project]\nname = "top"\n' + build + '[tool.uv.workspace]\nmembers = ["libs/*"]\n')
    write(run.root, "libs/sub/pyproject.toml", '[project]\nname = "sub"\n' + build)
    write(run.root, "libs/plain/pyproject.toml", '[project]\nname = "plain"\n')
    out_dirs = []

    def uv_build(cmd: list[str], cwd: Path) -> str:
        out = Path(cmd[cmd.index("--out-dir") + 1])
        out_dirs.append(out)
        tar_gz(out / f"{cwd.name}-1.0.tar.gz", [f"{cwd.name}-1.0/pyproject.toml", f"{cwd.name}-1.0/AGENTS.md"])
        wheel(out / f"{cwd.name}-1.0-py3-none-any.whl", [f"{cwd.name}/__init__.py", f"{cwd.name}-1.0.dist-info/METADATA"])
        return ""

    run.tools = {"uv build": uv_build}
    monkeypatch.setenv("CIWF_MODE", "report")
    assert pc.cmd_check() == 0
    results = json.loads(run.outputs()["results"])
    assert [(r["package"], r["where"], r["files"]) for r in results] == [
        ("top (sdist)", ".", 2),
        ("top (wheel)", ".", 2),
        ("sub (sdist)", "libs/sub", 2),
        ("sub (wheel)", "libs/sub", 2),
    ]
    assert results[0]["denied"] == [{"path": "AGENTS.md", "rule": "AGENTS.md"}]
    assert out_dirs and not any(d.exists() for d in out_dirs)


def test_paths_restrict_the_check_to_those_directories(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root"}))
    write(run.root, "packages/web/package.json", json.dumps({"name": "web"}))
    run.tools = {"npm pack": json.dumps([{"name": "web", "files": [{"path": "index.js"}]}])}
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PATHS", "packages/web")
    assert pc.cmd_check() == 0
    assert [cwd for _, cwd in run.calls] == [run.root / "packages/web"]
    monkeypatch.setenv("CIWF_PATHS", "../elsewhere")
    with pytest.raises(CiwfError, match="inside the repository"):
        pc.cmd_check()


def test_publish_crates_lists_only_the_planned_crates(run, monkeypatch):
    meta = {"packages": [{"name": n, "publish": None, "manifest_path": str(run.root / n / "Cargo.toml")} for n in ("a", "b")]}
    run.tools = {"cargo metadata": json.dumps(meta), "cargo package": "Cargo.toml\nsrc/lib.rs\n"}
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PLAN", '["b"]')
    assert pc.cmd_crates() == 0
    assert [c[-1] for c, _ in run.calls[1:]] == ["b"]


def test_publish_npm_reads_a_tarball_without_running_npm(run, monkeypatch):
    tar_gz(run.root / "web-1.0.0.tgz", ["package/package.json", "package/.github/CODEOWNERS"])
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PACKAGES", "web-1.0.0.tgz\n")
    assert pc.cmd_npm() == 1
    assert run.calls == []
    assert json.loads(run.outputs()["results"])[0]["denied"] == [{"path": ".github/CODEOWNERS", "rule": ".github/"}]


def test_publish_pypi_lists_the_archives_in_the_dist_dir(run, monkeypatch):
    dist = run.root / "dist"
    dist.mkdir()
    tar_gz(dist / "probe-1.0.tar.gz", ["probe-1.0/pyproject.toml", "probe-1.0/.claude/settings.json"])
    wheel(dist / "probe-1.0-py3-none-any.whl", ["probe/__init__.py"])
    write(dist, "BUILD-SHA256SUMS")
    monkeypatch.setenv("CIWF_MODE", "report")
    monkeypatch.setenv("CIWF_DIST_DIR", "dist")
    assert pc.cmd_dists() == 0
    results = json.loads(run.outputs()["results"])
    assert [(r["package"], r["files"]) for r in results] == [("probe-1.0-py3-none-any.whl", 1), ("probe-1.0.tar.gz", 2)]
    assert run.outputs()["denied"] == "1"


def test_off_in_a_publish_action_lists_nothing(run, monkeypatch):
    monkeypatch.setenv("CIWF_MODE", "off")
    monkeypatch.setenv("CIWF_PLAN", '["a"]')
    assert pc.cmd_crates() == 0
    assert run.calls == []
    assert run.outputs() == {"verdict": "off", "denied": "0", "results": "[]"}


# --- review round 1: default report mode never fails an existing publish ------------------------------


def test_publish_npm_reads_a_tar_gz_file_as_a_tarball_in_report_mode(run, monkeypatch):
    """registry.package_json takes .tgz and .tar.gz files; report mode (the default) must read both."""
    tar_gz(run.root / "web-1.0.0.tar.gz", ["package/package.json", "package/AGENTS.md"])
    monkeypatch.setenv("CIWF_MODE", "report")
    monkeypatch.setenv("CIWF_PACKAGES", "web-1.0.0.tar.gz")
    assert pc.cmd_npm() == 0
    assert run.calls == []
    assert json.loads(run.outputs()["results"])[0]["denied"] == [{"path": "AGENTS.md", "rule": "AGENTS.md"}]


def test_publish_npm_lists_a_directory_outside_the_checkout(run, monkeypatch, tmp_path, capsys):
    """A package staged under RUNNER_TEMP has no repository path: it is listed by its absolute path, unannotated."""
    staged = tmp_path / "runner-temp" / "pkg"
    write(staged, "package.json", json.dumps({"name": "web"}))
    write(staged, "AGENTS.md")
    run.tools = {"npm pack": json.dumps([{"name": "web", "files": [{"path": "index.js"}, {"path": "AGENTS.md"}]}])}
    monkeypatch.setenv("CIWF_MODE", "report")
    monkeypatch.setenv("CIWF_PACKAGES", str(staged))
    assert pc.cmd_npm() == 0
    (result,) = json.loads(run.outputs()["results"])
    assert (result["where"], result["denied"]) == (str(staged.resolve()), [{"path": "AGENTS.md", "rule": "AGENTS.md"}])
    assert "::warning::npm package web would ship AGENTS.md" in capsys.readouterr().out


@pytest.mark.parametrize("message", ["lister bug", ""])  # RuntimeError() has no message, yet is an error
@pytest.mark.parametrize("command", ["check", "crates", "npm", "dists"])
def test_a_lister_crash_warns_in_report_mode_and_fails_only_block(run, monkeypatch, capsys, command, message):
    write(run.root, "Cargo.toml", "[package]\n")
    write(run.root, "package.json", json.dumps({"name": "web"}))
    write(run.root, "pyproject.toml", "[build-system]\n")
    tar_gz(run.root / "web.tgz", ["package/package.json"])
    tar_gz(run.root / "dist" / "probe-1.0.tar.gz", ["probe-1.0/PKG-INFO"])
    metadata = {"packages": [{"name": "probe", "manifest_path": str(run.root / "Cargo.toml")}]}

    def crash(cmd=None, *_args, **_kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["cargo", "metadata"]:
            return json.dumps(metadata)  # the lister itself crashes, past discovery
        raise RuntimeError(message) if message else RuntimeError()

    monkeypatch.setattr(pc, "tool", crash)
    monkeypatch.setattr(pc, "archive_files", crash)
    monkeypatch.setenv("CIWF_PLAN", '["probe"]')
    monkeypatch.setenv("CIWF_PACKAGES", "web.tgz\n.")
    monkeypatch.setenv("CIWF_DIST_DIR", "dist")
    cmd = getattr(pc, f"cmd_{command}")
    monkeypatch.setenv("CIWF_MODE", "report")
    assert cmd() == 0
    assert run.outputs()["verdict"] == "error"
    results = json.loads(run.outputs()["results"])
    assert results and all((message or "RuntimeError") in r.get("error", "") for r in results), results
    assert (message or "RuntimeError") in capsys.readouterr().out
    monkeypatch.setenv("CIWF_MODE", "block")
    assert cmd() == 1


def test_tar_links_are_listed_without_following_them(run, monkeypatch):
    dist = run.root / "dist"
    links = {
        "probe-1.0/AGENTS.md": (tarfile.SYMTYPE, "README.md"),
        "probe-1.0/.github/x": (tarfile.LNKTYPE, "probe-1.0/README.md"),
    }
    tar_gz(dist / "probe-1.0.tar.gz", ["probe-1.0/README.md"], links)
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_DIST_DIR", "dist")
    assert pc.cmd_dists() == 1
    (result,) = json.loads(run.outputs()["results"])
    assert result["files"] == 3 and [d["path"] for d in result["denied"]] == ["AGENTS.md", ".github/x"]


def test_npm_workspaces_expand_braces(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root", "private": True, "workspaces": ["packages/{web,cli}"]}))
    for name in ("web", "cli", "other"):
        write(run.root, f"packages/{name}/package.json", json.dumps({"name": name}))
    run.tools = {"npm pack": lambda cmd, cwd: json.dumps([{"name": cwd.name, "files": [{"path": ".claude/x"}]}])}
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    assert sorted(r["package"] for r in json.loads(run.outputs()["results"])) == ["cli", "web"]


def test_pnpm_flow_list_entries_keep_their_braces(run, monkeypatch):
    assert pc.pnpm_packages("packages: ['libs/core', 'libs/{web,cli}']\n") == ["libs/core", "libs/{web,cli}"]
    write(run.root, "package.json", json.dumps({"name": "root", "private": True}))
    write(run.root, "pnpm-workspace.yaml", "packages: ['libs/core', \"libs/{web,cli}\"]\n")
    for name in ("core", "web", "cli"):
        write(run.root, f"libs/{name}/package.json", json.dumps({"name": name}))
    assert [d.name for d in pc.npm_dirs(run.root)[1:]] == ["core", "web", "cli"]


@pytest.mark.parametrize(
    ("pattern", "expanded"),
    [
        ("libs/pkg-{1..2}", ["libs/pkg-1", "libs/pkg-2"]),
        ("v{3..1}", ["v3", "v2", "v1"]),
        ("n{01..03..2}", ["n01", "n03"]),
        ("{a..c}", ["a", "b", "c"]),
        ("x{1..2}{a,b}", ["x1a", "x1b", "x2a", "x2b"]),
        ("{only}", ["{only}"]),
    ],
)
def test_brace_ranges_expand_as_npm_does(pattern, expanded):
    assert pc.expand_braces(pattern) == expanded


def test_npm_workspaces_with_a_numeric_range_list_each_member(run, monkeypatch):
    """npm 11.19.1 enumerates ["libs/core", "libs/pkg-{1..2}"] as core, pkg-1 and pkg-2."""
    write(run.root, "package.json", json.dumps({"name": "root", "private": True, "workspaces": ["libs/core", "libs/pkg-{1..2}"]}))
    for name in ("core", "pkg-1", "pkg-2", "pkg-3"):
        write(run.root, f"libs/{name}/package.json", json.dumps({"name": name}))
    assert [d.name for d in pc.npm_dirs(run.root)[1:]] == ["core", "pkg-1", "pkg-2"]


def test_a_workspace_pattern_that_matches_nothing_is_an_error_even_when_others_match(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root", "private": True, "workspaces": ["libs/core", "apps/*"]}))
    write(run.root, "libs/core/package.json", json.dumps({"name": "core"}))
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    (result,) = json.loads(run.outputs()["results"])
    assert "workspaces ['apps/*'] match no package.json" in result["error"]


def test_declared_workspaces_that_resolve_to_no_package_are_an_error(run, monkeypatch):
    write(run.root, "package.json", json.dumps({"name": "root", "private": True, "workspaces": ["packages/*"]}))
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    (result,) = json.loads(run.outputs()["results"])
    assert "workspaces ['packages/*'] match no package.json" in result["error"]


def test_check_with_no_publishable_package_fails_block_and_warns_report(run, monkeypatch, capsys):
    write(run.root, "packages/web/package.json", json.dumps({"name": "web"}))  # not a workspace of a root manifest
    monkeypatch.setenv("CIWF_MODE", "report")
    assert pc.cmd_check() == 0
    assert (
        "::warning::no publishable package at .; set package-contents-paths to the package directories" in capsys.readouterr().out
    )
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    assert run.outputs()["verdict"] == "empty"


def unpublishable_repo(run, crates: dict[str, str]) -> None:
    """A Cargo workspace whose crates all set publish = false, and a private package.json at the root."""
    write(run.root, "Cargo.toml", "[workspace]\n")
    packages = [{"name": n, "publish": [], "manifest_path": str(run.root / d / "Cargo.toml")} for n, d in crates.items()]
    run.tools = {"cargo metadata": json.dumps({"packages": packages})}
    write(run.root, "package.json", json.dumps({"name": "web", "private": True}))


@pytest.mark.parametrize("mode", ["report", "block"])
def test_check_passes_with_a_notice_when_every_package_is_unpublishable(run, monkeypatch, capsys, mode):
    """Nothing can ship, so there is nothing to check: a fresh render whose packages are all publish = false or
    private passes in every mode."""
    unpublishable_repo(run, {"demo-rust": "."})
    monkeypatch.setenv("CIWF_MODE", mode)
    assert pc.cmd_check() == 0
    out = capsys.readouterr().out
    assert "::notice::no publishable package: demo-rust (publish = false), web (private)" in out
    assert "::error::" not in out and "::warning::" not in out
    assert run.outputs()["verdict"] == "empty"


def test_check_passes_on_a_cargo_workspace_whose_members_are_all_unpublishable(run, monkeypatch, capsys):
    unpublishable_repo(run, {"cli": "crates/cli", "core": "crates/core"})
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 0
    assert "::notice::no publishable package: cli (publish = false), core (publish = false), web (private)" in (
        capsys.readouterr().out
    )


def test_check_with_no_manifest_at_all_still_fails_block(run, monkeypatch, capsys):
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 1
    assert "::error::no publishable package at ." in capsys.readouterr().out
    assert run.outputs()["verdict"] == "empty"


def test_check_lists_the_publishable_package_beside_an_unpublishable_one(run, monkeypatch, capsys):
    unpublishable_repo(run, {"demo-rust": "."})
    write(run.root, "package.json", json.dumps({"name": "web"}))
    run.tools["npm pack"] = json.dumps([{"name": "web", "files": [{"path": "index.js"}]}])
    monkeypatch.setenv("CIWF_MODE", "block")
    assert pc.cmd_check() == 0
    assert [r["package"] for r in json.loads(run.outputs()["results"])] == ["web"]
    assert run.outputs()["verdict"] == "pass"
    assert "no publishable package" not in capsys.readouterr().out


@pytest.mark.parametrize(("mode", "code", "level"), [("block", 1, "error"), ("report", 0, "warning")])
def test_a_skip_in_one_path_does_not_hide_another_path_with_no_manifest(run, monkeypatch, capsys, mode, code, level):
    """private-app is private (nothing to ship there), but `empty` holds no manifest: a misconfigured path."""
    write(run.root, "private-app/package.json", json.dumps({"name": "private-app", "private": True}))
    (run.root / "empty").mkdir()
    monkeypatch.setenv("CIWF_MODE", mode)
    monkeypatch.setenv("CIWF_PATHS", "private-app empty")
    assert pc.cmd_check() == code
    out = capsys.readouterr().out
    assert f"::{level}::no publishable package at empty; set package-contents-paths to the package directories" in out
    assert "::notice::no publishable package: private-app (private)" in out
    assert run.outputs()["verdict"] == "empty"


@pytest.mark.parametrize(("mode", "code", "level"), [("block", 1, "error"), ("report", 0, "warning")])
def test_a_listed_package_does_not_hide_another_path_with_no_manifest(run, monkeypatch, capsys, mode, code, level):
    """web lists cleanly, so its verdict alone is pass; the empty path makes it empty, and block fails."""
    write(run.root, "web/package.json", json.dumps({"name": "web"}))
    (run.root / "empty").mkdir()
    run.tools = {"npm pack": json.dumps([{"name": "web", "files": [{"path": "index.js"}]}])}
    monkeypatch.setenv("CIWF_MODE", mode)
    monkeypatch.setenv("CIWF_PATHS", "web empty")
    assert pc.cmd_check() == code
    assert f"::{level}::no publishable package at empty; set" in capsys.readouterr().out
    assert [r["package"] for r in json.loads(run.outputs()["results"])] == ["web"]
    assert run.outputs()["verdict"] == "empty"


def test_an_empty_publish_plan_stays_a_notice_in_block_mode(run, monkeypatch, capsys):
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PLAN", "[]")
    assert pc.cmd_crates() == 0
    assert "::notice::" in capsys.readouterr().out


def test_block_packs_each_directory_with_its_scripts_and_hands_publish_that_tarball(run, monkeypatch, tmp_path):
    write(run.root, "web/package.json", json.dumps({"name": "web"}))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    def pack(cmd: list[str], cwd: Path) -> str:
        dest = Path(cmd[cmd.index("--pack-destination") + 1])
        tar_gz(dest / "web-1.0.0.tgz", ["package/package.json", "package/AGENTS.md"])  # a prepack script wrote AGENTS.md
        return json.dumps([{"name": "web", "filename": "web-1.0.0.tgz", "files": [{"path": "package.json"}]}])

    run.tools = {"npm pack": pack}
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PACKAGES", "web")
    assert pc.cmd_npm() == 1  # the tarball, not npm's file list, is what is checked
    ((cmd, _),) = run.calls
    assert cmd[:3] == ["npm", "pack", "--json"] and "--ignore-scripts" not in cmd and "--dry-run" not in cmd
    packed = json.loads(run.outputs()["packed"])
    assert list(packed) == ["web"] and Path(packed["web"]).name == "web-1.0.0.tgz" and Path(packed["web"]).is_file()


def test_block_packs_each_input_into_its_own_directory_so_same_named_tarballs_never_collide(run, monkeypatch):
    """@acme/widget and acme-widget 1.0.0 both pack to acme-widget-1.0.0.tgz."""
    for folder, name in (("a", "@acme/widget"), ("b", "acme-widget")):
        write(run.root, f"{folder}/package.json", json.dumps({"name": name, "version": "1.0.0"}))

    def pack(cmd: list[str], cwd: Path) -> str:
        dest = Path(cmd[cmd.index("--pack-destination") + 1])
        manifest = (cwd / "package.json").read_bytes()
        with tarfile.open(dest / "acme-widget-1.0.0.tgz", "w:gz") as tar:
            info = tarfile.TarInfo("package/package.json")
            info.size = len(manifest)
            tar.addfile(info, io.BytesIO(manifest))
        return json.dumps([{"name": json.loads(manifest)["name"], "filename": "acme-widget-1.0.0.tgz", "files": []}])

    run.tools = {"npm pack": pack}
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PACKAGES", "a\nb")
    assert pc.cmd_npm() == 0
    packed = json.loads(run.outputs()["packed"])
    assert packed["a"] != packed["b"]
    for entry in ("a", "b"):
        with tarfile.open(packed[entry]) as tar:
            member = tar.extractfile("package/package.json")
            assert member is not None
            assert json.loads(member.read())["name"] == json.loads((run.root / entry / "package.json").read_text())["name"]


def test_block_with_only_tarballs_allocates_no_pack_directory(run, monkeypatch, tmp_path):
    tar_gz(run.root / "web.tgz", ["package/package.json"])
    write(run.root, "private/package.json", json.dumps({"name": "p", "private": True}))
    monkeypatch.setenv("CIWF_MODE", "block")
    monkeypatch.setenv("CIWF_PACKAGES", "web.tgz\nprivate")
    assert pc.cmd_npm() == 0
    assert list((tmp_path / "rt").iterdir()) == []


def test_report_mode_packs_nothing_so_publish_is_unchanged(run, monkeypatch):
    write(run.root, "web/package.json", json.dumps({"name": "web"}))
    run.tools = {"npm pack": json.dumps([{"name": "web", "files": [{"path": "index.js"}]}])}
    monkeypatch.setenv("CIWF_MODE", "report")
    monkeypatch.setenv("CIWF_PACKAGES", "web")
    assert pc.cmd_npm() == 0
    assert run.calls[0][0] == ["npm", "pack", "--dry-run", "--json", "--ignore-scripts"]
    assert run.outputs()["packed"] == "{}"


@pytest.mark.skipif(shutil.which("task") is None, reason="Task is not installed")
def test_the_task_installs_into_its_own_bin_whatever_uv_tool_bin_dir_says(tmp_path):
    """Task 3.55.0 lets an inherited variable beat `env:`; the install sets uv's directories inline instead, so the
    executable lands in the bin the task then runs."""
    cache = tmp_path / "cache"
    env = {**os.environ, "XDG_CACHE_HOME": str(cache), "UV_TOOL_BIN_DIR": str(tmp_path / "elsewhere")}
    env.pop("CIWF_PACKAGE_CONTENTS", None)
    proc = subprocess.run(["task", "--dry", "-t", str(REPO / "taskfiles/package.yml"), "package:contents"],
                          env=env, capture_output=True, text=True, check=False, cwd=tmp_path)  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    lines = (proc.stdout + proc.stderr).splitlines()
    install = next(line for line in lines if "uv tool install" in line)
    runs = next(line for line in lines if "bin/ciwf-package-contents" in line and "uv tool install" not in line)
    bin_dir = runs.split("task: [package:contents] ")[-1].split()[0].strip("\"'").rsplit("/", 1)[0]
    assert f"UV_TOOL_BIN_DIR={bin_dir} " in install.replace("'", "")
