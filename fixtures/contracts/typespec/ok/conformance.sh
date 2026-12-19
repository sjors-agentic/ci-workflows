#!/usr/bin/env bash
# Gate 10 for the fixture: every corpus document's verdict equals its label (the directory name),
# against the published bundle with RunRequest as the entry point.
set -euo pipefail
# shellcheck disable=SC2016 # $defs is a JSON pointer, not a shell variable

js=(mise exec aqua:sourcemeta/jsonschema@17.3.3 -- jsonschema)
"${js[@]}" validate generated/schema/runs.schema.json --entrypoint '/$defs/RunRequest' corpus/valid
"${js[@]}" validate generated/schema/runs.schema.json --entrypoint '/$defs/RunRequest' --invalid corpus/invalid
