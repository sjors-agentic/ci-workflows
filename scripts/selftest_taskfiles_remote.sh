#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Runs the remote Taskfile self-test from a worktree of one commit, so its fixtures, its expected
# order and the includes it requests all come from that commit (selftest_taskfiles.sh <sha>).
# In a pull request's run the checkout is the merge commit, which can differ from the head: a
# file the base added after the branch point does not exist at the head.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "$#" -ne 1 ]; then echo "usage: $0 <40-hex commit sha>" >&2; exit 2; fi
sha=$1
[[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo "not a full commit sha: $sha" >&2; exit 2; }

if ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
  git fetch --no-tags --depth=1 origin "$sha"
fi
# A head that branched before the remote self-test has the Taskfiles but not this check's script, so
# there is nothing of the head's to run. Running the base's script on the head's fixtures would test
# the head against expectations it never had (the LANGS guard, its fixtures). Skip, and say why.
if ! git cat-file -e "$sha:scripts/selftest_taskfiles.sh" 2>/dev/null; then
  echo "::notice title=Remote Taskfile self-test skipped::commit $sha has no scripts/selftest_taskfiles.sh, so it predates the remote self-test; the local check on the merge commit still ran"
  exit 0
fi
tmp=$(mktemp -d)
trap 'git worktree remove --force "$tmp/head" 2>/dev/null || true; rm -rf -- "$tmp"' EXIT
git worktree add --detach "$tmp/head" "$sha"
bash "$tmp/head/scripts/selftest_taskfiles.sh" "$sha"
