#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# A pull_request run saves no cache (docs/caching.md#self-test): list the caches on the pull request's
# merge ref and fail on any created since this run attempt started. Every self-test shard runs it as its
# last job before the gate, so a write by any workflow it calls fails that shard.
# Needs GH_TOKEN, REPO, RUN_ID, ATTEMPT and PR; the job needs `actions: read`.
set -euo pipefail
started=$(gh api "repos/$REPO/actions/runs/$RUN_ID/attempts/$ATTEMPT" --jq .run_started_at)
gh api --paginate "repos/$REPO/actions/caches?ref=refs/pull/$PR/merge&per_page=100" --jq '.actions_caches[]' > caches.jsonl
saved=$(jq -r --arg started "$started" 'select(.created_at >= $started) | "\(.key) (\(.created_at))"' caches.jsonl)
echo "caches on refs/pull/$PR/merge: $(wc -l < caches.jsonl); created by this run attempt: $(grep -c . <<<"$saved" || true)"
if [ -n "$saved" ]; then while IFS= read -r l; do echo "::error::a pull_request run saved $l"; done <<<"$saved"; exit 1; fi
