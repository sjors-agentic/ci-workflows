#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# fetch-pinned.sh <url> <sha256> <dest-file>: a pinned tool download, verified, through the tool cache.
#
#   1. $CIWF_TOOL_CACHE/sha256/<sha256> exists: copy it to dest and verify it. A cached file that fails
#      verification is never used: it is deleted (a warning when it cannot be) and the file is fetched again.
#   2. Otherwise download with retries, then verify. A download that fails verification exits 1 and leaves no dest.
#   3. A verified download is stored at $CIWF_TOOL_CACHE/sha256/<sha256>, written under a temp name in that
#      directory and moved into place, so it lands whole or not at all. A cache that cannot be written (read-only,
#      full) costs a warning, not the step.
#
# The cache key is the pinned digest itself: a version bump is a new entry, and a poisoned entry cannot pass
# the check. CIWF_TOOL_CACHE is set by the runner's environment (the gh-runner-pool image); unset means no
# cache (docs/caching.md, "Tool downloads").
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "usage: fetch-pinned.sh <url> <sha256> <dest-file>" >&2
  exit 2
fi
url=$1 sha=$2 dest=$3

# The digest becomes a path component: only 64 lowercase hex digits may.
case "$sha" in
  *[!0-9a-f]* | "") echo "::error::fetch-pinned: '$sha' is not a lowercase sha256" >&2; exit 2 ;;
esac
if [ "${#sha}" -ne 64 ]; then
  echo "::error::fetch-pinned: '$sha' is not a lowercase sha256" >&2
  exit 2
fi

verify() { # file
  if command -v sha256sum >/dev/null; then
    echo "$sha  $1" | sha256sum -c - >/dev/null 2>&1
  else
    echo "$sha  $1" | shasum -a 256 -c - >/dev/null 2>&1
  fi
}

cache=${CIWF_TOOL_CACHE:-}
entry=""
if [ -n "$cache" ]; then entry="$cache/sha256/$sha"; fi

if [ -n "$entry" ] && [ -f "$entry" ]; then
  if cp -- "$entry" "$dest" && verify "$dest"; then
    echo "fetch-pinned: ${dest##*/} from the tool cache"
    exit 0
  fi
  rm -f -- "$dest"
  if rm -f -- "$entry" 2>/dev/null; then
    echo "::warning::fetch-pinned: the cached ${dest##*/} failed its checksum; deleted, fetching it again"
  else
    echo "::warning::fetch-pinned: the cached ${dest##*/} failed its checksum and cannot be deleted; fetching it again"
  fi
fi

curl --proto '=https' --tlsv1.2 --retry 4 --retry-all-errors --retry-delay 3 --connect-timeout 20 --max-time 120 -fsSLo "$dest" "$url"
if ! verify "$dest"; then
  echo "::error::fetch-pinned: $url does not match sha256 $sha"
  rm -f -- "$dest"
  exit 1
fi

if [ -n "$entry" ]; then
  tmp=""
  if mkdir -p -- "$cache/sha256" 2>/dev/null \
    && tmp=$(mktemp "$cache/sha256/.tmp.XXXXXX" 2>/dev/null) \
    && cp -- "$dest" "$tmp" 2>/dev/null \
    && chmod 0644 "$tmp" \
    && mv -f -- "$tmp" "$entry"; then
    echo "fetch-pinned: stored ${dest##*/} in the tool cache"
  else
    echo "::warning::fetch-pinned: $cache is not writable; ${dest##*/} is not cached"
    if [ -n "$tmp" ]; then rm -f -- "$tmp"; fi
  fi
fi
