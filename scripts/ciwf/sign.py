"""sign: the policy, file selection and minisign steps shared by the sign-* composites (design §7).

    python -m ciwf.sign policy      # signed=true|false; a disabled signer fails a stable release
    python -m ciwf.sign finalize    # signer off: the files stay as they are, and the step says so
    python -m ciwf.sign install     # minisign 2.0.1 from its release, checked against a pinned sha256
    python -m ciwf.sign key-write   # the secret key into a private temporary file
    python -m ciwf.sign minisign    # sign each selected file, then verify every signature
    python -m ciwf.sign key-clean   # delete the temporary key directory
    python -m ciwf.sign merge       # rebuild dir from the signed files SignPath returned (sign-windows)
    python -m ciwf.sign require-upload-name  # sign-windows: a signing run needs upload-artifact

Signing happens in place: `dir` holds the build output and, afterwards, the signed files beside
their `.minisig` files. When the signer is disabled (§7 finalize) nothing is touched, so the
uploaded files equal the downloaded ones byte for byte.

The key and its password only reach this module through `CIWF_SECRET_KEY` and `CIWF_PASSWORD`.
Neither is printed, and the password goes to minisign on stdin, never on a command line.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from ciwf import families, gha
from ciwf.gha import CiwfError

MINISIGN_VERSION = "2.0.1"
MINISIGN_BASE = f"https://github.com/jedisct1/minisign/releases/download/{MINISIGN_VERSION}/"
# platform -> (archive, sha256, {machine: member}); the macOS binary is universal.
MINISIGN_ARCHIVES = {
    "linux": (
        f"minisign-{MINISIGN_VERSION}-linux.tar.gz",
        "a6e6f0eb5affcd13b730fcd04acc0537c9260ef03eee0b510af2c35255c4273d",
        {"x86_64": "minisign-linux/x86_64/minisign", "aarch64": "minisign-linux/aarch64/minisign"},
    ),
    "macos": (
        f"minisign-{MINISIGN_VERSION}-macos.zip",
        "ee31659a00637be255009ebfe056a3cd99d7fce08bc4e48dfdabf7e89c95aea6",
        {"x86_64": "minisign", "aarch64": "minisign"},
    ),
    "windows": (
        f"minisign-{MINISIGN_VERSION}-win64.zip",
        "c96dba875b7b8ad9c0e5f1341182ee1854f03f8b0315dfd7faa39a9770297bf9",
        {"x86_64": "minisign-win64/x86_64/minisign.exe", "aarch64": "minisign-win64/aarch64/minisign.exe"},
    ),
}

# Files that a signer, attest or a build leaves beside the assets; never a subject to sign.
SIDE_SUFFIXES = (".minisig", ".sig", ".spdx.json", ".cdx.json")
SIDE_NAMES = ("SHA256SUMS", "BUILD-SHA256SUMS")
KEY_DIR_NAME = "ciwf-sign-minisign"


def make_dirs(path: str, mode: int = 0o777) -> None:
    try:
        os.makedirs(path, mode=mode, exist_ok=True)
    except OSError as exc:
        raise CiwfError(f"cannot create {path}: {exc}") from None


def write_file(path: str, data: bytes) -> None:
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise CiwfError(f"cannot write {path}: {exc}") from None


# --- policy ------------------------------------------------------------------------------------


def decide(enabled: bool, allow_unsigned: bool, tag: str, families_file: str) -> tuple[bool, str]:
    """(signed, notice). Raises when a stable release of a signing-required component would ship unsigned."""
    if enabled:
        return True, ""
    if not tag:
        raise CiwfError(
            "the signer is disabled and tag is empty; pass tag, so the policy can tell a candidate from a stable release"
        )
    fams = families.load(families_file)
    parsed = fams.classify(tag)
    comp = fams.component(parsed.component)
    if not parsed.prerelease and comp.signing == "required":
        if not allow_unsigned:
            raise CiwfError(
                f"{tag} is a stable release of component '{comp.name}', which declares signing: required, "
                "but the signer is disabled. Enable it, or set allow-unsigned: true for this release "
                "(its release notes then say unsigned)"
            )
        return False, f"{tag} ships unsigned: allow-unsigned is set, though component '{comp.name}' requires signing"
    return False, f"{tag} ships unsigned: the signer is disabled for component '{comp.name}' ({parsed.kind} tag)"


def cmd_policy() -> int:
    signed, notice = decide(
        gha.env_bool("CIWF_ENABLED", True),
        gha.env_bool("CIWF_ALLOW_UNSIGNED", False),
        gha.env("CIWF_TAG"),
        gha.env("CIWF_FAMILIES_FILE", ".github/release-families.yml"),
    )
    if notice:
        gha.annotate("notice", notice)
        gha.write_summary(f"### sign\n\n{notice}")
    gha.write_outputs({"signed": str(signed).lower()})
    return 0


# --- file selection ------------------------------------------------------------------------------


def is_side(name: str) -> bool:
    return name.endswith(SIDE_SUFFIXES) or os.path.basename(name) in SIDE_NAMES


def collect(directory: str, patterns: str, all_files: bool = False) -> list[str]:
    """Files under `directory` that the space-separated globs match, minus the side files. With `all_files`, only
    signatures are left out: a caller that publishes every file of the directory signs the side files too."""
    if not os.path.isdir(directory):
        raise CiwfError(f"dir {directory} does not exist; download the artifact into it first (download-artifact)")
    found: set[str] = set()
    for pat in patterns.split():
        if os.path.isabs(pat) or ".." in Path(pat).parts:
            raise CiwfError(f"files pattern '{pat}' must stay inside dir")
        for rel in glob.glob(pat, root_dir=directory, recursive=True):
            rel = rel.replace(os.sep, "/")
            full = os.path.join(directory, rel)
            if os.path.islink(full):
                raise CiwfError(f"{rel} in {directory} is a symbolic link; sign the file it points to")
            side = rel.endswith(".minisig") if all_files else is_side(rel)
            if os.path.isfile(full) and not side:
                found.add(rel)
    if not found:
        raise CiwfError(
            f"files '{patterns}' match no file in {directory}; check the glob and that the build artifact was downloaded"
        )
    return sorted(found)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError as exc:
        raise CiwfError(f"cannot read {path}: {exc}") from None
    return h.hexdigest()


def cmd_finalize() -> int:
    """The signer is off: the files stay as they are. Refuse an empty directory so the upload cannot be empty."""
    directory = gha.env("CIWF_DIR", "dist")
    if not os.path.isdir(directory):
        raise CiwfError(f"dir {directory} does not exist; download the artifact into it first (download-artifact)")
    entries = sorted(e.name for e in os.scandir(directory) if e.name != "BUILD-SHA256SUMS")
    if not entries:
        raise CiwfError(f"dir {directory} holds no file to finalize; check that the build artifact was downloaded")
    gha.write_outputs({"signatures": "[]"})
    gha.write_summary("\n".join(["### sign (unsigned)", "", *[f"- `{n}`: unchanged" for n in entries]]))
    return 0


# --- minisign ------------------------------------------------------------------------------------


def platform_key() -> tuple[str, str]:
    system = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(platform.system())
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(platform.machine().lower())
    if not system or not machine:
        raise CiwfError(f"no minisign {MINISIGN_VERSION} build for {platform.system()} {platform.machine()}")
    return system, machine


def fetch(url: str) -> bytes:
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read()
        except OSError as exc:
            last = exc
            time.sleep(2 * (attempt + 1))
    raise CiwfError(f"cannot download {url}: {last}")


def temp_root() -> str:
    return os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()


def install_minisign(dest: str, system: str, machine: str, download=fetch) -> str:
    """Download minisign for this platform, check the archive against its pinned sha256, unpack the binary."""
    archive, expected, members = MINISIGN_ARCHIVES[system]
    data = download(MINISIGN_BASE + archive)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise CiwfError(f"{archive} has sha256 {actual}, expected {expected}; the download changed, so it is not used")
    member = members[machine]
    make_dirs(dest)
    target = os.path.join(dest, "minisign.exe" if system == "windows" else "minisign")
    archive_path = os.path.join(dest, archive)
    write_file(archive_path, data)
    try:
        if archive.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as z:
                payload = z.read(member)
        else:
            with tarfile.open(archive_path) as t:
                extracted = t.extractfile(member)
                if extracted is None:
                    raise CiwfError(f"{archive} has no file {member}")
                payload = extracted.read()
    except KeyError:
        raise CiwfError(f"{archive} has no file {member}") from None
    finally:
        os.unlink(archive_path)
    write_file(target, payload)
    try:
        os.chmod(target, 0o755)
    except OSError as exc:
        raise CiwfError(f"cannot make {target} executable: {exc}") from None
    return target


def cmd_install() -> int:
    system, machine = platform_key()
    target = install_minisign(os.path.join(temp_root(), "ciwf-minisign", "bin"), system, machine)
    print(f"minisign {MINISIGN_VERSION} installed at {target}")
    gha.write_outputs({"path": target})
    return 0


def key_dir() -> str:
    return os.path.join(temp_root(), KEY_DIR_NAME)


def write_key(secret: str, directory: str) -> str:
    """Write the secret key to a file only this user can read; return its path. Never prints the key."""
    if not secret.strip():
        raise CiwfError(
            "secret-key is empty; pass the content of the minisign secret key file from secret MINISIGN_SECRET_KEY of environment signing"
        )
    if not secret.lstrip().startswith("untrusted comment:"):
        raise CiwfError(
            "secret-key is not a minisign secret key file: it must be the file's text, starting with 'untrusted comment:'"
        )
    old_umask = os.umask(0o077)
    try:
        make_dirs(directory, 0o700)
        path = os.path.join(directory, "minisign.key")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(secret.strip() + "\n")
        except OSError as exc:
            raise CiwfError(f"cannot write the temporary key file in {directory}: {exc}") from None
    finally:
        os.umask(old_umask)
    return path


def cmd_key_write() -> int:
    path = write_key(os.environ.get("CIWF_SECRET_KEY", ""), key_dir())
    gha.write_outputs({"key-file": path})
    return 0


def cmd_key_clean() -> int:
    try:
        shutil.rmtree(key_dir())
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CiwfError(f"cannot delete the temporary key directory {key_dir()}: {exc}") from None
    return 0


def verify_all(minisign: str, public_key: str, directory: str, files: list[str], runner=subprocess.run) -> None:
    """Fail when any <file>.minisig does not verify against the public key."""
    bad = []
    for rel in files:
        path = os.path.join(directory, rel)
        proc = runner(
            [minisign, "-V", "-q", "-p", public_key, "-x", path + ".minisig", "-m", path],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            bad.append(rel)
    if bad:
        raise CiwfError(
            f"the signature of {', '.join(bad)} does not verify against {public_key}; "
            "the secret key is not the pair of that public key. Nothing is uploaded"
        )


def sign_and_verify(
    minisign: str,
    key_file: str,
    password: str,
    public_key: str,
    directory: str,
    files: list[str],
    trusted_comment: str,
    runner=subprocess.run,
) -> list[str]:
    """Sign each file to <file>.minisig, then verify every signature against the public key."""
    if not os.path.isfile(public_key):
        raise CiwfError(f"public-key {public_key} is not a file; commit the minisign public key and pass its path")
    if "\n" in trusted_comment or "\r" in trusted_comment:
        raise CiwfError("trusted-comment must be one line")
    sigs = []
    for rel in files:
        path = os.path.join(directory, rel)
        sig = path + ".minisig"
        cmd = [minisign, "-S", "-s", key_file, "-x", sig, "-m", path]
        if trusted_comment:
            cmd += ["-t", trusted_comment]
        # The password goes in on stdin. An unencrypted key never reads it, and an encrypted key
        # with no password fails here instead of waiting for a terminal.
        proc = runner(
            cmd,
            input=(password + "\n") if password else None,
            stdin=None if password else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise CiwfError(
                f"minisign could not sign {rel} (exit {proc.returncode}): {(proc.stderr or '').strip()[-400:]}; "
                "check secret-key and password"
            )
        sigs.append(rel + ".minisig")
    verify_all(minisign, public_key, directory, files, runner)
    return sigs


def cmd_minisign() -> int:
    directory = gha.env("CIWF_DIR", "dist")
    files = collect(directory, gha.env("CIWF_FILES", "*"), gha.env_bool("CIWF_ALL_FILES", False))
    public_key = gha.env("CIWF_PUBLIC_KEY")
    if not public_key:
        raise CiwfError("public-key is empty; pass the path of the committed minisign public key")
    minisign = gha.env("CIWF_MINISIGN") or shutil.which("minisign") or ""
    if not minisign:
        raise CiwfError("minisign is not installed; run the install step first")
    key_file = gha.env("CIWF_KEY_FILE") or os.path.join(key_dir(), "minisign.key")
    password = os.environ.get("CIWF_PASSWORD", "").removesuffix("\n")
    sigs = sign_and_verify(
        minisign, key_file, password, public_key, directory, files, gha.env("CIWF_TRUSTED_COMMENT"), runner=subprocess.run
    )
    gha.write_outputs({"signatures": json.dumps(sigs)})
    gha.write_summary(
        "\n".join(
            [
                "### sign-minisign",
                "",
                f"Signed and verified against `{public_key}`.",
                "",
                "| File | sha256 | Signature |",
                "|---|---|---|",
                *[
                    f"| `{f}` | `{sha256_file(os.path.join(directory, f))[:12]}` | `{s}` |"
                    for f, s in zip(files, sigs, strict=True)
                ],
            ]
        )
    )
    return 0


# --- sign-windows --------------------------------------------------------------------------------


def refuse_links(root: str, what: str) -> None:
    """Refuse a symbolic link (to a file or a directory) anywhere under `root`, and `root` itself."""
    # normpath drops a trailing slash: islink("dist/") follows the link and answers False.
    if os.path.islink(os.path.normpath(root)):
        raise CiwfError(f"{what} is a symbolic link; use the real directory")
    for base, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            full = os.path.join(base, name)
            if os.path.islink(full):
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                raise CiwfError(f"{rel} in {what} is a symbolic link; sign the file it points to, and never link out of dir")


def list_files(root: str, what: str) -> list[str]:
    """Relative paths of every file under `root`; a symbolic link is refused."""
    refuse_links(root, what)
    names = []
    for base, _dirs, files in os.walk(root):
        for name in files:
            names.append(os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/"))
    return sorted(names)


def is_hidden(rel: str) -> bool:
    """upload-artifact leaves out a file with a dot-name part unless include-hidden-files is set."""
    return any(part.startswith(".") for part in rel.split("/"))


def uploaded_files(directory: str) -> set[str]:
    """The files sign-windows sends to SignPath: what upload-artifact takes from `dir`.

    Its path is `dir` minus `dir/BUILD-SHA256SUMS`, and hidden files are skipped by default."""
    return {n for n in list_files(directory, f"dir {directory}") if n != "BUILD-SHA256SUMS" and not is_hidden(n)}


def match_unsigned(directory: str, patterns: str, submitted: set[str]) -> set[str]:
    """Submitted files that the space-separated `unsigned-files` globs name; they may come back unsigned."""
    found: set[str] = set()
    for pat in patterns.split():
        if os.path.isabs(pat) or ".." in Path(pat).parts:
            raise CiwfError(f"unsigned-files pattern '{pat}' must stay inside dir")
        for rel in glob.glob(pat, root_dir=directory, recursive=True):
            rel = rel.replace(os.sep, "/")
            if rel in submitted:
                found.add(rel)
    return found


def authenticode_size(data: bytes) -> int | None:
    """Size of a PE file's certificate table (its Authenticode signature), or None when `data` is no PE file.

    0 means no signature. A size counts only when the table is declared and lies inside the file:
    the optional header holds data directory 4, and the table's file offset and size are in bounds
    and start with a WIN_CERTIFICATE header whose length fits the table."""

    def u16(at: int) -> int:
        return int.from_bytes(data[at : at + 2], "little")

    def u32(at: int) -> int:
        return int.from_bytes(data[at : at + 4], "little")

    if data[:2] != b"MZ" or len(data) < 0x40:
        return None
    pe = u32(0x3C)
    if data[pe : pe + 4] != b"PE\0\0" or len(data) < pe + 24:
        return None
    opt, opt_size = pe + 24, u16(pe + 20)
    layout = {0x10B: (92, 96), 0x20B: (108, 112)}.get(u16(opt))
    if layout is None or len(data) < opt + opt_size:
        return None
    count_at, dirs_at = layout
    entry = dirs_at + 4 * 8  # IMAGE_DIRECTORY_ENTRY_SECURITY, inside the optional header
    if opt_size < entry + 8 or u32(opt + count_at) < 5:
        return 0
    offset, size = u32(opt + entry), u32(opt + entry + 4)
    if size == 0:
        return 0
    if offset == 0 or size < 8 or offset + size > len(data):
        return 0
    length = u32(offset)
    if length < 8 or length > size:
        return 0
    return size


def unsigned_pe(src: str, dest: str, names: set[str]) -> list[str]:
    """Submitted PE files (MZ) that came back without an Authenticode certificate table: SignPath's evidence."""
    bad = []
    for n in sorted(names):
        with open(os.path.join(dest, n), "rb") as f:
            if f.read(2) != b"MZ":
                continue
        try:
            with open(os.path.join(src, n), "rb") as f:
                size = authenticode_size(f.read())
        except OSError as exc:
            raise CiwfError(f"cannot read the signed {n}: {exc}") from None
        if not size:
            bad.append(n)
    return bad


