"""ciwf.package_contents: the deny list, the allow globs, the modes, and what each lister reads and runs.

The real cargo, npm and uv run against fixtures/package-contents in self-test.yml (the static-checks cases) and
self-test-publish.yml; here their output is stubbed through `package_contents.tool`.
"""

import io
import json
import tarfile
import zipfile
from pathlib import Path
from typing import ClassVar

import pytest
import yaml
from ciwf import package_contents as pc
from ciwf.gha import CiwfError

REPO = Path(__file__).resolve().parent.parent


def write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tar_gz(path: Path, names: list[str]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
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


def test_the_ci_check_is_off_by_default_and_the_publish_actions_report():
    """The versioning policy: a default that can fail a passing caller is a major (docs/README.md). v3.8.0 ships
    the CI check off and the publish actions in report mode; v4.0.0 makes the publish actions block."""
    static = yaml.safe_load((REPO / ".github/workflows/static-checks.yml").read_text(encoding="utf-8"))
    assert static[True]["workflow_call"]["inputs"]["package-contents"]["default"] == "off"
    for name in ("publish-crates", "publish-npm", "publish-pypi"):
        action = yaml.safe_load((REPO / "actions" / name / "action.yml").read_text(encoding="utf-8"))
        assert action["inputs"]["package-contents"]["default"] == "report", name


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
