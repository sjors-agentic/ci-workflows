# Contracts presets

Files that `actions/contracts` ships for the contracts check ([design §15.2](../../docs/contracts.md)).

| File | Used by | What it does |
|---|---|---|
| `oasdiff-severity.txt` | gate 6, when the repository has no `oasdiff-severity.txt` | Promotes `request-property-removed` to an error. oasdiff reports it as a warning, which `--fail-on ERR` ignores (toolchain-api, Breaking changes (HTTP)). oasdiff reads one `<check id> <level>` per line and accepts no comments. |

The OpenRPC meta-schema and the JSON Schema Tools meta-schema it declares are vendored with the
other third-party schemas in `presets/schemas/` (`scripts/vendor_schemas.py`).
