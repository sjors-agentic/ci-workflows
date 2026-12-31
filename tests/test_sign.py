"""sign: the policy, file selection, minisign steps and the macOS helpers of the sign-* composites."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from ciwf import sign, sign_macos
from ciwf.gha import CiwfError

REPO_ROOT = Path(__file__).resolve().parent.parent
FAMILIES = REPO_ROOT / "fixtures" / "sign" / "release-families.yml"


# --- policy ----------------------------------------------------------------------------------------


def test_enabled_signs_without_reading_the_families_file():
    assert sign.decide(True, False, "", "does-not-exist.yml") == (True, "")


def test_disabled_on_a_candidate_ships_unsigned_with_a_notice():
    signed, notice = sign.decide(False, False, "v1.2.3-rc.1", str(FAMILIES))
    assert signed is False
    assert "v1.2.3-rc.1 ships unsigned" in notice


def test_disabled_on_a_stable_tag_that_requires_signing_fails():
    with pytest.raises(CiwfError, match=r"signing: required.*allow-unsigned: true"):
        sign.decide(False, False, "v1.2.3", str(FAMILIES))


def test_allow_unsigned_lets_a_stable_tag_through_and_says_so():
    signed, notice = sign.decide(False, True, "v1.2.3", str(FAMILIES))
    assert signed is False
    assert "allow-unsigned is set" in notice


def test_disabled_stable_tag_of_a_component_without_signing_passes(tmp_path):
    plain = tmp_path / "families.yml"
    plain.write_text(FAMILIES.read_text().replace("signing: required", "signing: none"))
    assert sign.decide(False, False, "v1.2.3", str(plain))[0] is False


def test_disabled_needs_a_tag_and_a_families_file():
    with pytest.raises(CiwfError, match="tag is empty"):
        sign.decide(False, False, "", str(FAMILIES))
    with pytest.raises(CiwfError, match="not found; add it"):
        sign.decide(False, False, "v1.2.3", "missing.yml")


def test_a_tag_outside_every_family_is_an_error():
    with pytest.raises(CiwfError, match="matches no tag family"):
        sign.decide(False, False, "nightly-1", str(FAMILIES))


def test_policy_writes_the_signed_output(monkeypatch, tmp_path, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("CIWF_ENABLED", "false")
    monkeypatch.setenv("CIWF_TAG", "v1.2.3-rc.1")
    monkeypatch.setenv("CIWF_FAMILIES_FILE", str(FAMILIES))
    assert sign.cmd_policy() == 0
    assert out.read_text() == "signed=false\n"
    assert "::notice::" in capsys.readouterr().out


# --- collect and finalize ------------------------------------------------------------------------


def make_dist(
    tmp_path: Path, names=("app.tar.gz", "app.zip", "app.tar.gz.minisig", "SHA256SUMS", "BUILD-SHA256SUMS", "a.spdx.json")
):
    d = tmp_path / "dist"
    d.mkdir()
    for n in names:
        (d / n).parent.mkdir(parents=True, exist_ok=True)
        (d / n).write_bytes(n.encode())
    return str(d)


def test_collect_skips_side_files(tmp_path):
    assert sign.collect(make_dist(tmp_path), "*") == ["app.tar.gz", "app.zip"]


def test_collect_all_files_takes_the_side_files_but_never_a_signature(tmp_path):
    names = ("app.tar.gz", "app.tar.gz.minisig", "SHA256SUMS", "a.spdx.json", "a.cdx.json", "x.sig")
    assert sign.collect(make_dist(tmp_path, names), "*", all_files=True) == [
        "SHA256SUMS",
        "a.cdx.json",
        "a.spdx.json",
        "app.tar.gz",
        "x.sig",
    ]


def test_the_composite_passes_all_files_to_the_sign_step_and_keeps_the_default():
    action = yaml.safe_load((REPO_ROOT / "actions" / "sign-minisign" / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["all-files"]["default"] == "false"
    sign_step = next(s for s in action["runs"]["steps"] if s.get("id") == "sign")
    assert sign_step["env"]["CIWF_ALL_FILES"] == "${{ inputs.all-files }}"


@pytest.mark.parametrize(("value", "signed"), [("true", ["SBOM.cdx.json", "app.tar.gz"]), ("false", ["app.tar.gz"])])
def test_cmd_minisign_signs_what_all_files_selects(tmp_path, monkeypatch, value, signed):
    d = make_dist(tmp_path, ("app.tar.gz", "SBOM.cdx.json", "SBOM.cdx.json.minisig"))
    seen: list[list[str]] = []
    monkeypatch.setattr(sign, "sign_and_verify", lambda *a, **k: seen.append(a[5]) or [f + ".minisig" for f in a[5]])
    for k, v in {"CIWF_DIR": d, "CIWF_ALL_FILES": value, "CIWF_PUBLIC_KEY": "k.pub", "CIWF_MINISIGN": "minisign"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert sign.cmd_minisign() == 0
    assert seen == [signed]
    assert json.loads((tmp_path / "out").read_text().split("signatures=", 1)[1].splitlines()[0]) == [
        f + ".minisig" for f in signed
    ]


def test_cmd_minisign_refuses_an_all_files_that_is_not_a_boolean(tmp_path, monkeypatch):
    monkeypatch.setenv("CIWF_DIR", make_dist(tmp_path, ("app.tar.gz",)))
    monkeypatch.setenv("CIWF_ALL_FILES", "yes")
    with pytest.raises(CiwfError, match="all-files must be true or false"):
        sign.cmd_minisign()


def test_collect_takes_several_globs(tmp_path):
    d = make_dist(tmp_path)
    assert sign.collect(d, "*.zip *.gz") == ["app.tar.gz", "app.zip"]
    assert sign.collect(d, "*.zip") == ["app.zip"]


def test_collect_refuses_an_empty_match_and_an_escape(tmp_path):
    d = make_dist(tmp_path)
    with pytest.raises(CiwfError, match="match no file"):
        sign.collect(d, "*.dmg")
    with pytest.raises(CiwfError, match="stay inside dir"):
        sign.collect(d, "../*")
    with pytest.raises(CiwfError, match="stay inside dir"):
        sign.collect(d, "/etc/*")
    with pytest.raises(CiwfError, match="does not exist"):
        sign.collect(str(tmp_path / "nope"), "*")


def test_collect_refuses_a_symbolic_link(tmp_path):
    d = make_dist(tmp_path, names=("real",))
    os.symlink("real", os.path.join(d, "link"))
    with pytest.raises(CiwfError, match="symbolic link"):
        sign.collect(d, "*")


def test_finalize_leaves_the_files_byte_for_byte_and_signs_nothing(tmp_path, monkeypatch):
    d = make_dist(tmp_path, names=("a.bin", "BUILD-SHA256SUMS"))
    before = {n: (Path(d) / n).read_bytes() for n in os.listdir(d)}
    monkeypatch.setenv("CIWF_DIR", d)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert sign.cmd_finalize() == 0
    assert {n: (Path(d) / n).read_bytes() for n in os.listdir(d)} == before
    assert (tmp_path / "out").read_text() == "signatures=[]\n"


def test_finalize_refuses_an_empty_directory(tmp_path, monkeypatch):
    d = make_dist(tmp_path, names=("BUILD-SHA256SUMS",))
    monkeypatch.setenv("CIWF_DIR", d)
    with pytest.raises(CiwfError, match="no file to finalize"):
        sign.cmd_finalize()


def make_signed(tmp_path: Path, files: dict[str, bytes]) -> Path:
    src = tmp_path / "signed"
    for rel, data in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(data)
    return src


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_merge_rebuilds_dir_from_the_signed_files(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "sub/c.dll", "BUILD-SHA256SUMS")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a", "sub/c.dll": b"signed-c"})
    assert sign.merge(str(src), str(dest)) == ["a.exe", "sub/c.dll"]
    assert tree(dest) == {"a.exe": b"signed-a", "sub/c.dll": b"signed-c"}


def test_merge_fails_when_a_submitted_file_does_not_come_back(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "b.exe")))
    before = tree(dest)
    src = make_signed(tmp_path, {"a.exe": b"signed-a"})
    with pytest.raises(CiwfError, match=r"no signed copy of b\.exe.*unsigned-files"):
        sign.merge(str(src), str(dest))
    assert tree(dest) == before


def test_merge_keeps_an_unsigned_file_only_when_the_caller_lists_it(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "notes.txt", "docs/readme.txt", "stray.txt")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a"})
    with pytest.raises(CiwfError, match=r"stray\.txt"):
        sign.merge(str(src), str(dest), "notes.txt docs/*.txt")
    assert sign.merge(str(src), str(dest), "notes.txt docs/*.txt stray.txt") == [
        "a.exe",
        "docs/readme.txt",
        "notes.txt",
        "stray.txt",
    ]
    assert tree(dest) == {
        "a.exe": b"signed-a",
        "notes.txt": b"notes.txt",
        "docs/readme.txt": b"docs/readme.txt",
        "stray.txt": b"stray.txt",
    }


def test_merge_leaves_no_unsigned_file_beside_the_signed_ones(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "extra/b.exe")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a", "extra/b.exe": b"signed-b", "new.exe": b"signed-new"})
    sign.merge(str(src), str(dest))
    assert tree(dest) == {"a.exe": b"signed-a", "extra/b.exe": b"signed-b", "new.exe": b"signed-new"}
    # an unsigned file in a directory SignPath did not return is gone with the directory
    dest2 = tmp_path / "dist2"
    (dest2 / "gone").mkdir(parents=True)
    (dest2 / "gone" / "x.txt").write_bytes(b"x")
    (dest2 / "a.exe").write_bytes(b"u")
    with pytest.raises(CiwfError, match=r"gone/x\.txt"):
        sign.merge(str(src), str(dest2))
    sign.merge(str(src), str(dest2), "gone/*")
    assert tree(dest2)["gone/x.txt"] == b"x"


def test_merge_fails_a_file_that_came_back_with_the_submitted_bytes(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "b.exe", "notes.txt")))
    before = tree(dest)
    src = make_signed(tmp_path, {"a.exe": b"signed-a", "b.exe": b"b.exe", "notes.txt": b"notes.txt"})
    with pytest.raises(CiwfError, match=r"b\.exe.*bytes that were submitted.*not signed"):
        sign.merge(str(src), str(dest), "notes.txt")
    assert tree(dest) == before
    # a listed file may come back unchanged, but it does not count as signed
    names, signed = sign.merge_signed(str(src), str(dest), "notes.txt b.exe")
    assert names == ["a.exe", "b.exe", "notes.txt"]
    assert signed == {"a.exe"}


def test_cmd_merge_reports_only_changed_files_as_signed(tmp_path, monkeypatch):
    dest = Path(make_dist(tmp_path, names=("a.exe", "notes.txt")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a", "notes.txt": b"notes.txt"})
    for k, v in {
        "CIWF_SRC": str(src),
        "CIWF_DIR": str(dest),
        "CIWF_UNSIGNED": "notes.txt",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }.items():
        monkeypatch.setenv(k, v)
    assert sign.cmd_merge() == 0
    assert (tmp_path / "out").read_text() == 'signed-files=["a.exe"]\n'
    assert "`notes.txt`: unsigned (unsigned-files)" in (tmp_path / "summary").read_text()


def test_merge_refuses_a_symbolic_link_in_dir_or_in_the_output_before_changing_anything(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"keep")
    for where in ("dest-file", "dest-dir", "src-file", "src-dir"):
        base = tmp_path / where
        base.mkdir()
        dest = Path(make_dist(base, names=("a.exe",)))
        src = make_signed(base, {"a.exe": b"signed-a"})
        before = tree(dest)
        link_parent = dest if where.startswith("dest") else src
        if where.endswith("file"):
            os.symlink(outside / "secret", link_parent / "link.exe")
        else:
            os.symlink(outside, link_parent / "linkdir")
        with pytest.raises(CiwfError, match=r"link(dir)?(\.exe)? in .*symbolic link"):
            sign.merge(str(src), str(dest))
        assert {k: v for k, v in tree(dest).items() if not k.startswith("link")} == before
        assert (outside / "secret").read_bytes() == b"keep"
    assert sorted(p.name for p in outside.iterdir()) == ["secret"]


def test_merge_refuses_dir_that_is_itself_a_link(tmp_path):
    real = Path(make_dist(tmp_path, names=("a.exe",)))
    src = make_signed(tmp_path, {"a.exe": b"signed-a"})
    os.symlink(real, tmp_path / "linked")
    with pytest.raises(CiwfError, match="symbolic link"):
        sign.merge(str(src), str(tmp_path / "linked"))
    assert tree(real) == {"a.exe": b"a.exe"}


def test_merge_builds_in_a_fresh_directory_beside_dir_and_leaves_nothing_behind(tmp_path, monkeypatch):
    dest = Path(make_dist(tmp_path, names=("a.exe", "sub/c.dll")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a", "sub/c.dll": b"signed-c"})
    seen = []
    real_mkdtemp = sign.tempfile.mkdtemp

    def spy(**kw):
        path = real_mkdtemp(**kw)
        seen.append((path, kw.get("dir")))
        return path

    monkeypatch.setattr(sign.tempfile, "mkdtemp", spy)
    sign.merge(str(src), str(dest))
    assert [d for _p, d in seen] == [str(dest.parent)]
    assert not os.path.exists(seen[0][0])
    assert sorted(p.name for p in dest.parent.iterdir()) == ["dist", "signed"]


def test_merge_expects_what_upload_artifact_uploads_and_leaves_out_hidden_files(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", ".hidden.exe", ".cache/x.dll", "BUILD-SHA256SUMS")))
    src = make_signed(tmp_path, {"a.exe": b"signed-a"})
    assert sign.uploaded_files(str(dest)) == {"a.exe"}
    # SignPath never saw the hidden files, so it cannot be blamed for not returning them
    assert sign.merge(str(src), str(dest)) == ["a.exe"]
    assert tree(dest) == {"a.exe": b"signed-a"}


def test_the_unsigned_upload_and_the_expected_set_use_the_same_selection():
    step = next(s for s in action_steps("sign-windows") if s["name"] == "sign-windows / upload the unsigned files")
    assert "include-hidden-files" not in step["with"]
    assert "!${{ inputs.dir }}/BUILD-SHA256SUMS" in step["with"]["path"]


def test_merge_refuses_an_empty_or_missing_output(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(CiwfError, match="holds no file"):
        sign.merge(str(tmp_path / "empty"), str(tmp_path))
    with pytest.raises(CiwfError, match="does not exist"):
        sign.merge(str(tmp_path / "nope"), str(tmp_path))


def test_merge_refuses_a_pattern_that_escapes_dir(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe",)))
    src = make_signed(tmp_path, {"a.exe": b"s"})
    with pytest.raises(CiwfError, match="stay inside dir"):
        sign.merge(str(src), str(dest), "../*")


def test_a_signing_run_needs_an_upload_name(monkeypatch):
    monkeypatch.setenv("CIWF_UPLOAD_ARTIFACT", "")
    with pytest.raises(CiwfError, match="upload-artifact is empty while signing is enabled"):
        sign.cmd_require_upload_name()
    monkeypatch.setenv("CIWF_UPLOAD_ARTIFACT", "final-app-x")
    assert sign.cmd_require_upload_name() == 0


# --- the composites ----------------------------------------------------------------------------------


def action_steps(name: str) -> list[dict]:
    import yaml

    return yaml.safe_load((REPO_ROOT / "actions" / name / "action.yml").read_text())["runs"]["steps"]


def run_step(step: dict, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", step["run"]], env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("action", ["sign-minisign", "sign-macos", "sign-windows"])
def test_a_signing_composite_refuses_a_runner_that_is_not_github_hosted_before_anything_else(action):
    first = action_steps(action)[0]
    assert "if" not in first
    assert first["env"]["CIWF_RUNNER_ENVIRONMENT"] == "${{ runner.environment }}"
    refused = run_step(first, CIWF_RUNNER_ENVIRONMENT="self-hosted")
    assert refused.returncode == 1
    assert "GitHub-hosted" in refused.stdout and "never run on the self-hosted pool" in refused.stdout
    assert "runs-on in the caller" in refused.stdout
    assert run_step(first, CIWF_RUNNER_ENVIRONMENT="").returncode == 1
    assert run_step(first, CIWF_RUNNER_ENVIRONMENT="github-hosted").returncode == 0


def test_sign_macos_still_refuses_an_os_that_is_not_macos_after_the_runner_check():
    steps = action_steps("sign-macos")
    assert steps[1]["if"] == "${{ runner.os != 'macOS' }}"
    assert run_step(steps[1], RUNNER_OS="Linux").returncode == 1


def test_sign_windows_names_the_unsigned_copy_after_upload_artifact_and_never_overwrites():
    steps = {s["name"]: s for s in action_steps("sign-windows")}
    upload = steps["sign-windows / upload the unsigned files"]
    assert upload["with"]["name"] == "unsigned-${{ inputs.upload-artifact }}-${{ github.run_attempt }}"
    assert "overwrite" not in upload["with"]
    require = steps["sign-windows / require upload-artifact"]
    assert require["if"] == "${{ steps.policy.outputs.signed == 'true' }}"
    assert "require-upload-name" in require["run"]
    names = list(steps)
    assert names.index("sign-windows / require upload-artifact") < names.index("sign-windows / upload the unsigned files")


# --- install ---------------------------------------------------------------------------------------


def fake_archives(monkeypatch, kind: str):
    """A one-file archive in place of the release, with its real sha256 swapped in."""
    if kind == "zip":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("minisign", b"#!/bin/sh\n")
        name, member = "minisign-2.0.1-macos.zip", "minisign"
    else:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            info = tarfile.TarInfo("minisign-linux/x86_64/minisign")
            data = b"#!/bin/sh\n"
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        name, member = "minisign-2.0.1-linux.tar.gz", "minisign-linux/x86_64/minisign"
    data = buf.getvalue()
    system = "macos" if kind == "zip" else "linux"
    monkeypatch.setitem(sign.MINISIGN_ARCHIVES, system, (name, hashlib.sha256(data).hexdigest(), {"x86_64": member}))
    return system, data


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_install_unpacks_the_pinned_archive_and_makes_it_executable(tmp_path, monkeypatch, kind):
    system, data = fake_archives(monkeypatch, kind)
    urls = []
    path = sign.install_minisign(str(tmp_path / "bin"), system, "x86_64", download=lambda u: urls.append(u) or data)
    assert urls == [sign.MINISIGN_BASE + sign.MINISIGN_ARCHIVES[system][0]]
    assert os.stat(path).st_mode & stat.S_IXUSR
    assert Path(path).read_bytes() == b"#!/bin/sh\n"
    assert os.listdir(tmp_path / "bin") == ["minisign"]


def test_install_refuses_an_archive_whose_sha256_changed(tmp_path, monkeypatch):
    system, data = fake_archives(monkeypatch, "zip")
    with pytest.raises(CiwfError, match="expected .*the download changed"):
        sign.install_minisign(str(tmp_path / "bin"), system, "x86_64", download=lambda _u: data + b"x")
    assert not (tmp_path / "bin" / "minisign").exists()


def test_the_pinned_digests_are_the_ones_of_the_design():
    assert sign.MINISIGN_VERSION == "2.0.1"
    assert sign.MINISIGN_ARCHIVES["linux"][1].startswith("a6e6f0eb")
    assert sign.MINISIGN_ARCHIVES["macos"][1].startswith("ee31659a")
    assert sign.MINISIGN_ARCHIVES["windows"][1].startswith("c96dba87")


# --- key and signing -------------------------------------------------------------------------------


KEY_TEXT = "untrusted comment: minisign encrypted secret key\nRWRTY0Iy\n"


def test_write_key_makes_a_private_file(tmp_path):
    path = sign.write_key(KEY_TEXT, str(tmp_path / "keys"))
    assert Path(path).read_text() == KEY_TEXT
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(tmp_path / "keys").st_mode) == 0o700


def test_write_key_refuses_an_empty_or_foreign_secret(tmp_path):
    with pytest.raises(CiwfError, match="secret-key is empty"):
        sign.write_key("  \n", str(tmp_path / "k"))
    with pytest.raises(CiwfError, match="not a minisign secret key file") as exc:
        sign.write_key("c2VjcmV0LXZhbHVl", str(tmp_path / "k"))
    assert "c2VjcmV0" not in str(exc.value)


def test_key_clean_removes_the_directory_and_tolerates_none(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    sign.write_key(KEY_TEXT, sign.key_dir())
    assert sign.cmd_key_clean() == 0
    assert not os.path.exists(sign.key_dir())
    assert sign.cmd_key_clean() == 0


class FakeMinisign:
    """Stands in for the binary: -S writes a signature, -V checks that signature names the same bytes."""

    def __init__(self, bad: frozenset[str] = frozenset(), fail_sign: bool = False):
        self.calls: list[tuple[list[str], dict]] = []
        self.bad = bad
        self.fail_sign = fail_sign

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        sig = cmd[cmd.index("-x") + 1]
        target = cmd[cmd.index("-m") + 1]
        if cmd[1] == "-S":
            if self.fail_sign:
                return SimpleNamespace(returncode=2, stderr="Wrong password for that key", stdout="")
            Path(sig).write_text("sig:" + Path(target).read_text())
            return SimpleNamespace(returncode=0, stderr="", stdout="")
        ok = os.path.basename(target) not in self.bad and Path(sig).read_text() == "sig:" + Path(target).read_text()
        return SimpleNamespace(returncode=0 if ok else 1, stderr="", stdout="")


def setup_signing(tmp_path: Path):
    d = tmp_path / "dist"
    d.mkdir()
    (d / "a.txt").write_text("a")
    (d / "b.txt").write_text("b")
    pub = tmp_path / "minisign.pub"
    pub.write_text("untrusted comment: minisign public key\nRW...\n")
    return str(d), str(pub)


def test_sign_and_verify_signs_every_file_and_verifies_each_signature(tmp_path):
    d, pub = setup_signing(tmp_path)
    fake = FakeMinisign()
    sigs = sign.sign_and_verify("minisign", "key", "pw", pub, d, ["a.txt", "b.txt"], "release v1", runner=fake)
    assert sigs == ["a.txt.minisig", "b.txt.minisig"]
    signing = [c for c, _ in fake.calls if c[1] == "-S"]
    verifying = [c for c, _ in fake.calls if c[1] == "-V"]
    assert len(signing) == 2 and len(verifying) == 2
    assert all(["-t", "release v1"] == c[-2:] for c in signing)
    assert all(c[c.index("-p") + 1] == pub for c in verifying)


def test_the_password_goes_on_stdin_and_never_on_a_command_line(tmp_path):
    d, pub = setup_signing(tmp_path)
    fake = FakeMinisign()
    sign.sign_and_verify("minisign", "key", "s3cret", pub, d, ["a.txt"], "", runner=fake)
    cmd, kw = fake.calls[0]
    assert kw["input"] == "s3cret\n"
    assert all("s3cret" not in part for call, _ in fake.calls for part in call)
    assert "-t" not in cmd


def test_an_unencrypted_key_never_waits_for_a_terminal(tmp_path):
    d, pub = setup_signing(tmp_path)
    fake = FakeMinisign()
    sign.sign_and_verify("minisign", "key", "", pub, d, ["a.txt"], "", runner=fake)
    assert fake.calls[0][1]["input"] is None
    assert fake.calls[0][1]["stdin"] == subprocess.DEVNULL


def test_a_signature_that_does_not_verify_fails_the_step(tmp_path):
    d, pub = setup_signing(tmp_path)
    with pytest.raises(CiwfError, match=r"b\.txt does not verify against .*Nothing is uploaded"):
        sign.sign_and_verify("minisign", "key", "", pub, d, ["a.txt", "b.txt"], "", runner=FakeMinisign(bad=frozenset({"b.txt"})))


def test_a_signing_failure_names_the_file_and_the_inputs_to_check(tmp_path):
    d, pub = setup_signing(tmp_path)
    with pytest.raises(CiwfError, match=r"could not sign a\.txt.*Wrong password.*check secret-key and password"):
        sign.sign_and_verify("minisign", "key", "x", pub, d, ["a.txt"], "", runner=FakeMinisign(fail_sign=True))


def test_sign_and_verify_checks_its_inputs(tmp_path):
    d, pub = setup_signing(tmp_path)
    with pytest.raises(CiwfError, match="is not a file"):
        sign.sign_and_verify("minisign", "key", "", str(tmp_path / "none.pub"), d, ["a.txt"], "", runner=FakeMinisign())
    with pytest.raises(CiwfError, match="one line"):
        sign.sign_and_verify("minisign", "key", "", pub, d, ["a.txt"], "a\nb", runner=FakeMinisign())


def minisign2_installed() -> bool:
    """A minisign that has the 2.x -E flag; a bare mise shim or an older build does not."""
    if shutil.which("minisign") is None:
        return False
    proc = subprocess.run(["minisign", "-h"], capture_output=True, text=True, check=False)
    return "-E" in (proc.stdout + proc.stderr)


@pytest.mark.skipif(not minisign2_installed(), reason="minisign 2.x is not installed")
@pytest.mark.parametrize("flags", [["-E"], []])
def test_a_real_minisign_signs_and_a_tampered_file_fails(tmp_path, flags):
    d, _ = setup_signing(tmp_path)
    pub, key = str(tmp_path / "t.pub"), str(tmp_path / "t.key")
    subprocess.run(["minisign", "-G", *flags, "-W", "-p", pub, "-s", key], check=True, capture_output=True)
    sigs = sign.sign_and_verify("minisign", key, "", pub, d, ["a.txt", "b.txt"], "t")
    assert sigs == ["a.txt.minisig", "b.txt.minisig"]
    sign.verify_all("minisign", pub, d, ["a.txt", "b.txt"])
    Path(d, "a.txt").write_text("tampered")
    with pytest.raises(CiwfError, match=r"signature of a\.txt does not verify"):
        sign.verify_all("minisign", pub, d, ["a.txt", "b.txt"])


# --- sign_macos ------------------------------------------------------------------------------------


def test_paths_split_on_newlines_or_spaces():
    assert sign_macos.parse_paths("a.app b.dmg") == ["a.app", "b.dmg"]
    assert sign_macos.parse_paths("My App.app\nb.dmg\n") == ["My App.app", "b.dmg"]
    assert sign_macos.parse_paths("  ") == []


def test_resolve_paths_checks_each_path(tmp_path):
    (tmp_path / "a.app").mkdir()
    assert sign_macos.resolve_paths(str(tmp_path), "a.app") == [str(tmp_path / "a.app")]
    with pytest.raises(CiwfError, match="paths is empty"):
        sign_macos.resolve_paths(str(tmp_path), "")
    with pytest.raises(CiwfError, match="does not exist"):
        sign_macos.resolve_paths(str(tmp_path), "gone.app")
    with pytest.raises(CiwfError, match="inside dir"):
        sign_macos.resolve_paths(str(tmp_path), "../x")


@pytest.mark.parametrize(
    ("notarize", "mode", "expected"),
    [
        ("auto", "developer-id", True),
        ("auto", "self-signed", False),
        ("true", "developer-id", True),
        ("false", "developer-id", False),
    ],
)
def test_notarize_resolution(notarize, mode, expected):
    assert sign_macos.resolve_notarize(notarize, mode) is expected


def test_notarize_true_needs_developer_id():
    with pytest.raises(CiwfError, match="cannot be notarised"):
        sign_macos.resolve_notarize("true", "self-signed")
    with pytest.raises(CiwfError, match="auto, true or false"):
        sign_macos.resolve_notarize("yes", "developer-id")


FIND_IDENTITY = """\
  1) 0123456789ABCDEF0123456789ABCDEF01234567 "Developer ID Application: Example Ltd (ABCDE12345)"
     1 valid identities found
