#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# An untrusted run saves no cache (docs/caching.md#self-test): list the caches on REF and fail on any
# created since this run attempt started. REF defaults to the pull request's merge ref; a hosted
# merge group passes its gh-readonly-queue ref, because a hosted merge group restores only. Every
# self-test shard runs it as its last job before the gate, so a write by any workflow it calls fails
# that shard.
# Needs GH_TOKEN, REPO, RUN_ID, ATTEMPT, and PR or REF; the job needs `actions: read`.
set -euo pipefail
ref=${REF:-refs/pull/${PR:?}/merge}
started=$(gh api "repos/$REPO/actions/runs/$RUN_ID/attempts/$ATTEMPT" --jq .run_started_at)
gh api --paginate "repos/$REPO/actions/caches?ref=$ref&per_page=100" --jq '.actions_caches[]' > caches.jsonl
saved=$(jq -r --arg started "$started" 'select(.created_at >= $started) | "\(.key) (\(.created_at))"' caches.jsonl)
echo "caches on $ref: $(wc -l < caches.jsonl); created by this run attempt: $(grep -c . <<<"$saved" || true)"
if [ -n "$saved" ]; then while IFS= read -r l; do echo "::error::a ${EVENT:-pull_request} run saved $l"; done <<<"$saved"; exit 1; fi