def merge_signed(src: str, dest: str, unsigned: str = "") -> tuple[list[str], set[str]]:
    """Rebuild `dest` from the files SignPath returned in `src`; return (names now in dest, names that were signed).

    Every file that was submitted (see uploaded_files) must come back with other bytes, unless
    `unsigned` (space-separated globs) names it. A returned file with the bytes of the submitted
    one was not signed. A listed file that did not come back keeps its bytes. Nothing else of the
    old `dest` survives, so no unsigned file sits among the signed ones by accident. The result is
    built in a fresh directory beside `dest` and then moved in; a link is refused and never
    written through. Nothing changes when a check fails."""
    if not os.path.isdir(src):
        raise CiwfError(f"signed directory {src} does not exist; the signing request returned nothing")
    if not os.path.isdir(dest):
        raise CiwfError(f"dir {dest} does not exist; the files to sign are gone")
    returned = list_files(src, "the signed output")
    if not returned:
        raise CiwfError(f"signed directory {src} holds no file; the signing request returned nothing")
    submitted = uploaded_files(dest)
    allowed = match_unsigned(dest, unsigned, submitted)
    missing = sorted(submitted - set(returned) - allowed)
    if missing:
        raise CiwfError(
            f"SignPath returned no signed copy of {', '.join(missing)}. Nothing is uploaded. Make the artifact configuration "
            "sign (or pass through) every file in dir, or list the files that may stay unsigned in unsigned-files"
        )
    same = sorted(
        n
        for n in submitted & set(returned)
        if n not in allowed and sha256_file(os.path.join(src, n)) == sha256_file(os.path.join(dest, n))
    )
    if same:
        raise CiwfError(
            f"SignPath returned {', '.join(same)} with the bytes that were submitted, so it is not signed. "
            "Nothing is uploaded. Make the artifact configuration sign it, or list it in unsigned-files"
        )
    no_signature = unsigned_pe(src, dest, (submitted & set(returned)) - allowed)
    if no_signature:
        raise CiwfError(
            f"SignPath returned {', '.join(no_signature)} without an Authenticode signature (an empty PE certificate "
            "table). Nothing is uploaded. Make the artifact configuration sign it, or list it in unsigned-files"
        )
    keep = allowed - set(returned)
    signed = {n for n in returned if n not in allowed}
    dest_abs = os.path.abspath(dest)
    stage = tempfile.mkdtemp(prefix=".ciwf-merge-", dir=os.path.dirname(dest_abs))
    try:
        for rel, origin in [(n, src) for n in returned] + [(n, dest) for n in sorted(keep)]:
            target = os.path.join(stage, rel)
            make_dirs(os.path.dirname(target))
            try:
                shutil.copy2(os.path.join(origin, rel), target)
            except OSError as exc:
                raise CiwfError(f"cannot copy {rel} to {target}: {exc}") from None
        for entry in os.scandir(dest_abs):
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.unlink(entry.path)
            except OSError as exc:
                raise CiwfError(f"cannot remove the unsigned {entry.path}: {exc}") from None
        for name in sorted(os.listdir(stage)):
            try:
                os.replace(os.path.join(stage, name), os.path.join(dest_abs, name))
            except OSError as exc:
                raise CiwfError(f"cannot move {name} into {dest}: {exc}") from None
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return sorted(set(returned) | keep), signed


