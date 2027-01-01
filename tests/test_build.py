import gzip
import io
import json
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml
from ciwf import build, build_matrix
from ciwf.gha import CiwfError

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "build"


def cargo_works() -> bool:
    try:
        return subprocess.run(["cargo", "--version"], capture_output=True, check=False).returncode == 0
    except OSError:
        return False


@pytest.mark.parametrize(
    ("mode", "target", "want"),
    [
        ("auto", "x86_64-unknown-linux-gnu", "tar.gz"),
        ("auto", "aarch64-apple-darwin", "tar.gz"),
        ("auto", "x86_64-pc-windows-msvc", "zip"),
        ("zip", "x86_64-unknown-linux-gnu", "zip"),
        ("none", "x86_64-pc-windows-msvc", "none"),
    ],
)
def test_archive_format(mode, target, want):
    assert build.archive_format(mode, target) == want


def test_archive_format_refuses_an_unknown_mode():
    with pytest.raises(CiwfError, match="archive must be"):
        build.archive_format("rar", "x")


def test_archive_stem():
    assert (
        build.archive_stem("slopvac", "0.3.0-rc.2", "x86_64-unknown-linux-gnu") == "slopvac-0.3.0-rc.2-x86_64-unknown-linux-gnu"
    )


@pytest.mark.parametrize(
    ("packages", "want"),
    [("--workspace", ["--workspace"]), ("", ["--workspace"]), ("a b", ["-p", "a", "-p", "b"]), ("a,b", ["-p", "a", "-p", "b"])],
)
def test_package_flags(packages, want):
    assert build.package_flags(packages) == want


def test_package_flags_refuse_other_flags():
    with pytest.raises(CiwfError, match="--workspace or package names"):
        build.package_flags("--exclude x")


@pytest.mark.parametrize(
    ("profile", "flags", "dirname"),
    [("release", ["--release"], "release"), ("dist", ["--profile", "dist"], "dist"), ("dev", ["--profile", "dev"], "debug")],
)
def test_profile_flags_and_dir(profile, flags, dirname):
    assert build.profile_flags(profile) == flags
    assert build.profile_dir(profile) == dirname


def test_cargo_command_has_locked_target_and_package_flags():
    assert build.cargo_cmd("cargo", "x86_64-unknown-linux-musl", "release", "a b", "tool", "x y") == [
        "cargo", "build", "--locked", "--release", "--target", "x86_64-unknown-linux-musl", "-p", "a", "-p", "b", "--bin", "tool", "--features", "x,y",
    ]  # fmt: skip


def test_cross_uses_the_same_arguments_as_cargo():
    assert build.cargo_cmd("cross", "t", "release", "--workspace", "", "")[0] == "cross"


def test_dist_command_ignores_profile_and_packages():
    assert build.cargo_cmd("dist", "t", "dist", "a", "", "f") == ["dist", "build", "--artifacts=local", "--target", "t"]


def test_maturin_bin_command():
    assert build.maturin_cmd("maturin-bin", "t", "release", Path("out"), False, "") == [
        "uvx", "--from", f"maturin=={build.MATURIN}", "maturin", "build", "--locked", "--release", "--target", "t", "--out", "out", "--bindings", "bin",
    ]  # fmt: skip


def test_maturin_abi3_with_zig_installs_the_zig_extra_and_leaves_bindings_to_pyproject():
    cmd = build.maturin_cmd("maturin-abi3", "t", "release", Path("out"), True, "")
    assert cmd[2] == f"maturin[zig]=={build.MATURIN}"
    assert "--zig" in cmd
    assert "--bindings" not in cmd


@pytest.mark.parametrize(
    ("target", "manylinux", "want"),
    [
        ("x86_64-unknown-linux-gnu", "2_28", ["--compatibility", "2_28"]),
        ("armv7-unknown-linux-gnueabihf", "2_28", ["--compatibility", "2_28"]),
        ("x86_64-unknown-linux-gnu", "", []),
        ("x86_64-unknown-linux-musl", "2_28", []),
        ("aarch64-apple-darwin", "2_28", []),
        ("x86_64-pc-windows-msvc", "2_28", []),
    ],
)
def test_manylinux_sets_the_compatibility_of_gnu_wheels_only(target, manylinux, want):
    cmd = build.maturin_cmd("maturin-abi3", target, "release", Path("out"), True, "", manylinux)
    assert (cmd[cmd.index("--compatibility") :][:2] if "--compatibility" in cmd else []) == want


