"""sign: the policy, file selection, minisign steps and the macOS helpers of the sign-* composites."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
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
        (d / n).write_bytes(n.encode())
    return str(d)


def test_collect_skips_side_files(tmp_path):
    assert sign.collect(make_dist(tmp_path), "*") == ["app.tar.gz", "app.zip"]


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


def test_merge_copies_signed_files_over_the_unsigned_ones(tmp_path):
    dest = Path(make_dist(tmp_path, names=("a.exe", "b.exe")))
    src = tmp_path / "signed"
    (src / "sub").mkdir(parents=True)
    (src / "a.exe").write_bytes(b"signed-a")
    (src / "sub" / "c.dll").write_bytes(b"signed-c")
    assert sign.merge(str(src), str(dest)) == ["a.exe", "sub/c.dll"]
    assert (dest / "a.exe").read_bytes() == b"signed-a"
    assert (dest / "b.exe").read_bytes() == b"b.exe"
    assert (dest / "sub" / "c.dll").read_bytes() == b"signed-c"


def test_merge_refuses_an_empty_or_missing_output(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(CiwfError, match="holds no file"):
        sign.merge(str(tmp_path / "empty"), str(tmp_path))
    with pytest.raises(CiwfError, match="does not exist"):
        sign.merge(str(tmp_path / "nope"), str(tmp_path))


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
