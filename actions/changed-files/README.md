# actions/changed-files

Lists the files a pull request, merge group or push changed, as a JSON array. Other blocks read it:
mutation diffs, Stryker and mutmut paths, scoped stress runs. It wraps
[tj-actions/changed-files](https://github.com/tj-actions/changed-files). It is not the lane
selector: `plan.yml` still decides which lanes run.

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      fetch-depth: 0
      persist-credentials: false
  - id: changed
    uses: sjors-agentic/ci-workflows/actions/changed-files@<40-hex> # vX.Y.Z
    with:
      files: |
        src/**/*.py
        !src/**/test_*.py
  - if: ${{ steps.changed.outputs.any-changed == 'true' }}
    env:
      CHANGED_FILES: ${{ steps.changed.outputs.files }}
    run: |
      printf '%s' "$CHANGED_FILES" | jq -r '.[]' > changed.txt  # one path per line, for the next step
```

The job needs `permissions: contents: read`. The action takes no secrets. The tool writes
`git config --global`, so the action points it at a copy of the global config in `RUNNER_TEMP`.
A persistent runner's `~/.gitconfig` stays as it was.

## The checkout

Run `actions/checkout` first, with `fetch-depth: 0`. The tool can fetch more history itself, but
only with credentials left in the checkout, and callers check out with `persist-credentials: false`.
So the action sets `skip_initial_fetch` and compares what is already there. A base commit that
the checkout lacks, such as the `before` commit of a force-push, fails the
step, not an empty list. Without a checkout the action fails at once instead of
falling back to the REST API.

The action fails when `head-sha` needs a parent that a shallow checkout lacks. Fetch the history
or pass `base-sha`.

## What it compares

| Event | Base | Head | Comparison |
|---|---|---|---|
| `pull_request` | the pull request's base commit | `HEAD`, the merge commit | `base...head` |
| `merge_group` | the [merge_group diff base](../../docs/plan.md#the-merge_group-diff-base), or all files without one | `HEAD` | `base..head` |
| `push` | `github.event.before` | `HEAD` | `base..head` |
| a push that creates its branch | nothing: every file of `head` | `HEAD` | all files |
| anything else | the parent of `head` | `HEAD` | `base..head` |

`base-sha` and `head-sha` override the table. With `head-sha` set, the parent is that commit's
parent, not the parent of the checkout's `HEAD`. A commit without a parent, such as the first
commit of a repository, lists all its files.

A push that creates a branch has no `before` commit, and the commits it brings have no known
parent. The action lists every file of `head`, a superset of what the push changed. Pass
`base-sha`, for example the branch point, for a narrower list.

`base...head` diffs from the merge base, so a pull request lists only its own changes.
`base..head` diffs the two trees. After a push with diverged history, the list also holds
changes that were on `before` only.

The list leaves out deleted files, because the blocks that read it open each path. It holds every
file that exists in `head` and differs from `base`. That includes a file whose type changed, such
as a symlink replaced by a regular file. The tool reports a type change apart, so the action merges
two lists from files the tool writes into `RUNNER_TEMP`.

## The `base-sha` output

`base-sha` is the commit that the list compares `head` with. Use it wherever a later step needs a base:

- deleted files
- a comparison with a release tag
- a dependency review

Before the `files` filter, a two-dot diff from `base-sha` to `head` names the same changes as the
list, plus the deletions. Do
not compute a second base. On `merge_group`, `github.event.merge_group.base_sha` is the entry
ahead in the queue, not the [queue base](../../docs/plan.md#the-merge_group-diff-base).

| Event, without the `base-sha` input | `base-sha` output |
|---|---|
| `pull_request` | the merge base of the pull request's base commit and `head` |
| `merge_group` | the queue base |
| `push` | `github.event.before` |
| anything else | the parent of `head` |

With the `base-sha` input, the output repeats it. On an event with a pull request, it is the merge
base of the input and `head`.

The output is empty when there is no base commit to compare with:

- a merge group without a queue base
- a push that creates its branch
- a `head` without a parent

**Treat an empty `base-sha` as "run in full".** The list then holds every file of `head`. A diff
for deleted files has nothing to compare with. `any-changed` can also be `false` after a deletion.
So test `base-sha` first, and run the full check when it is empty.

The list leaves out deleted files. Get them from the same base. Put these steps after the checkout
and the `changed` step of the first example:

```yaml
  - id: deleted
    if: ${{ steps.changed.outputs.base-sha != '' }}
    shell: bash  # read -d is not in sh, the default in a container job
    env:
      BASE: ${{ steps.changed.outputs.base-sha }}
    run: |
      git diff --name-only -z --no-renames --diff-filter=D "$BASE" HEAD > "$RUNNER_TEMP/deleted"
      while IFS= read -r -d '' path; do
        case "${path##*/}" in
          test_*.py) continue ;;  # the !src/**/test_*.py of the files input
        esac
        case "$path" in
          src/*.py) echo "any=true" >> "$GITHUB_OUTPUT" ;;
        esac
      done < "$RUNNER_TEMP/deleted"
  - name: full check
    if: ${{ steps.changed.outputs.base-sha == '' }}  # no base: whatever any-changed says
    run: make check
  - name: check of the change
    if: >-
      ${{ steps.changed.outputs.base-sha != '' &&
          (steps.changed.outputs.any-changed == 'true' || steps.deleted.outputs.any == 'true') }}
    run: make check-changed
```

`make check` and `make check-changed` stand for the repository's own commands. `-z` ends each name
with a NUL byte and does not quote it. The loop reads a name with quotes or backslashes as it is. `--no-renames` keeps the old path of a renamed file in the deleted list. With
`head-sha` set, use it in place of `HEAD`.

## Use the list safely

In March 2025 an attacker moved the tags of `tj-actions/changed-files` to a commit that dumped
runner secrets (CVE-2025-30066). Two rules follow:

- The action pins the tool by SHA. The pin moves only through a Renovate PR, after someone has read
  the release.
- A file name is data. Pass the list through `env:`, as in the example, or write it to a file.
  Never write `${{ steps.x.outputs.files }}` into a shell line: a name such as `$(touch pwned).py`
  would run.

The JSON holds names verbatim, such as `report(1).py` or a name with accents. The action turns off the
tool's `safe_output` and `quotepath` for that. Git sets one limit. Git quotes a name that
holds a double quote, a backslash or a control character, such as `"a\"b.py"`. Such a name does
not open as is.

## Never

- Check out, fetch, or change the working tree, the index, the refs or the runner's own global Git
  config. Where there is no commit to compare with, it adds one unreachable empty commit to the
  object store.
- Pick lanes. Use `plan.yml`.
- Use a token other than the job's read-only one.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `files` | string | `""` | Newline list of glob patterns that narrow the list. Empty means every changed file. |
| `base-sha` | string | `""` | Commit to compare against. Empty picks the event's base commit, or the previous commit for events without one. |
| `head-sha` | string | `HEAD` | Commit to compare. HEAD is the checked-out commit. |

#### Outputs

| Output | Description |
|---|---|
| `files` | JSON array of the changed files, relative to the repository root. Deleted files are not in it. |
| `any-changed` | 'true' when the list has at least one file, otherwise 'false'. |
| `count` | Number of files in the list. |
| `base-sha` | Commit that the list compares head with. For a pull request it is the merge base. It can be empty. Treat empty as run in full. See README.md. |

<!-- interface:end -->
