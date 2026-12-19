"""sign-macos: a temporary keychain, codesign, the positive identity check and notarisation (design §7).

    python -m ciwf.sign_macos import     # secrets -> temporary keychain; output identity
    python -m ciwf.sign_macos sign       # codesign each path, then verify it and its authority
    python -m ciwf.sign_macos notarize   # notarytool submit --wait and stapler staple (Developer ID)
    python -m ciwf.sign_macos cleanup    # delete the keychain, the trust entry and the state directory

This is PlateVault's `macos-import-signing-identity.sh` and `macos-check-app-signature.sh`, moved
into the composite with one change: those scripts accept absent secrets as ad-hoc signing, and this
module never does. With the signer enabled, an empty secret, an import that yields no identity, or
more than one identity is an error (design §7, PlateVault `signed-build-check.yml:110-123`).

Secrets arrive only through `CIWF_*` environment variables. A command line that carries one
(`security import -P`, `notarytool --password`) is never printed.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.sign import make_dirs

MODES = ("developer-id", "self-signed")
STATE_NAME = "ciwf-sign-macos"
IDENTITY_LINE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"(.+)"\s*$')
TEAM_ID = re.compile(r"^[A-Z0-9]{10}$")
DEVELOPER_ID = "Developer ID Application:"
COMMAND_TIMEOUT = 300
NOTARY_TIMEOUT = 3600


def sh(cmd: list[str], *, show: bool = True, check: bool = True, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command and capture its output. `show=False` keeps a secret-bearing command line out of the log.

    stdin is never the job's: a command that wants a password or a keychain prompt fails instead of
    waiting. Every command has a timeout, so a GUI prompt (keychain access, trust settings) fails
    the step with the command's name and the log is kept."""
    if show:
        print("$ " + " ".join(cmd), flush=True)
    label = " ".join(cmd) if show else cmd[0] + " " + cmd[1]
    limit = NOTARY_TIMEOUT if "notarytool" in cmd else COMMAND_TIMEOUT
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            check=False,
            timeout=limit,
        )
    except subprocess.TimeoutExpired:
        raise CiwfError(
            f"`{label}` did not finish in {limit} seconds; a macOS prompt (keychain access or trust settings) may block it"
        ) from None
    if check and proc.returncode != 0:
        raise CiwfError(f"`{label}` failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-600:]}")
    return proc


def state_dir() -> str:
    return os.path.join(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir(), STATE_NAME)


def parse_paths(text: str) -> list[str]:
    """Newline-separated when the text has a newline, else space-separated."""
    parts = [p.strip() for p in (text.splitlines() if "\n" in text.strip() else text.split())]
    return [p for p in parts if p]


def resolve_paths(directory: str, text: str) -> list[str]:
    paths = parse_paths(text)
    if not paths:
        raise CiwfError("paths is empty; list the .app, binary or .dmg files inside dir to sign, inner items first")
    out = []
    for p in paths:
        if os.path.isabs(p) or ".." in p.replace("\\", "/").split("/"):
            raise CiwfError(f"path '{p}' must be relative and stay inside dir")
        full = os.path.join(directory, p)
        if not os.path.exists(full):
            raise CiwfError(f"path '{p}' does not exist in {directory}; check paths and the downloaded artifact")
        out.append(full)
    return out


def resolve_notarize(notarize: str, mode: str) -> bool:
    if notarize not in ("auto", "true", "false"):
        raise CiwfError("notarize must be auto, true or false")
    if notarize == "auto":
        return mode == "developer-id"
    if notarize == "true" and mode != "developer-id":
        raise CiwfError("notarize: true needs mode: developer-id; a self-signed identity cannot be notarised")
    return notarize == "true"


def parse_identities(output: str) -> list[tuple[str, str]]:
    """(sha1, name) of each line of `security find-identity -v -p codesigning`."""
    return [(m.group(1), m.group(2)) for line in output.splitlines() if (m := IDENTITY_LINE.match(line))]


def team_of(identity: str) -> str:
    m = re.search(r"\(([A-Z0-9]{10})\)\s*$", identity)
    return m.group(1) if m else ""


