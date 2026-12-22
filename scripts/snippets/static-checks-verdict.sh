#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# static-checks.yml's Verdict step (embedded by scripts/embed.py; tests/test_static_checks.py runs it).
# CIWF_PARTS is a JSON array of {"part", "enabled", "outcome", "verdict"}, one entry per part. An enabled
# part passes only when its step outcome is success: a failed, cancelled or skipped part fails the job.
# A disabled part reads `off`, never pass.

set -euo pipefail
rows=$(jq -r '.[] | [.part, (if .enabled != true then "off" elif (.outcome // "") == "" then "skipped" else .outcome end), (.verdict // "")] | @tsv' <<<"$CIWF_PARTS")
failed=""
{
  echo "### static-checks"
  echo ""
  echo "| Part | Step | Verdict |"
  echo "|---|---|---|"
} >> "$GITHUB_STEP_SUMMARY"
while IFS=$'\t' read -r part outcome verdict; do
  [ -n "$part" ] || continue
  echo "| $part | $outcome | ${verdict:--} |" >> "$GITHUB_STEP_SUMMARY"
  case "$outcome" in
    success | off) ;;
    *) failed="$failed $part" ;;
  esac
done <<<"$rows"
if [ -n "$failed" ]; then
  echo "::error::static-checks failed:$failed"
  exit 1
fi
echo "static-checks passed"