def library_only_build(tmp_path, monkeypatch, ran=None, cwds=None, **env):
    """build_rust over a workspace with no bin target, with cargo, rustup and maturin faked. Returns the commands run."""
    ran = [] if ran is None else ran
    meta = {
        "target_directory": str(tmp_path / "target"),
        "workspace_members": ["lib 1"],
        "packages": [{"id": "lib 1", "name": "lib", "version": "1.0.0", "targets": [{"name": "lib", "kind": ["cdylib"]}]}],
    }

    def capture(cmd, cwd):
        ran.append(cmd)
        return json.dumps(meta) if cmd[:2] == ["cargo", "metadata"] else ""

    def must(cmd, cwd=None, env=None):
        ran.append(cmd)
        if cwds is not None:
            cwds[" ".join(cmd[:3])] = cwd
        if cmd[0] == "uvx":
            (Path(cmd[cmd.index("--out") + 1]) / "lib-1.0.0-cp312-abi3-manylinux_2_28_x86_64.whl").write_bytes(b"w")

    monkeypatch.setattr(build, "capture", capture)
    monkeypatch.setattr(build, "must", must)
    monkeypatch.setattr(build.shutil, "which", lambda name: name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    for k, v in {"CIWF_TARGET": "x86_64-unknown-linux-gnu", "CIWF_RUNNER_OS": "Linux", **env}.items():
        monkeypatch.setenv(k, v)
    assert build.build_rust() == 0
    return ran


def test_wheel_only_builds_a_library_crate_without_cargo_build_or_archive(tmp_path, monkeypatch):
    ran = library_only_build(
        tmp_path, monkeypatch, CIWF_WHEEL="maturin-abi3", CIWF_WHEEL_ONLY="true", CIWF_ZIG="true", CIWF_MANYLINUX="2_28"
    )
    assert ran[:2] == [["rustup", "target", "list", "--installed"], ["rustup", "target", "add", "x86_64-unknown-linux-gnu"]]
    assert [c[0] for c in ran[2:]] == ["uvx"]
    assert ran[2][ran[2].index("--compatibility") + 1] == "2_28"
    whl = "lib-1.0.0-cp312-abi3-manylinux_2_28_x86_64.whl"
    assert sorted(p.name for p in (tmp_path / "dist").iterdir()) == [build.SUMS, whl]
    assert json.loads((tmp_path / "out").read_text().splitlines()[0].split("=", 1)[1]) == [f"dist/{whl}"]


def test_wheel_only_without_a_wheel_kind_is_refused(tmp_path, monkeypatch):
    with pytest.raises(CiwfError, match="wheel-only needs wheel"):
        library_only_build(tmp_path, monkeypatch, CIWF_WHEEL="off", CIWF_WHEEL_ONLY="true")


def uv_build_commands(tmp_path, monkeypatch, ran=None, **env):
    ran = [] if ran is None else ran

    def must(cmd, cwd=None, env=None):
        ran.append(cmd)
        (Path(cmd[cmd.index("--out-dir") + 1]) / "lib-1.0.0.tar.gz").write_bytes(b"s")

    monkeypatch.setattr(build, "must", must)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert build.build_python() == 0
    return ran


def test_sdist_only_builds_the_sdist_and_no_wheel(tmp_path, monkeypatch):
    [cmd] = uv_build_commands(tmp_path, monkeypatch, CIWF_SDIST_ONLY="true")
    assert "--sdist" in cmd
    assert "--wheel" not in cmd


def test_sdist_only_with_sdist_off_is_refused(tmp_path, monkeypatch):
    with pytest.raises(CiwfError, match="sdist-only"):
        uv_build_commands(tmp_path, monkeypatch, CIWF_SDIST_ONLY="true", CIWF_SDIST="false")


def test_wheel_only_adds_the_target_to_the_toolchain_of_the_working_directory(tmp_path, monkeypatch):
    cwds: dict[str, Path | None] = {}
    library_only_build(
        tmp_path, monkeypatch, cwds=cwds, CIWF_WHEEL="maturin-abi3", CIWF_WHEEL_ONLY="true", CIWF_WORKDIR="packages/python"
    )
    assert cwds["rustup target add"] == tmp_path.resolve() / "packages" / "python"


def test_wheel_only_ignores_the_binary_tool_so_cross_passes_on_the_pool(tmp_path, monkeypatch):
    ran = library_only_build(
        tmp_path,
        monkeypatch,
        CIWF_WHEEL="maturin-abi3",
        CIWF_WHEEL_ONLY="true",
        CIWF_TOOL="cross",
        CIWF_RUNNER_ENVIRONMENT="self-hosted",
    )
    assert [c[0] for c in ran] == ["rustup", "rustup", "uvx"]


def seed_dist(tmp_path: Path, name: str) -> Path:
    seeded = tmp_path / "dist" / name
    seeded.parent.mkdir()
    seeded.write_bytes(b"caller's")
    return seeded


def test_wheel_only_refuses_an_out_dir_that_holds_files(tmp_path, monkeypatch):
    seeded = seed_dist(tmp_path, "lib-0.9.0.tar.gz")
    ran: list = []
    with pytest.raises(CiwfError, match=rf"{re.escape(str(seeded.parent.resolve()))}.*separate out-dir"):
        library_only_build(tmp_path, monkeypatch, ran=ran, CIWF_WHEEL="maturin-abi3", CIWF_WHEEL_ONLY="true")
    assert ran == []
    assert seeded.read_bytes() == b"caller's"


def test_sdist_only_refuses_an_out_dir_that_holds_files(tmp_path, monkeypatch):
    seeded = seed_dist(tmp_path, "lib-0.9.0-py3-none-any.whl")
    ran: list = []
    with pytest.raises(CiwfError, match=rf"{re.escape(str(seeded.parent.resolve()))}.*separate out-dir"):
        uv_build_commands(tmp_path, monkeypatch, ran=ran, CIWF_SDIST_ONLY="true", CIWF_SMOKE="false")
    assert ran == []
    assert seeded.read_bytes() == b"caller's"


@pytest.mark.parametrize("build_one", [library_only_build, uv_build_commands])
def test_an_exclusive_mode_takes_an_existing_empty_out_dir(tmp_path, monkeypatch, build_one):
    (tmp_path / "dist").mkdir()
    env = {"CIWF_SDIST_ONLY": "true", "CIWF_WHEEL_ONLY": "true", "CIWF_WHEEL": "maturin-abi3"}
    assert build_one(tmp_path, monkeypatch, **env)


def step_of(path: Path, step_id: str) -> dict:
    doc = yaml.safe_load(path.read_text())
    steps = doc["runs"]["steps"] if "runs" in doc else doc["jobs"]["build"]["steps"]
    return next(s for s in steps if s.get("id") == step_id)


@pytest.mark.parametrize(
    ("action", "name", "variable"),
    [
        ("build-rust", "manylinux", "CIWF_MANYLINUX"),
        ("build-rust", "wheel-only", "CIWF_WHEEL_ONLY"),
        ("build-python", "sdist-only", "CIWF_SDIST_ONLY"),
    ],
)
def test_new_inputs_reach_the_script_from_the_action_and_from_build_yml(action, name, variable):
    path = ROOT / "actions" / action / "action.yml"
    assert name in yaml.safe_load(path.read_text())["inputs"]
    assert step_of(path, "build")["env"][variable] == f"${{{{ inputs.{name} }}}}"
    assert f"fromJSON(inputs.build).{name}" in step_of(ROOT / ".github" / "workflows" / "build.yml", action)["with"][name]


def test_renovate_tracks_the_maturin_pin():
    config = json.loads((ROOT / "renovate.json").read_text())
    managers = config.get("customManagers", [])
    text = (ROOT / "scripts" / "ciwf" / "build.py").read_text()
    found = [
        m.groupdict()
        for manager in managers
        if any(re.search(p.strip("/"), "scripts/ciwf/build.py") for p in manager["managerFilePatterns"])
        for pattern in manager["matchStrings"]
        for m in re.finditer(pattern.replace("(?<", "(?P<"), text)
    ]
    assert found == [{"datasource": "pypi", "depName": "maturin", "currentValue": build.MATURIN}]


META = {
    "workspace_members": ["a 1", "b 1"],
    "packages": [
        {"id": "a 1", "name": "a", "version": "1.0.0", "targets": [{"name": "a-lib", "kind": ["lib"]}, {"name": "alpha", "kind": ["bin"]}]},
        {"id": "b 1", "name": "b", "version": "2.0.0", "targets": [{"name": "beta", "kind": ["bin"]}, {"name": "ex", "kind": ["example"]}]},
        {"id": "dep 1", "name": "dep", "version": "9.0.0", "targets": [{"name": "depbin", "kind": ["bin"]}]},
    ],
}  # fmt: skip


def test_select_bins_takes_every_workspace_bin_in_metadata_order():
    assert [b.name for b in build.select_bins(META, "--workspace", "")] == ["alpha", "beta"]


def test_select_bins_by_package_name():
    assert [(b.name, b.version) for b in build.select_bins(META, "b", "")] == [("beta", "2.0.0")]


def test_select_bins_by_bin_name_keeps_the_requested_order():
    assert [b.name for b in build.select_bins(META, "--workspace", "beta alpha")] == ["beta", "alpha"]


def test_select_bins_unknown_bin_lists_what_exists():
    with pytest.raises(CiwfError, match="the bins in scope are: alpha, beta"):
        build.select_bins(META, "--workspace", "nope")


def test_select_bins_unknown_package():
    with pytest.raises(CiwfError, match="not in the workspace"):
        build.select_bins(META, "zzz", "")


def test_select_bins_library_only_names_the_fix():
    lib = {
        "workspace_members": ["l 1"],
        "packages": [{"id": "l 1", "name": "l", "version": "1", "targets": [{"name": "l", "kind": ["lib"]}]}],
    }
    with pytest.raises(CiwfError, match="no bin target"):
        build.select_bins(lib, "--workspace", "")


@pytest.fixture
def files(tmp_path):
    (tmp_path / "tool").write_bytes(b"\x7fELFbin")
    (tmp_path / "LICENSE").write_text("MIT\n")
    return [build.Member(tmp_path / "tool", "tool", 0o755), build.Member(tmp_path / "LICENSE", "LICENSE", 0o644)]


def test_tar_gz_has_one_top_directory_and_keeps_the_exec_bit(tmp_path, files):
    out = tmp_path / "x.tar.gz"
    build.write_archive(out, "tar.gz", "tool-1.0.0-t", files)
    with tarfile.open(out) as t:
        got = {m.name: (m.mode, m.mtime, m.uid) for m in t.getmembers()}
        assert t.extractfile("tool-1.0.0-t/tool").read() == b"\x7fELFbin"  # type: ignore[union-attr]
    assert got == {"tool-1.0.0-t/tool": (0o755, 0, 0), "tool-1.0.0-t/LICENSE": (0o644, 0, 0)}


def test_tar_gz_bytes_do_not_depend_on_the_clock(tmp_path, files):
    a, b = tmp_path / "a.tar.gz", tmp_path / "b.tar.gz"
    build.write_archive(a, "tar.gz", "s", files)
    build.write_archive(b, "tar.gz", "s", files)
    assert a.read_bytes() == b.read_bytes()
    assert gzip.decompress(a.read_bytes())[:1] != b""


def test_zip_has_one_top_directory_and_the_exec_bit(tmp_path, files):
    out = tmp_path / "x.zip"
    build.write_archive(out, "zip", "tool-1.0.0-w", files)
    with zipfile.ZipFile(out) as z:
        assert z.namelist() == ["tool-1.0.0-w/tool", "tool-1.0.0-w/LICENSE"]
        assert (z.getinfo("tool-1.0.0-w/tool").external_attr >> 16) & 0o777 == 0o755


def test_include_adds_only_files_that_exist(tmp_path):
    (tmp_path / "LICENSE").write_text("x")
    assert [p.name for p in build.include_files("LICENSE,README.md", tmp_path)] == ["LICENSE"]


def test_sums_use_sha256sum_format_with_names_relative_to_the_out_dir(tmp_path):
    (tmp_path / "b.txt").write_bytes(b"b")
    (tmp_path / "a.txt").write_bytes(b"abc")
    path = build.write_sums(tmp_path, [tmp_path / "b.txt", tmp_path / "a.txt"])
    assert path.name == "BUILD-SHA256SUMS"
    assert path.read_text() == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  a.txt\n"
        "3e23e8160039594a33894f6564e1b1348bbd7a0088d42c4acb73eeaed59c009d  b.txt\n"
    )


