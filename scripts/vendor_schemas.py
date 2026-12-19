"""Vendor the third-party JSON Schemas that actions/validate-config and actions/contracts use (presets/schemas/).

Each schema is fetched from a pinned commit or tag and checked against its sha256. The files are
vendored as published and never edited (quality-code-policy: third-party schemas are not
re-authored).

    python3 scripts/vendor_schemas.py          # download every schema and check its digest
    python3 scripts/vendor_schemas.py --check  # offline: the vendored files match SOURCES
    python3 scripts/vendor_schemas.py --print  # print the digests of the downloaded files (when bumping a pin)
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

DEST = Path(__file__).resolve().parent.parent / "presets" / "schemas"
SCHEMASTORE = (
    "https://raw.githubusercontent.com/SchemaStore/schemastore/b195a869342b6510a541edaddae4b863a30ce188/src/schemas/json"
)
COMPOSE_GO = "https://raw.githubusercontent.com/compose-spec/compose-go/v2.18.0/schema"
RELEASE_PLEASE = "https://raw.githubusercontent.com/googleapis/release-please/v17.13.1/schemas"
MISE = "https://raw.githubusercontent.com/jdx/mise/v2026.12.12/schema"
# actions/contracts (jsonrpc kind): the released OpenRPC meta-schema and the meta-schema it declares.
OPENRPC = "https://github.com/open-rpc/meta-schema/releases/download/1.14.9"
JSON_SCHEMA_TOOLS = "https://raw.githubusercontent.com/json-schema-tools/meta-schema/1.8.3/src"

# file name -> (URL, sha256)
SOURCES: dict[str, tuple[str, str]] = {
    "github-workflow.json": (
        f"{SCHEMASTORE}/github-workflow.json",
        "dc7058e3ec7d8bd25530d63120544f2b0b8331c0ca34db0ec0850fe8e8aa5560",
    ),
    "github-action.json": (
        f"{SCHEMASTORE}/github-action.json",
        "e090fca7c184d19acf5823b5e58a9a6c06f8eab447f8c754781dd00b0c8c6b6d",
    ),
    "github-issue-forms.json": (
        f"{SCHEMASTORE}/github-issue-forms.json",
        "1ec47cf797e35bcd46d406b1766e82d494daa8fdcf226a2d70b3e51b6cfc1f84",
    ),
    "github-issue-config.json": (
        f"{SCHEMASTORE}/github-issue-config.json",
        "899e718f4b8c965413b07ec63d8f089792a10c42409270db560b9a7ec0224a5a",
    ),
    "dependabot-2.0.json": (
        f"{SCHEMASTORE}/dependabot-2.0.json",
        "891027089ecaeaf235ba78fa6ec255542a49465e6cb71ffb92606a2d9edbc1ea",
    ),
    "pre-commit-config.json": (
        f"{SCHEMASTORE}/pre-commit-config.json",
        "aab6b839447e065dd1d90bcafd3fb4514c623df82d3549b39a27dd33774dec98",
    ),
    "pre-commit-hooks.json": (
        f"{SCHEMASTORE}/pre-commit-hooks.json",
        "9707b0f2342c2644e8d5b3097d042af0bd3ccbb7b2895ff49f61681b253eca4f",
    ),
    "yamllint.json": (f"{SCHEMASTORE}/yamllint.json", "2371e0b94d758494f45536ae74cf5ddfd8dd6fa553728104dcf9b0e9fac36024"),
    "taplo.json": (f"{SCHEMASTORE}/taplo.json", "828ee0e53b6810cf84d6891ba0a5f44b4df5296550988435b093e9d72cecf1fe"),
    "gitleaks.json": (f"{SCHEMASTORE}/gitleaks.json", "ad85199ac65d6c994f0b574b0a176268bf9ba8ba0308506b0278590b5000e5ae"),
    "cargo.json": (f"{SCHEMASTORE}/cargo.json", "1c6fe69729cb1dd2afb3602a4c91d82a6ed3b4800bf98119766dec1f7877105f"),
    "cargo-lints-cargo.json": (
        f"{SCHEMASTORE}/cargo-lints-cargo.json",
        "e4c740358d80c1b55813f46f1c2efb2be3b2d601faf225eb84fb967602bb878f",
    ),
    "cargo-lints-clippy.json": (
        f"{SCHEMASTORE}/cargo-lints-clippy.json",
        "04abe3d52acab397293eb731ed8f7ea4b66b009ccd7bd043823590525463421b",
    ),
    "cargo-lints-rust.json": (
        f"{SCHEMASTORE}/cargo-lints-rust.json",
        "04b97252b58ad9e743279dbc57fbad464233df04ce74a0a7ee0b5cfa4c4450e4",
    ),
    "cargo-lints-rustdoc.json": (
        f"{SCHEMASTORE}/cargo-lints-rustdoc.json",
        "e72ee0e97e214d0c3c6340a4dd0406628062c85aa20fdb907876a7beacfabcfc",
    ),
    "quikrun.json": (f"{SCHEMASTORE}/quikrun.json", "67cf4391e674bd17b77e893e97860d6d0c12f815a777251b65563c72e522b646"),
    "compose-spec.json": (f"{COMPOSE_GO}/compose-spec.json", "49eb9a1e1de41315949f302f8e6221bb42acd6038977f7c0974e38596ec4cdf6"),
    "release-please-config.json": (
        f"{RELEASE_PLEASE}/config.json",
        "721bc363c2e56d2385ee3b2b5357f4ec4efcf2bc1580a89be0eaaf33d9866ccf",
    ),
    "mise.json": (f"{MISE}/mise.json", "e36cea2617af32897ef343efa1c3d626d63fe811e6fc7013a94843714e2e7fe0"),
    "openrpc-meta-schema.json": (
        f"{OPENRPC}/open-rpc-meta-schema.json",
        "e5f534fb0dd9dd3598d26414e278a8c96e923ee7b54bef7009c499f4c71d0f82",
    ),
    "json-schema-tools-meta-schema.json": (
        f"{JSON_SCHEMA_TOOLS}/schema.json",
        "c60549433ca5726bb3ff8959bbcdb3013b6b17fd8c3f99ae0c9604088c714738",
    ),
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--print", action="store_true", dest="show")
    args = ap.parse_args()
    bad = 0
    for name, (url, digest) in SOURCES.items():
        path = DEST / name
        if args.check:
            data = path.read_bytes() if path.is_file() else b""
        else:
            with urllib.request.urlopen(url, timeout=60) as r:
                data = r.read()
        got = sha256(data)
        if args.show:
            print(f'    "{name}": (..., "{got}"),')
            continue
        if got != digest:
            print(f"{name}: sha256 {got}, expected {digest or '(unset)'}", file=sys.stderr)
            bad += 1
            continue
        if not args.check:
            DEST.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
