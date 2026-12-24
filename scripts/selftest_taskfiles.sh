#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# The shared Taskfiles load, the entry points run their language tasks in order, and check, test
# and ci fail when LANGS is unset or empty, and lint ignores an inherited CI_SKIP (docs/taskfiles.md).
#   selftest_taskfiles.sh        includes taskfiles/ by local path, from fixtures/taskfiles.
#   selftest_taskfiles.sh <sha>  includes the same files by remote URL at that pushed commit,
#                                each pinned with `checksum:`. It reads the fixtures from the
#                                checkout it runs in, so run it from a worktree of <sha>
#                                (selftest_taskfiles_remote.sh does).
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
  mkdir -p "$tmp/bun" "$tmp/nolangs" "$tmp/emptylangs"
  for f in Taskfile.yml bun/Taskfile.yml nolangs/Taskfile.yml emptylangs/Taskfile.yml; do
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
CIWF_PACKAGE_CONTENTS=true task --dry package:contents
out=$(task --color=false --taskfile bun/Taskfile.yml --dry test 2>&1) || { echo "$out"; exit 1; }
grep -q 'bun test' <<<"$out" || { echo "Bun tasks missing"; exit 1; }

# An unset or empty LANGS is an error. Left alone, `for: {var: LANGS}` runs zero iterations and exits 0.
fails_closed() {
  local want=$1 out; shift
  if out=$("$@" 2>&1); then echo "passed, but should fail: $*"; echo "$out"; exit 1; fi
  grep -q "$want" <<<"$out" || { echo "failed without '$want': $*"; echo "$out"; exit 1; }
}
for t in check test ci; do
  fails_closed 'missing required variables: LANGS' task --color=false --dry --taskfile nolangs/Taskfile.yml "$t"
  fails_closed 'LANGS is empty' task --color=false --dry --taskfile emptylangs/Taskfile.yml "$t"
  fails_closed 'LANGS is empty' env 'LANGS= ' task --color=false --dry --taskfile nolangs/Taskfile.yml "$t"
done

# A LANGS value is data: the precondition must not hand it to a shell. The task then fails for want of
# a check-<word> task; what matters is that the command substitution did not run.
marker=$(mktemp -u)
task --color=false --dry --taskfile nolangs/Taskfile.yml check "LANGS=\$(touch $marker)" >/dev/null 2>&1 || true
if [ -e "$marker" ]; then rm -f -- "$marker"; echo "LANGS reached a shell: the precondition ran a command substitution"; exit 1; fi

# The skip list is inline: an inherited CI_SKIP must not change what lint skips.
for t in lint lint-changed; do
  out=$(CI_SKIP=none task --color=false --dry "$t" 2>&1) || { echo "$out"; exit 1; }
  grep -q '^task: \[[a-z-]*\] SKIP=gitleaks-staged prek run ' <<<"$out" || { echo "$t read CI_SKIP:"; echo "$out"; exit 1; }
done
