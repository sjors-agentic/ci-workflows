#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# The shared Taskfiles load, and the entry points run their language tasks in order
# (docs/taskfiles.md).
#   selftest_taskfiles.sh        includes taskfiles/ by local path, from fixtures/taskfiles.
#   selftest_taskfiles.sh <sha>  includes the same files by remote URL at that pushed commit,
#                                each pinned with `checksum:`.
# A pinned checksum skips Task's trust prompt, so the remote run trusts no host and reads no
# stdin: an include that is not pinned exits 104 instead of running. The checksum comes from the
# same URL, so the remote run proves that the files load remotely, not that they match the
# checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
fixture=fixtures/taskfiles

if [ "$#" -gt 1 ]; then echo "usage: $0 [<40-hex commit sha>]" >&2; exit 2; fi
if [ "$#" -eq 1 ]; then
  sha=$1
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo "not a full commit sha: $sha" >&2; exit 2; }
  base="https://raw.githubusercontent.com/sjors-agentic/ci-workflows/$sha/taskfiles"
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  mkdir -p "$tmp/bun"
  for f in Taskfile.yml bun/Taskfile.yml; do
    while IFS= read -r line; do
      if [[ $line =~ ^([[:space:]]*)taskfile:\ (\.\./)+taskfiles/([a-z-]+\.yml)$ ]]; then
        indent=${BASH_REMATCH[1]}
        name=${BASH_REMATCH[3]}
        sum=$(curl --proto '=https' --tlsv1.2 -fsSL --retry 3 "$base/$name" | shasum -a 256 | cut -d' ' -f1)
        printf '%staskfile: %s/%s\n%schecksum: %s\n' "$indent" "$base" "$name" "$indent" "$sum"
      else
        printf '%s\n' "$line"
      fi
    done < "$fixture/$f" > "$tmp/$f"
  done
  if grep -rn 'taskfile: \.\.' "$tmp"; then echo "a fixture include is still a local path" >&2; exit 1; fi
  fixture=$tmp
  unset TASK_REMOTE_TRUSTED_HOSTS TASK_REMOTE_OFFLINE
  export TASK_REMOTE_CACHE_DIR="$tmp/.cache"
  exec </dev/null
fi

cd "$fixture"
out=$(task --color=false --dry ci 2>&1) || { echo "$out"; exit 1; }
order=$(echo "$out" | sed -nE 's/^task: \[(lint|check-[a-z]*|test-[a-z]*)\].*/\1/p' | uniq | tr '\n' ' ')
want="lint check-rust check-python check-ts check-go check-shell check-terraform test-rust test-python test-ts test-go test-shell test-terraform "
[ "$order" = "$want" ] || { echo "ci ran: $order"; echo "wanted: $want"; exit 1; }
task --dry check-terraform
task --dry docs-build
out=$(task --color=false --taskfile bun/Taskfile.yml --dry test 2>&1) || { echo "$out"; exit 1; }
grep -q 'bun test' <<<"$out" || { echo "Bun tasks missing"; exit 1; }