def requirement(team: str) -> str:
    """Apple's Developer ID code requirement (TN2206), with the expected team."""
    return (
        "anchor apple generic and certificate 1[field.1.2.840.113635.100.6.2.6] exists "
        "and certificate leaf[field.1.2.840.113635.100.6.1.13] exists "
        f'and certificate leaf[subject.OU] = "{team}"'
    )


def require_mode(mode: str) -> str:
    if mode not in MODES:
        raise CiwfError(f"mode must be developer-id or self-signed, not '{mode}'")
    return mode


def secrets_for(mode: str, environ: dict[str, str]) -> tuple[str, str]:
    """(base64 p12, password) for the mode; an empty one is an error naming the secret."""
    if mode == "developer-id":
        p12, pw = environ.get("CIWF_CERTIFICATE", ""), environ.get("CIWF_CERTIFICATE_PASSWORD", "")
        names = ("certificate (secret APPLE_CERTIFICATE)", "certificate-password (secret APPLE_CERTIFICATE_PASSWORD)")
    else:
        p12, pw = environ.get("CIWF_SELF_SIGNED_P12", ""), environ.get("CIWF_SELF_SIGNED_P12_PASSWORD", "")
        names = (
            "self-signed-p12 (secret MACOS_SELF_SIGNED_P12)",
            "self-signed-p12-password (secret MACOS_SELF_SIGNED_P12_PASSWORD)",
        )
    for value, name in zip((p12.strip(), pw), names, strict=True):
        if not value:
            raise CiwfError(
                f"mode {mode}: input {name} is empty while signing is enabled. The job must be in environment `signing`, "
                "and the caller must pass the secret. An unsigned build is set with enabled: false, never with an empty secret"
            )
    return p12, pw


def write_private(path: str, data: bytes) -> None:
    old = os.umask(0o077)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise CiwfError(f"cannot write {path}: {exc}") from None
    finally:
        os.umask(old)


TRUST_RIGHT = "com.apple.trust-settings.admin"


