# Local checks for srobroek/ci-workflows. `just check` runs what self-test's lint job runs.

renovate_version := "45.35.2"

# Run every local check.
check: test generated lint renovate

# Unit tests for scripts/ciwf.
test:
    uv run --frozen pytest

# Regenerate the embedded scripts, the paths list and the interface docs.
generate:
    python3 scripts/embed.py
    python3 scripts/gen_paths.py
    uv run --frozen scripts/gen_docs.py

# Fail when a generated file is out of date.
generated:
    python3 scripts/embed.py --check
    python3 scripts/gen_paths.py --check
    uv run --frozen scripts/gen_docs.py --check
    python3 scripts/vendor_schemas.py --check

# actionlint, zizmor, ruff and pyright.
lint:
    actionlint .github/workflows/*.yml
    zizmor --offline --min-severity low .github/workflows/
    uvx ruff@0.17.7 check scripts tests hooks
    uvx ruff@0.17.7 format --check scripts tests hooks
    uv run --frozen --with pyright==1.1.414 pyright

# Validate the Renovate files.
renovate:
    npx --yes --package renovate@{{renovate_version}} -- renovate-config-validator --strict renovate.json renovate/default.json renovate/ci-workflows.json

# Self-test the shared config presets and the prek hooks against their fixtures. Needs the tools
# in fixtures/presets/mise.toml (`mise install -C fixtures/presets`), cargo with clippy, npx, uvx.
# The hook cases install the hooks from HEAD, so commit first.
presets *cases:
    uv run --frozen scripts/preset_selftest.py {{cases}}
