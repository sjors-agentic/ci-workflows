#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Helpers of self-test-sign.yml (actions/sign-minisign, sign-macos and sign-windows). Standard library only.

    selftest_sign.py minisign <dir> <public-key> <signatures-json>
        every fixture asset in <dir> has a signature that verifies, the output lists exactly those
        signatures, and a tampered copy of an asset does not verify. $MINISIGN names the binary.
    selftest_sign.py unsigned <dir>
        <dir> holds the fixture assets byte for byte, and no signature or BUILD-SHA256SUMS.
    selftest_sign.py p12
        make a throwaway self-signed code signing identity; write p12-b64, password and identity
        to $GITHUB_OUTPUT.
    selftest_sign.py macos <path> <identity>
        codesign --verify passes and the first authority is <identity>, not ad-hoc.

Every check runs; each failure is printed as ::error:: and the exit code is 1 when any failed.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "fixtures" / "sign" / "assets"
IDENTITY = "ciwf self-test signer"
OPENSSL_CONFIG = f"""\
[req]
distinguished_name = dn
prompt = no
x509_extensions = v3

[dn]
CN = {IDENTITY}
O = ci-workflows

[v3]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
"""

failures: list[str] = []


def check(ok: bool, message: str) -> None:
    if not ok:
        failures.append(message)
        print(f"::error::{message}")


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kw)


def asset_names() -> list[str]:
    return sorted(p.name for p in ASSETS.iterdir() if p.is_file())


def check_minisign(directory: Path, public_key: str, signatures: str) -> None:
    minisign = os.environ.get("MINISIGN") or "minisign"
    names = asset_names()
    present = sorted(p.name for p in directory.iterdir())
    check(present == sorted(names + [n + ".minisig" for n in names]), f"{directory} holds {present}")
    try:
        listed = json.loads(signatures)
    except ValueError:
        listed = None
    check(listed == [n + ".minisig" for n in names], f"signatures output is {signatures}")
    for name in names:
        asset, sig = directory / name, directory / (name + ".minisig")
        check((directory / name).read_bytes() == (ASSETS / name).read_bytes(), f"{name} changed while signing")
        ok = run([minisign, "-V", "-q", "-p", public_key, "-x", str(sig), "-m", str(asset)])
        check(ok.returncode == 0, f"signature of {name} does not verify: {ok.stderr.strip()}")
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / name
            shutil.copyfile(asset, copy)
            shutil.copyfile(sig, str(copy) + ".minisig")
            copy.write_bytes(copy.read_bytes() + b"tampered\n")
            bad = run([minisign, "-V", "-q", "-p", public_key, "-x", str(copy) + ".minisig", "-m", str(copy)])
            check(bad.returncode != 0, f"a tampered {name} still verifies")


def check_unsigned(directory: Path) -> None:
    names = asset_names()
    present = sorted(p.name for p in directory.iterdir())
    check(present == names, f"{directory} holds {present}, expected exactly {names}")
    for name in names:
        check(
            (directory / name).is_file() and (directory / name).read_bytes() == (ASSETS / name).read_bytes(),
            f"{name} is not byte for byte the fixture",
        )


def openssl_binary() -> str:
    for candidate in ("/opt/homebrew/opt/openssl@3/bin/openssl", "/usr/local/opt/openssl@3/bin/openssl"):
        if os.path.exists(candidate):
            return candidate
    return "openssl"


def make_p12() -> None:
    openssl = openssl_binary()
    password = secrets.token_hex(16)
    env = {**os.environ, "CIWF_P12_PASSWORD": password}
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "openssl.cnf").write_text(OPENSSL_CONFIG)
        req = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "2"]
        made = run([*req, "-keyout", str(d / "key.pem"), "-out", str(d / "cert.pem"), "-config", str(d / "openssl.cnf")])
        if made.returncode != 0:
            sys.exit(f"::error::openssl req failed: {made.stderr.strip()}")
        export = [openssl, "pkcs12", "-export", "-inkey", str(d / "key.pem"), "-in", str(d / "cert.pem")]
        export += ["-name", IDENTITY, "-out", str(d / "id.p12"), "-passout", "env:CIWF_P12_PASSWORD"]
        # macOS `security import` cannot read OpenSSL 3's default encryption; LibreSSL has no -legacy.
        done = run([*export, "-legacy"], env=env)
        if done.returncode != 0:
            done = run(export, env=env)
        if done.returncode != 0:
            sys.exit(f"::error::openssl pkcs12 failed: {done.stderr.strip()}")
        b64 = base64.b64encode((d / "id.p12").read_bytes()).decode()
    print(f"::add-mask::{b64}\n::add-mask::{password}")
    out = os.environ.get("GITHUB_OUTPUT")
    lines = f"p12-b64={b64}\npassword={password}\nidentity={IDENTITY}\n"
    if out:
        try:
            with open(out, "a", encoding="utf-8") as f:
                f.write(lines)
        except OSError as exc:
            sys.exit(f"::error::cannot write {out}: {exc}")


def check_macos(path: str, identity: str) -> None:
    verify = run(["codesign", "--verify", "--strict", "--verbose=2", path])
    check(verify.returncode == 0, f"codesign --verify {path} failed: {verify.stderr.strip()}")
    details = run(["codesign", "-dv", "--verbose=2", path])
    text = details.stderr + details.stdout
    check("Signature=adhoc" not in text, f"{path} is ad-hoc signed")
    check(f"Authority={identity}" in text.splitlines(), f"{path} has no Authority={identity}: {text.strip()}")


def main() -> int:
    args = sys.argv[1:]
    if args[:1] == ["minisign"] and len(args) == 4:
        check_minisign(Path(args[1]), args[2], args[3])
    elif args[:1] == ["unsigned"] and len(args) == 2:
        check_unsigned(Path(args[1]))
    elif args == ["p12"]:
        make_p12()
    elif args[:1] == ["macos"] and len(args) == 3:
        check_macos(args[1], args[2])
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
