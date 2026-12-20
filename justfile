# Local checks for sjors-agentic/ci-workflows. `just check` runs what self-test's lint job runs.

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

# Validate the Renovate files, then run the preset's package rules through Renovate's own evaluator.
renovate:
    npx --yes --package renovate@{{renovate_version}} -- renovate-config-validator --strict renovate.json renovate/default.json renovate/ci-workflows.json
    LOG_LEVEL=fatal RENOVATE_VERSION={{renovate_version}} npx --yes --package renovate@{{renovate_version}} -- node scripts/renovate_rules_check.mjs

# Self-test the shared config presets and the prek hooks against their fixtures. Needs the tools
# in fixtures/presets/mise.toml (`mise install -C fixtures/presets`), cargo with clippy, npx, uvx.
# The hook cases install the hooks from HEAD, so commit first.
presets *cases:
    uv run --frozen scripts/preset_selftest.py {{cases}}

# Stand-ins for the business-rules-ci recipes, for self-test-contracts.yml's workflow-cel job.
# The bundle is built in CI and never committed, so each cel-engines cell must receive it.
[private]
selftest-cel-drift:
    test -f fixtures/contracts/workflow/rules/a.cel

[private]
selftest-cel-check:
    ! grep -rn BAD fixtures/contracts/workflow/rules

[private]
selftest-cel-bundle:
    mkdir -p .ciwf-cel-bundle && sha256sum fixtures/contracts/workflow/rules/a.cel > .ciwf-cel-bundle/sources.txt

[private]
selftest-cel-suite engine:
    test -s .ciwf-cel-bundle/sources.txt
    case "{{engine}}" in python) echo "suite on {{engine}}" ;; *) echo "no {{engine}} engine"; exit 2 ;; esac

[private]
selftest-cel-conformance:
    true

[private]
selftest-cel-cli-tests:
    command -v cel-expr