def make_wheel(path: Path, entries: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for n, c in entries.items():
            z.writestr(n, c)
    return path


def test_wheel_top_level_prefers_top_level_txt(tmp_path):
    w = make_wheel(tmp_path / "a.whl", {"a-1.dist-info/top_level.txt": "mod_a\n", "mod_a/__init__.py": ""})
    assert build.wheel_top_level(w) == ["mod_a"]


def test_wheel_top_level_falls_back_to_record(tmp_path):
    record = "demo_pkg/__init__.py,sha256=x,1\ndemo_pkg-1.dist-info/RECORD,,\nsingle.py,,\ndemo_pkg-1.data/scripts/x,,\n"
    w = make_wheel(tmp_path / "a.whl", {"demo_pkg-1.dist-info/RECORD": record})
    assert build.wheel_top_level(w) == ["demo_pkg", "single"]


def test_wheel_with_only_scripts_has_no_importable_module(tmp_path):
    w = make_wheel(
        tmp_path / "a.whl", {"x-1.data/scripts/x": "", "x-1.dist-info/RECORD": "x-1.data/scripts/x,,\nx-1.dist-info/RECORD,,\n"}
    )
    assert build.wheel_top_level(w) == []


def test_cross_on_the_pool_fails_with_the_hosted_runner_message(monkeypatch):
    monkeypatch.setenv("CIWF_TARGET", "aarch64-unknown-linux-musl")
    monkeypatch.setenv("CIWF_TOOL", "cross")
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", "self-hosted")
    with pytest.raises(CiwfError, match=r"needs a hosted runner \(.*\); route this job to ubuntu-latest"):
        build.build_rust()


@pytest.mark.skipif(not cargo_works(), reason="needs a working cargo")
def test_rust_fixture_builds_an_archive_with_the_stem_as_top_dir(tmp_path, monkeypatch):
    work = tmp_path / "w"
    shutil.copytree(FIXTURES / "rust", work)
    host = next(
        line.split()[1]
        for line in subprocess.run(["rustc", "-vV"], capture_output=True, text=True, check=True).stdout.splitlines()
        if line.startswith("host:")
    )
    monkeypatch.chdir(work)
    for k, v in {"CIWF_TARGET": host, "CIWF_RUNNER_ENVIRONMENT": "github-hosted", "CIWF_VERSION": "0.3.0-rc.2"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert build.build_rust() == 0
    stem = f"hello-bin-0.3.0-rc.2-{host}"
    with tarfile.open(work / "dist" / f"{stem}.tar.gz") as t:
        assert sorted(t.getnames()) == [f"{stem}/LICENSE", f"{stem}/README.md", f"{stem}/hello-bin"]
    assert json.loads((tmp_path / "out").read_text().splitlines()[0].split("=", 1)[1]) == [f"dist/{stem}.tar.gz"]
    sums = (work / "dist" / "BUILD-SHA256SUMS").read_text()
    assert sums.endswith(f"  {stem}.tar.gz\n")
    assert len(io.StringIO(sums).readlines()) == 1


# build_matrix ---------------------------------------------------------------------------------


def test_rust_5_preset_expands_to_the_four_triples_and_no_intel_macos():
    legs = build_matrix.parse_targets("rust", "rust-5")
    assert [(x["target"], x["os"]) for x in legs] == [
        ("aarch64-apple-darwin", "macos-latest"),
        ("x86_64-unknown-linux-gnu", "ubuntu-latest"),
        ("aarch64-unknown-linux-gnu", "ubuntu-24.04-arm"),
        ("x86_64-unknown-linux-musl", "ubuntu-latest"),
    ]


def test_explicit_targets_default_the_os():
    assert build_matrix.parse_targets("rust", '[{"target": "t"}]') == [{"target": "t", "os": "ubuntu-latest"}]


@pytest.mark.parametrize("kind", ["python", "js"])
def test_python_and_js_build_once_for_target_any(kind):
    assert build_matrix.parse_targets(kind, "") == [{"target": "any", "os": "ubuntu-latest"}]


@pytest.mark.parametrize(
    ("kind", "targets", "message"),
    [
        ("rust", "", "needs targets"),
        ("rust", "rust-9", "JSON list or one of"),
        ("python", "rust-5", "for kind rust"),
        ("rust", "[]", "empty list"),
        ("rust", '[{"os": "x"}]', 'needs a "target"'),
        ("rust", '[{"target": "a"}, {"target": "a"}]', "twice"),
        ("rust", "[not json", "not valid JSON"),
    ],
)
def test_bad_targets_name_the_problem(kind, targets, message):
    with pytest.raises(CiwfError, match=message):
        build_matrix.parse_targets(kind, targets)


def test_tauri_is_refused_with_the_design_pointer():
    with pytest.raises(CiwfError, match=r"design §6\.5"):
        build_matrix.expand("tauri", "rust-5", '"ubuntu-latest"', 60, 75)


def test_unknown_kind_is_refused():
    with pytest.raises(CiwfError, match="kind must be one of"):
        build_matrix.check_kind("go")


def test_ubuntu_legs_take_the_callers_runs_on_and_others_their_own_image():
    m = build_matrix.expand("rust", "rust-5", '["self-hosted","linux"]', 60, 75)["include"]
    by = {x["target"]: x for x in m}
    assert by["x86_64-unknown-linux-gnu"]["runs-on"] == '["self-hosted","linux"]'
    assert by["aarch64-apple-darwin"]["runs-on"] == '"macos-latest"'
    assert by["aarch64-unknown-linux-gnu"]["runs-on"] == '"ubuntu-24.04-arm"'


def test_pool_legs_get_the_pool_timeout_and_hosted_legs_the_plain_one():
    m = build_matrix.expand("rust", "rust-5", '["self-hosted","linux"]', 60, 75)["include"]
    assert {x["target"]: x["timeout"] for x in m} == {
        "aarch64-apple-darwin": 60,
        "x86_64-unknown-linux-gnu": 75,
        "aarch64-unknown-linux-gnu": 60,
        "x86_64-unknown-linux-musl": 75,
    }


@pytest.mark.parametrize(
    ("runs_on", "want"),
    [
        ('"ubuntu-latest"', False),
        ('["self-hosted","pool-x86"]', True),
        ('{"group": "g", "labels": ["self-hosted"]}', True),
        ("ubuntu-latest", False),
    ],
)
def test_is_pool(runs_on, want):
    assert build_matrix.is_pool(runs_on) is want


def test_expand_command_writes_matrix_and_leg_count(monkeypatch, tmp_path):
    out = tmp_path / "o"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("CIWF_KIND", "js")
    monkeypatch.setenv("CIWF_TARGETS", "")
    assert build_matrix.expand_cmd() == 0
    lines = out.read_text().splitlines()
    assert json.loads(lines[0].removeprefix("matrix="))["include"][0]["target"] == "any"
    assert lines[1] == "legs=1"