"""


def test_identities_and_teams_are_parsed():
    found = sign_macos.parse_identities(FIND_IDENTITY)
    assert found == [("0123456789ABCDEF0123456789ABCDEF01234567", "Developer ID Application: Example Ltd (ABCDE12345)")]
    assert sign_macos.team_of(found[0][1]) == "ABCDE12345"
    assert sign_macos.team_of("Self-Signed") == ""
    assert sign_macos.parse_identities("     0 valid identities found\n") == []


def test_the_developer_id_requirement_names_the_team():
    req = sign_macos.requirement("ABCDE12345")
    assert req.startswith("anchor apple generic") and 'subject.OU] = "ABCDE12345"' in req


@pytest.mark.parametrize(
    ("mode", "empty"),
    [
        ("self-signed", "CIWF_SELF_SIGNED_P12"),
        ("self-signed", "CIWF_SELF_SIGNED_P12_PASSWORD"),
        ("developer-id", "CIWF_CERTIFICATE"),
        ("developer-id", "CIWF_CERTIFICATE_PASSWORD"),
    ],
)
def test_an_empty_secret_is_an_error_not_ad_hoc_signing(mode, empty):
    env = {
        "CIWF_SELF_SIGNED_P12": "x",
        "CIWF_SELF_SIGNED_P12_PASSWORD": "x",
        "CIWF_CERTIFICATE": "x",
        "CIWF_CERTIFICATE_PASSWORD": "x",
    }
    env[empty] = ""
    with pytest.raises(CiwfError, match="is empty while signing is enabled"):
        sign_macos.secrets_for(mode, env)


class Security:
    """Records the commands of an import and answers find-identity."""

    def __init__(self, identities: str):
        self.identities = identities
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, show=True, check=True, stdin=None):
        self.calls.append(cmd)
        out = ""
        if cmd[:2] == ["security", "find-identity"]:
            out = self.identities
        elif cmd[:2] == ["security", "list-keychains"] and "-s" not in cmd:
            out = '    "/Users/runner/Library/Keychains/login.keychain-db"\n'
        elif cmd[:2] == ["security", "find-certificate"]:
            out = "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


P12_ENV = {"CIWF_SELF_SIGNED_P12": "aGVsbG8=", "CIWF_SELF_SIGNED_P12_PASSWORD": "pw"}


SHA = "0123456789ABCDEF0123456789ABCDEF01234567"
UNTRUSTED = (
    "Policy: Code Signing\n  Matching identities\n"
    f'  1) {SHA} "Self-Signed Demo" (CSSMERR_TP_NOT_TRUSTED)\n     1 identities found\n\n'
    "  Valid identities only\n     0 valid identities found\n"
)


def test_import_selects_an_untrusted_self_signed_identity_by_hash_and_never_changes_trust(tmp_path):
    run = Security(UNTRUSTED)
    keychain, identity = sign_macos.import_identity("self-signed", P12_ENV, "", str(tmp_path), run=run)
    assert identity == "Self-Signed Demo"
    assert keychain == str(tmp_path / "ciwf-sign.keychain-db")
    assert (tmp_path / "identity-sha1").read_text() == SHA
    assert not (tmp_path / "identity.p12").exists()
    assert (tmp_path / "keychain").read_text() == keychain
    assert not any("trusted-cert" in " ".join(c) or "authorizationdb" in c for c in run.calls)
    listing = next(c for c in run.calls if c[:2] == ["security", "find-identity"])
    assert "-v" not in listing


def test_developer_id_lists_valid_identities_only(tmp_path):
    run = Security(f'  1) {SHA} "Developer ID Application: Demo (ABCDE12345)"\n')
    env = {"CIWF_CERTIFICATE": "aGVsbG8=", "CIWF_CERTIFICATE_PASSWORD": "pw"}
    sign_macos.import_identity("developer-id", env, "ABCDE12345", str(tmp_path), run=run)
    listing = next(c for c in run.calls if c[:2] == ["security", "find-identity"])
    assert "-v" in listing


def test_the_leaf_certificate_must_be_the_imported_one(tmp_path):
    der = b"leaf-der-bytes"
    good = hashlib.sha1(der, usedforsecurity=False).hexdigest().upper()

    def extract(cmd, **kw):
        prefix = next(a for a in cmd if a.startswith("--extract-certificates=")).split("=", 1)[1]
        Path(prefix + "0").write_bytes(der)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    sign_macos.verify_leaf("demo", good, run=extract)
    with pytest.raises(CiwfError, match="not the imported"):
        sign_macos.verify_leaf("demo", "F" * 40, run=extract)


def test_import_fails_when_no_identity_results(tmp_path):
    run = Security("     0 valid identities found\n")
    with pytest.raises(CiwfError, match="exactly one valid code signing identity.*found 0"):
        sign_macos.import_identity("self-signed", P12_ENV, "", str(tmp_path), run=run)


def test_import_fails_on_two_identities(tmp_path):
    two = '  1) 0123456789ABCDEF0123456789ABCDEF01234567 "A"\n  2) 1123456789ABCDEF0123456789ABCDEF01234567 "B"\n'
    with pytest.raises(CiwfError, match="found 2"):
        sign_macos.import_identity("self-signed", P12_ENV, "", str(tmp_path), run=Security(two))


def test_import_rejects_a_p12_that_is_not_base64(tmp_path):
    env = {**P12_ENV, "CIWF_SELF_SIGNED_P12": "not base64!!"}
    with pytest.raises(CiwfError, match="not base64"):
        sign_macos.import_identity("self-signed", env, "", str(tmp_path), run=Security(""))


def test_developer_id_needs_the_team_and_the_right_certificate(tmp_path):
    env = {"CIWF_CERTIFICATE": "aGVsbG8=", "CIWF_CERTIFICATE_PASSWORD": "pw"}
    with pytest.raises(CiwfError, match="team-id"):
        sign_macos.import_identity("developer-id", env, "", str(tmp_path), run=Security(FIND_IDENTITY))
    with pytest.raises(CiwfError, match="not team-id ZZZZZ12345|belongs to team"):
        sign_macos.import_identity("developer-id", env, "ZZZZZ12345", str(tmp_path), run=Security(FIND_IDENTITY))
    other = '  1) 0123456789ABCDEF0123456789ABCDEF01234567 "Apple Development: Someone (ABCDE12345)"\n'
    with pytest.raises(CiwfError, match="not a 'Developer ID Application:' certificate"):
        sign_macos.import_identity("developer-id", env, "ABCDE12345", str(tmp_path), run=Security(other))
    keychain, identity = sign_macos.import_identity("developer-id", env, "ABCDE12345", str(tmp_path), run=Security(FIND_IDENTITY))
    assert identity.startswith("Developer ID Application:") and keychain.endswith(".keychain-db")


def test_codesign_flags_per_mode_and_kind():
    dev = sign_macos.codesign_command("developer-id", "ID", "kc", "dist/A.app", "ent.plist")
    assert dev[:2] == ["codesign", "--force"]
    assert "--timestamp" in dev and "--deep" in dev and dev[dev.index("--options") + 1] == "runtime"
    assert dev[dev.index("--entitlements") + 1] == "ent.plist"
    own = sign_macos.codesign_command("self-signed", "ID", "kc", "dist/tool", "")
    assert "--timestamp=none" in own and "--timestamp" not in own and "--deep" not in own
    dmg = sign_macos.codesign_command("developer-id", "ID", "kc", "dist/A.dmg", "ent.plist")
    assert "--options" not in dmg and "--entitlements" not in dmg


class Codesign:
    def __init__(self, details: str, requirement_ok: bool = True):
        self.details = details
        self.requirement_ok = requirement_ok
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, show=True, check=True, stdin=None):
        self.calls.append(cmd)
        if "-dv" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr=self.details)
        if any(c.startswith("-R=") for c in cmd):
            return SimpleNamespace(returncode=0 if self.requirement_ok else 3, stdout="", stderr="not satisfied")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_verify_accepts_the_imported_identity():
    run = Codesign("Signature size=9000\nAuthority=Self-Signed Demo\n")
    sign_macos.verify_signed("self-signed", "Self-Signed Demo", "", "dist/tool", run=run)
    assert run.calls[0][:5] == ["codesign", "--verify", "--deep", "--strict", "--verbose=2"]


def test_verify_refuses_an_ad_hoc_signature_and_a_foreign_authority():
    with pytest.raises(CiwfError, match="ad-hoc"):
        sign_macos.verify_signed("self-signed", "X", "", "t", run=Codesign("Signature=adhoc\n"))
    with pytest.raises(CiwfError, match="signed by 'Other', expected 'X'"):
        sign_macos.verify_signed("self-signed", "X", "", "t", run=Codesign("Authority=Other\n"))


def test_verify_checks_the_developer_id_requirement():
    run = Codesign("Authority=ID\n", requirement_ok=False)
    with pytest.raises(CiwfError, match="Developer ID requirement for team ABCDE12345"):
        sign_macos.verify_signed("developer-id", "ID", "ABCDE12345", "t", run=run)
    sign_macos.verify_signed("developer-id", "ID", "ABCDE12345", "t", run=Codesign("Authority=ID\n"))


def test_notarisation_staples_an_app_and_refuses_a_rejected_submission(tmp_path):
    calls: list[list[str]] = []

    def accepted(cmd, *, show=True, check=True, stdin=None):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='{"status": "Accepted", "id": "1"}', stderr="")

    sign_macos.notarize_one("dist/A.app", "me@example.com", "pw", "ABCDE12345", str(tmp_path), run=accepted)
    assert calls[0][:4] == ["ditto", "-c", "-k", "--keepParent"]
    assert ["xcrun", "stapler", "staple", "dist/A.app"] in calls

    def rejected(cmd, *, show=True, check=True, stdin=None):
        return SimpleNamespace(returncode=0, stdout='{"status": "Invalid", "id": "2"}', stderr="")

    with pytest.raises(CiwfError, match="did not accept dist/A.dmg: status Invalid"):
        sign_macos.notarize_one("dist/A.dmg", "me@example.com", "pw", "ABCDE12345", str(tmp_path), run=rejected)


def test_a_hung_command_fails_with_its_name(monkeypatch):
    def hang(*a, **k):
        raise subprocess.TimeoutExpired(cmd="security", timeout=1)

    monkeypatch.setattr(sign_macos.subprocess, "run", hang)
    with pytest.raises(CiwfError, match=r"`security find-identity` did not finish"):
        sign_macos.sh(["security", "find-identity"])


# --- sign_macos: DMG contents and bundle uploads ---------------------------------------------------------


class Dmg:
    """Stands in for hdiutil and codesign: `attach` fills the mountpoint with the given apps."""

    def __init__(self, apps: dict[str, str], attach_fails: bool = False):
        self.apps = apps  # app path in the image -> authority (empty: not signed)
        self.attach_fails = attach_fails
        self.calls: list[list[str]] = []
        self.mountpoint = ""

    def __call__(self, cmd, *, show=True, check=True, stdin=None):
        self.calls.append(cmd)
        if cmd[:2] == ["hdiutil", "attach"]:
            if self.attach_fails:
                raise CiwfError("`hdiutil attach` failed")
            self.mountpoint = cmd[cmd.index("-mountpoint") + 1]
            for app in self.apps:
                os.makedirs(os.path.join(self.mountpoint, app, "Contents"))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["hdiutil", "detach"]:
            shutil.rmtree(self.mountpoint)  # the image's files go away; the mountpoint stays
            os.mkdir(self.mountpoint)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == "codesign":
            path = cmd[-1]
            authority = next((a for app, a in self.apps.items() if path.endswith(app)), "")
            if "--verify" in cmd and not authority:
                if check:
                    raise CiwfError(f"`codesign --verify` failed: {path}: code object is not signed at all")
                return SimpleNamespace(returncode=1, stdout="", stderr="not signed")
            if "-dv" in cmd:
                return SimpleNamespace(returncode=0, stdout="", stderr=f"Authority={authority}\n")
            if any(c.startswith("--extract-certificates=") for c in cmd):
                prefix = next(c for c in cmd if c.startswith("--extract-certificates=")).split("=", 1)[1]
                Path(prefix + "0").write_bytes(b"leaf")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


LEAF = hashlib.sha1(b"leaf", usedforsecurity=False).hexdigest().upper()


def test_apps_in_finds_apps_without_descending_into_them(tmp_path):
    (tmp_path / "A.app" / "Contents" / "Helper.app").mkdir(parents=True)
    (tmp_path / "dir" / "B.app").mkdir(parents=True)
    assert sign_macos.apps_in(str(tmp_path)) == [str(tmp_path / "A.app"), str(tmp_path / "dir" / "B.app")]


def test_a_dmg_is_attached_read_only_and_every_app_inside_is_checked_then_detached():
    run = Dmg({"Demo.app": "Demo ID"})
    checked = sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", LEAF, run=run)
    assert checked == ["Demo.app"]
    attach = next(c for c in run.calls if c[:2] == ["hdiutil", "attach"])
    assert attach[2:6] == ["-nobrowse", "-readonly", "-noautoopen", "-mountpoint"] and attach[-1] == "dist/demo.dmg"
    assert ["hdiutil", "detach", run.mountpoint] in run.calls
    assert any(c[0] == "codesign" and "--deep" in c and "--strict" in c for c in run.calls)
    assert not os.path.exists(run.mountpoint)


def test_a_dmg_with_an_unsigned_app_fails_and_still_detaches():
    run = Dmg({"Demo.app": ""})
    with pytest.raises(CiwfError, match=r"holds Demo\.app.*Build the DMG from the signed app"):
        sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", LEAF, run=run)
    assert ["hdiutil", "detach", run.mountpoint] in run.calls


def test_a_dmg_with_an_app_signed_by_someone_else_fails():
    run = Dmg({"Demo.app": "Other ID"})
    with pytest.raises(CiwfError, match="signed by 'Other ID', expected 'Demo ID'.*Build the DMG from the signed app"):
        sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", LEAF, run=run)


def test_a_dmg_whose_app_has_another_leaf_certificate_fails():
    run = Dmg({"Demo.app": "Demo ID"})
    with pytest.raises(CiwfError, match="not the imported"):
        sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", "F" * 40, run=run)


def test_cmd_sign_checks_the_apps_of_a_dmg_after_signing_it_and_only_of_a_dmg(tmp_path, monkeypatch):
    (tmp_path / "tool").write_bytes(b"t")
    (tmp_path / "demo.dmg").write_bytes(b"dmg")
    for k, v in {
        "CIWF_MODE": "self-signed",
        "CIWF_IDENTITY": "Demo ID",
        "CIWF_KEYCHAIN": "kc",
        "CIWF_DIR": str(tmp_path),
        "CIWF_PATHS": "tool demo.dmg",
        "RUNNER_TEMP": str(tmp_path / "temp"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }.items():
        monkeypatch.setenv(k, v)
    order: list[str] = []
    monkeypatch.setattr(sign_macos, "sh", lambda cmd, **k: order.append("sign " + cmd[-1]))
    monkeypatch.setattr(sign_macos, "verify_signed", lambda *a, **k: order.append("verify " + a[3]))
    monkeypatch.setattr(sign_macos, "verify_dmg_apps", lambda dmg, *a, **k: order.append("apps " + dmg) or ["Demo.app"])
    assert sign_macos.cmd_sign() == 0
    assert order == [
        f"sign {tmp_path}/tool",
        f"verify {tmp_path}/tool",
        f"sign {tmp_path}/demo.dmg",
        f"verify {tmp_path}/demo.dmg",
        f"apps {tmp_path}/demo.dmg",
    ]
    assert "inside: `Demo.app`" in (tmp_path / "summary").read_text()


def test_upload_of_a_bundle_is_refused_with_the_fix(tmp_path):
    (tmp_path / "Demo.app" / "Contents").mkdir(parents=True)
    with pytest.raises(CiwfError, match=r"Demo\.app.*file modes and symbolic links.*hdiutil create.*ditto -c -k --keepParent"):
        sign_macos.check_upload(str(tmp_path))


def test_a_dmg_with_no_app_fails_and_still_detaches():
    run = Dmg({})
    with pytest.raises(CiwfError, match=r"holds no \.app bundle.*must hold the signed app; nothing to verify"):
        sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", LEAF, run=run)
    assert ["hdiutil", "detach", run.mountpoint] in run.calls


def test_an_app_is_found_whatever_the_case_of_its_suffix(tmp_path):
    (tmp_path / "Demo.APP" / "Contents" / "Helper.app").mkdir(parents=True)
    (tmp_path / "dir" / "b.App").mkdir(parents=True)
    assert sign_macos.apps_in(str(tmp_path)) == [str(tmp_path / "Demo.APP"), str(tmp_path / "dir" / "b.App")]
    run = Dmg({"Demo.APP": ""})
    with pytest.raises(CiwfError, match=r"holds Demo\.APP"):
        sign_macos.verify_dmg_apps("dist/demo.dmg", "self-signed", "Demo ID", "", LEAF, run=run)


@pytest.mark.parametrize("magic", ["feedface", "feedfacf", "cafebabe", "cefaedfe", "cffaedfe"])
def test_upload_of_a_mach_o_file_is_refused_with_the_fix(tmp_path, magic):
    (tmp_path / "tool").write_bytes(bytes.fromhex(magic) + b"rest")
    with pytest.raises(CiwfError, match=r"executable tool.*executable bit.*upload-artifact empty.*tar -czf or ditto -c -k"):
        sign_macos.check_upload(str(tmp_path))


def test_upload_of_a_file_with_an_executable_bit_is_refused(tmp_path):
    (tmp_path / "script").write_bytes(b"#!/bin/sh\n")
    (tmp_path / "script").chmod(0o755)
    (tmp_path / "note.txt").write_bytes(b"x")
    with pytest.raises(CiwfError, match=r"executable script\b.*mode-preserving"):
        sign_macos.check_upload(str(tmp_path))


def test_upload_of_plain_files_is_allowed(tmp_path):
    (tmp_path / "tool").write_bytes(b"x")
    (tmp_path / "demo.dmg").write_bytes(b"x")
    sign_macos.check_upload(str(tmp_path))


def test_check_upload_only_runs_when_something_is_uploaded(tmp_path, monkeypatch):
    (tmp_path / "Demo.app").mkdir()
    monkeypatch.setenv("CIWF_DIR", str(tmp_path))
    monkeypatch.setenv("CIWF_UPLOAD_ARTIFACT", "")
    assert sign_macos.cmd_check_upload() == 0
    monkeypatch.setenv("CIWF_UPLOAD_ARTIFACT", "final-x")
    with pytest.raises(CiwfError, match="Demo.app"):
        sign_macos.cmd_check_upload()


def test_sign_macos_checks_for_a_bundle_before_it_imports_a_key():
    names = [s["name"] for s in action_steps("sign-macos")]
    assert names.index("sign-macos / refuse to upload a bundle") < names.index("sign-macos / import the identity")
    step = next(s for s in action_steps("sign-macos") if s["name"] == "sign-macos / refuse to upload a bundle")
    assert step["if"] == "${{ inputs.upload-artifact != '' }}"


def pe_bytes(cert_size: int, magic: int = 0x20B, *, count: int = 16, truncate: int = 0, cert_len: int | None = None) -> bytes:
    """A minimal PE image: MZ header, PE signature, COFF header, optional header with `count` data
    directories, then a WIN_CERTIFICATE table of `cert_size` bytes when it is not 0."""
    pe = 0x40
    opt = pe + 24
    count_at, dirs_at = (108, 112) if magic == 0x20B else (92, 96)
    opt_size = dirs_at + 16 * 8
    data = bytearray(opt + opt_size)
    data[:2] = b"MZ"
    data[0x3C:0x40] = pe.to_bytes(4, "little")
    data[pe : pe + 4] = b"PE\0\0"
    data[pe + 20 : pe + 22] = opt_size.to_bytes(2, "little")
    data[opt : opt + 2] = magic.to_bytes(2, "little")
    data[opt + count_at : opt + count_at + 4] = count.to_bytes(4, "little")
    entry = opt + dirs_at + 4 * 8
    table = bytearray(cert_size)
    if cert_size:
        data[entry : entry + 4] = len(data).to_bytes(4, "little")
        data[entry + 4 : entry + 8] = cert_size.to_bytes(4, "little")
        table[:4] = (cert_size if cert_len is None else cert_len).to_bytes(4, "little")
    full = bytes(data) + bytes(table)
    return full[: len(full) - truncate] if truncate else full


@pytest.mark.parametrize("magic", [0x10B, 0x20B])
def test_authenticode_size_reads_the_certificate_table(magic):
    assert sign.authenticode_size(pe_bytes(0, magic)) == 0
    assert sign.authenticode_size(pe_bytes(24, magic)) == 24
    assert sign.authenticode_size(b"signed-a") is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"truncate": 10},  # the table runs past the end of the file
        {"count": 4},  # directory 4 is not declared
        {"cert_len": 4},  # a WIN_CERTIFICATE shorter than its header
        {"cert_len": 99},  # a WIN_CERTIFICATE longer than the table
    ],
)
def test_authenticode_size_refuses_a_table_that_is_not_there(kwargs):
    assert sign.authenticode_size(pe_bytes(24, **kwargs)) == 0


def test_merge_fails_a_pe_file_that_came_back_changed_but_without_a_signature(tmp_path):
    dest = tmp_path / "dist"
    dest.mkdir()
    (dest / "a.exe").write_bytes(pe_bytes(0) + b"build")
    src = make_signed(tmp_path, {"a.exe": pe_bytes(0) + b"other"})
    with pytest.raises(CiwfError, match=r"a\.exe without an Authenticode signature"):
        sign.merge(str(src), str(dest))
    assert (dest / "a.exe").read_bytes().endswith(b"build")
    src2 = make_signed(tmp_path / "ok", {"a.exe": pe_bytes(24)})
    assert sign.merge(str(src2), str(dest)) == ["a.exe"]


def test_refuse_links_sees_a_linked_root_written_with_a_trailing_slash(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.exe").write_bytes(b"x")
    (tmp_path / "dist").symlink_to(real, target_is_directory=True)
    with pytest.raises(CiwfError, match="is a symbolic link"):
        sign.refuse_links(str(tmp_path / "dist") + "/", "dir dist/")