def merge(src: str, dest: str, unsigned: str = "") -> list[str]:
    """The names `dest` holds after merge_signed."""
    return merge_signed(src, dest, unsigned)[0]


def cmd_merge() -> int:
    names, signed = merge_signed(gha.env("CIWF_SRC"), gha.env("CIWF_DIR", "dist"), gha.env("CIWF_UNSIGNED"))
    gha.write_outputs({"signed-files": json.dumps(sorted(signed))})
    gha.write_summary(
        "\n".join(
            ["### sign-windows", "", *[f"- `{n}`: {'signed' if n in signed else 'unsigned (unsigned-files)'}" for n in names]]
        )
    )
    return 0


def cmd_require_upload_name() -> int:
    """sign-windows names its unsigned copy after upload-artifact, so signing needs one (two legs must not share it)."""
    if not gha.env("CIWF_UPLOAD_ARTIFACT"):
        raise CiwfError(
            "upload-artifact is empty while signing is enabled. sign-windows sends an unsigned copy to SignPath as "
            "unsigned-<upload-artifact>-<run attempt>, so it needs a name that is unique to this leg, "
            "for example final-<component>-<target>"
        )
    return 0


COMMANDS = {
    "policy": cmd_policy,
    "finalize": cmd_finalize,
    "install": cmd_install,
    "key-write": cmd_key_write,
    "minisign": cmd_minisign,
    "key-clean": cmd_key_clean,
    "merge": cmd_merge,
    "require-upload-name": cmd_require_upload_name,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.sign {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