def with_trust_admin(cmd: list[str], run=sh, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a `security add-trusted-cert -d` or `remove-trusted-cert -d` command without the dialog.

    Changing admin trust settings asks for a password in a GUI dialog, which waits forever on a
    hosted runner. The right is set to `allow` for this one command, then restored from the copy
    read before (Apple developer forums thread 671582). Signing jobs run only on GitHub-hosted,
    throwaway runners (design §7)."""
    saved = run(["security", "authorizationdb", "read", TRUST_RIGHT], check=False)
    run(["sudo", "security", "authorizationdb", "write", TRUST_RIGHT, "allow"])
    try:
        return run(cmd, check=check)
    finally:
        if saved.returncode == 0 and saved.stdout.strip():
            run(["sudo", "security", "authorizationdb", "write", TRUST_RIGHT], stdin=saved.stdout, check=False)
        else:
            run(["sudo", "security", "authorizationdb", "remove", TRUST_RIGHT], check=False)


def import_identity(mode: str, environ: dict[str, str], team_id: str, state: str, run=sh) -> tuple[str, str]:
    """Import the p12 into a temporary keychain and return (keychain, identity). Exactly one identity must result."""
    p12_b64, p12_password = secrets_for(mode, environ)
    if mode == "developer-id" and not TEAM_ID.match(team_id):
        raise CiwfError(f"mode developer-id needs team-id, the 10-character Apple team id, not '{team_id}'")
    try:
        p12 = base64.b64decode("".join(p12_b64.split()), validate=True)
    except (binascii.Error, ValueError):
        raise CiwfError("the p12 secret is not base64; store `base64 -i identity.p12` output in the secret") from None
    make_dirs(state, 0o700)
    keychain = os.path.join(state, "ciwf-sign.keychain-db")
    p12_path = os.path.join(state, "identity.p12")
    kc_password = secrets.token_hex(32)
    # Record the keychain first, so cleanup finds it even when a later step fails.
    write_private(os.path.join(state, "keychain"), keychain.encode())
    write_private(p12_path, p12)
    try:
        run(["security", "create-keychain", "-p", kc_password, keychain], show=False)
        run(["security", "set-keychain-settings", "-lut", "21600", keychain])
        run(["security", "unlock-keychain", "-p", kc_password, keychain], show=False)
        run(
            ["security", "import", p12_path, "-k", keychain, "-f", "pkcs12", "-P", p12_password, "-T", "/usr/bin/codesign"],
            show=False,
        )
        run(
            ["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", kc_password, keychain],
            show=False,
        )
    finally:
        try:
            os.unlink(p12_path)
        except FileNotFoundError:
            pass
    existing = [
        ln.strip().strip('"') for ln in run(["security", "list-keychains", "-d", "user"]).stdout.splitlines() if ln.strip()
    ]
    run(["security", "list-keychains", "-d", "user", "-s", keychain, *existing])
    if mode == "self-signed":
        # codesign rejects an untrusted self-signed identity; trust it for code signing on this throwaway runner.
        pem = run(["security", "find-certificate", "-a", "-p", keychain]).stdout
        if pem.count("BEGIN CERTIFICATE") != 1:
            raise CiwfError("the self-signed p12 must hold exactly one certificate")
        cert = os.path.join(state, "cert.pem")
        write_private(cert, pem.encode())
        with_trust_admin(
            ["sudo", "security", "add-trusted-cert", "-d", "-r", "trustRoot", "-p", "codeSign", "-k", keychain, cert], run=run
        )
    found = parse_identities(run(["security", "find-identity", "-v", "-p", "codesigning", keychain]).stdout)
    if len(found) != 1:
        raise CiwfError(
            f"expected exactly one valid code signing identity in the {mode} p12, found {len(found)}: "
            f"{', '.join(n for _, n in found) or 'none'}. Check the secret holds the certificate with its private key"
        )
    identity = found[0][1]
    if mode == "developer-id":
        if not identity.startswith(DEVELOPER_ID):
            raise CiwfError(
                f"the identity '{identity}' is not a '{DEVELOPER_ID}' certificate; use mode: self-signed or the right p12"
            )
        if team_of(identity) != team_id:
            raise CiwfError(
                f"the identity '{identity}' belongs to team '{team_of(identity) or 'unknown'}', not team-id {team_id}"
            )
    return keychain, identity


def codesign_command(mode: str, identity: str, keychain: str, path: str, entitlements: str) -> list[str]:
    cmd = ["codesign", "--force", "--sign", identity, "--keychain", keychain]
    if not path.endswith(".dmg"):
        cmd += ["--options", "runtime"]
        if entitlements:
            cmd += ["--entitlements", entitlements]
    cmd.append("--timestamp" if mode == "developer-id" else "--timestamp=none")
    if path.rstrip("/").endswith(".app"):
        cmd.append("--deep")
    return cmd + [path]


def authority(details: str) -> str:
    m = re.search(r"^Authority=(.+)$", details, re.MULTILINE)
    return m.group(1) if m else ""


def verify_signed(mode: str, identity: str, team_id: str, path: str, run=sh) -> None:
    """codesign --verify, then: not ad-hoc, and signed by the imported identity (and its team for Developer ID)."""
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", path])
    details = run(["codesign", "-dv", "--verbose=2", path], check=False)
    text = details.stderr + details.stdout
    if re.search(r"^Signature=adhoc", text, re.MULTILINE):
        raise CiwfError(f"{path} is ad-hoc signed, not signed by '{identity}'")
    if authority(text) != identity:
        raise CiwfError(f"{path} is signed by '{authority(text) or 'nobody'}', expected '{identity}'")
    if mode == "developer-id":
        proc = run(["codesign", "--verify", "--strict", "--verbose=2", f"-R={requirement(team_id)}", path], check=False)
        if proc.returncode != 0:
            raise CiwfError(
                f"{path} does not satisfy the Developer ID requirement for team {team_id}: {proc.stderr.strip()[-300:]}"
            )


def cmd_import() -> int:
    mode = require_mode(gha.env("CIWF_MODE"))
    keychain, identity = import_identity(mode, dict(os.environ), gha.env("CIWF_TEAM_ID"), state_dir())
    print(f"Imported one code signing identity: {identity}")
    gha.write_outputs({"identity": identity, "keychain": keychain})
    return 0


def cmd_sign() -> int:
    mode = require_mode(gha.env("CIWF_MODE"))
    identity, keychain, team_id = gha.env("CIWF_IDENTITY"), gha.env("CIWF_KEYCHAIN"), gha.env("CIWF_TEAM_ID")
    if not identity or not keychain:
        raise CiwfError("no imported identity; run the import step first")
    entitlements = gha.env("CIWF_ENTITLEMENTS")
    if entitlements and not os.path.isfile(entitlements):
        raise CiwfError(f"entitlements {entitlements} is not a file")
    paths = resolve_paths(gha.env("CIWF_DIR", "dist"), gha.env("CIWF_PATHS"))
    for path in paths:
        sh(codesign_command(mode, identity, keychain, path, entitlements))
        verify_signed(mode, identity, team_id, path)
    gha.write_summary("\n".join(["### sign-macos", "", f"Signed by `{identity}` ({mode}):", *[f"- `{p}`" for p in paths]]))
    return 0


def notarize_one(path: str, apple_id: str, password: str, team_id: str, work: str, run=sh) -> None:
    submit = path
    if not path.endswith(".dmg"):
        submit = os.path.join(work, os.path.basename(path.rstrip("/")) + ".zip")
        keep = ["--keepParent"] if path.rstrip("/").endswith(".app") else []
        run(["ditto", "-c", "-k", *keep, path, submit])
    proc = run(
        ["xcrun", "notarytool", "submit", submit, "--apple-id", apple_id, "--password", password, "--team-id", team_id]
        + ["--wait", "--output-format", "json"],
        show=False,
        check=False,
    )
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        raise CiwfError(f"notarytool gave no JSON for {path} (exit {proc.returncode}): {proc.stderr.strip()[-400:]}") from None
    if result.get("status") != "Accepted":
        raise CiwfError(
            f"Apple did not accept {path}: status {result.get('status')}, submission {result.get('id')}; read its log with notarytool log"
        )
    if path.rstrip("/").endswith((".app", ".dmg")):
        run(["xcrun", "stapler", "staple", path])
        run(["xcrun", "stapler", "validate", path])
    else:
        gha.annotate("notice", f"{path} is notarised but cannot be stapled (a bare binary); it is checked online")


def cmd_notarize() -> int:
    mode = require_mode(gha.env("CIWF_MODE"))
    if not resolve_notarize(gha.env("CIWF_NOTARIZE", "auto"), mode):
        print("notarisation is off for this run")
        return 0
    apple_id, password, team_id = gha.env("CIWF_APPLE_ID"), os.environ.get("CIWF_APPLE_PASSWORD", ""), gha.env("CIWF_TEAM_ID")
    for value, name in (
        (apple_id, "apple-id (secret APPLE_ID)"),
        (password, "apple-password (secret APPLE_PASSWORD)"),
        (team_id, "team-id"),
    ):
        if not value:
            raise CiwfError(f"notarisation needs {name}, which is empty")
    work = os.path.join(state_dir(), "notarize")
    make_dirs(work, 0o700)
    for path in resolve_paths(gha.env("CIWF_DIR", "dist"), gha.env("CIWF_PATHS")):
        notarize_one(path, apple_id, password, team_id, work)
    return 0


def cmd_cleanup() -> int:
    state = state_dir()
    keychain_file = os.path.join(state, "keychain")
    cert = os.path.join(state, "cert.pem")
    if os.path.isfile(cert):
        try:
            with_trust_admin(["sudo", "security", "remove-trusted-cert", "-d", cert], check=False)
        except CiwfError as exc:
            gha.annotate("warning", f"could not remove the code-signing trust of the throwaway identity: {exc}")
    if os.path.isfile(keychain_file):
        try:
            with open(keychain_file, encoding="utf-8") as f:
                keychain = f.read().strip()
        except OSError as exc:
            raise CiwfError(f"cannot read {keychain_file}: {exc}") from None
        proc = sh(["security", "delete-keychain", keychain], check=False)
        if proc.returncode != 0:
            gha.annotate("warning", f"could not delete the temporary keychain {keychain}: {proc.stderr.strip()[-200:]}")
    try:
        shutil.rmtree(state)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CiwfError(f"cannot delete {state}: {exc}") from None
    return 0


COMMANDS = {"import": cmd_import, "sign": cmd_sign, "notarize": cmd_notarize, "cleanup": cmd_cleanup}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.sign_macos {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
