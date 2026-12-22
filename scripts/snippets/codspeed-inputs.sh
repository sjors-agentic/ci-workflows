#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# yamllint disable rule:line-length
#
# codspeed.yml's input check, shared by the check job and, with static-matrix, the simulation job
# (embedded by scripts/embed.py). Inputs arrive as environment variables: MODE, ARCH, PR_MODE, PR_ARCH,
# PATHS, MACRO, IS_PR and STATIC_MATRIX; mode, arch, filtered and filters go to $GITHUB_OUTPUT.

set -euo pipefail
for pair in "mode:$MODE" "pr-mode:$PR_MODE"; do
  case "${pair#*:}" in
    simulation | memory | simulation,memory) ;;
    *) echo "::error::${pair%%:*} must be simulation, memory or simulation,memory, not '${pair#*:}': walltime runs through macro"; exit 1 ;;
  esac
done
for pair in "arch:$ARCH" "pr-arch:$PR_ARCH"; do
  jq -se 'length == 1 and (.[0] | type == "array" and length > 0 and all(.[]; . == "x64" or . == "arm64"))' <<<"${pair#*:}" >/dev/null \
    || { echo "::error::${pair%%:*} must be a JSON list of x64 and arm64, not '${pair#*:}'"; exit 1; }
done
case "$MACRO" in
  none | gen1 | gen2 | both) ;;
  *) echo "::error::macro must be none, gen1, gen2 or both, not '$MACRO'"; exit 1 ;;
esac
if [ -n "$PATHS" ]; then
  jq -se 'length == 1 and (.[0] | type == "array" and length > 0 and all(.[]; type == "string" and . != ""))' <<<"$PATHS" >/dev/null \
    || { echo "::error::paths must be a JSON list of globs, not '$PATHS'"; exit 1; }
fi
# paths filtering and the macro plan need the check job, which static-matrix skips.
if [ "${STATIC_MATRIX:-false}" = true ]; then
  if [ -n "$PATHS" ]; then echo "::error::static-matrix needs empty paths: the check job filters by paths"; exit 1; fi
  if [ "$MACRO" != none ]; then echo "::error::static-matrix needs macro none, not '$MACRO': the check job plans the macro jobs"; exit 1; fi
fi
if [ "$IS_PR" = true ]; then mode=$PR_MODE arch=$PR_ARCH; else mode=$MODE arch=$ARCH; fi
filtered=false
if [ "$IS_PR" = true ] && [ -n "$PATHS" ]; then filtered=true; fi
{
  echo "mode=$mode"
  echo "arch=$(jq -c . <<<"$arch")"
  echo "filtered=$filtered"
  echo "filters=$(jq -c '{bench: .}' <<<"${PATHS:-[]}")"
} >> "$GITHUB_OUTPUT"
