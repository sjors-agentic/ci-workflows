# homebrew-tap-test.yml

Checks the formulae or casks of a Homebrew tap on `macos-latest`, or on Homebrew for Linux with
`runs-on: ubuntu-latest`. It runs `brew style`, `brew audit --online`, `brew install` and
`brew uninstall` (design §2.2, §8.4). It needs no secret.
Call it on `pull_request` in a tap. It then installs the PR that `publish-homebrew` opened before
that PR merges.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: tap-test
on:
  pull_request:
permissions: {}
jobs:
  tap-test:
    uses: sjors-agentic/ci-workflows/.github/workflows/homebrew-tap-test.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: cask
```

## Job

`audit` runs on the runner that `runs-on` names (default `macos-latest`) with `contents: read`. It runs
these steps:

1. It checks out the caller with full history, for the diff.
2. It picks the files. A file is a `.rb` file under `tap-dir` that one of `paths` matches. On a pull
   request, `changed-only: true` keeps only the files the change touched. The merge queue and any
   other event check every file. Nothing to check gives a notice and a success.
3. On a Linux runner it puts Homebrew on `PATH` ([below](#homebrew-for-linux)).
4. It copies `tap-dir` into a temporary git repository and runs `brew tap ciwf-test/tap <that path>`.
   A tap's real name does not matter to the checks. The copy leaves the checkout untouched.
5. For each file it runs `brew style` and `brew audit --online` (`online: false` drops `--online`),
   with `--formula` or `--cask`. The
   audit step passes the job token as `HOMEBREW_GITHUB_API_TOKEN`: `--online` calls the GitHub API,
   and without a token a hosted runner's shared IP runs out of its hourly limit ("API rate limit
   exceeded"). The tap's own Ruby runs in that step and can read the token, which has
   `contents: read`: in a private repository that reads private contents, and a fork pull request
   can spend the caller's API quota (it cannot write).
6. With `install: true` it runs `brew install` and `brew uninstall`. A formula also runs `brew test`.

A failure does not stop the loop. Every file gets its checks, and then the step fails. The job sets
`HOMEBREW_NO_AUTO_UPDATE`, `HOMEBREW_NO_ANALYTICS`, `HOMEBREW_NO_ENV_HINTS` and
`HOMEBREW_NO_INSTALL_CLEANUP`. It leaves `HOMEBREW_NO_INSTALL_FROM_API` unset: that variable only
switches `homebrew/core` and `homebrew/cask` to large local clones, which a tap file does not need.

## Homebrew for Linux

`runs-on: ubuntu-latest` runs the same steps on Homebrew for Linux. The default is `macos-latest`, so
a caller that does not set the input sees no change. Like the other `runs-on` inputs, it takes a bare
label or JSON. The workflow decodes a value that starts with `[`, `{` or `"`, so `'"ubuntu-latest"'`
and `'["ubuntu-latest"]'` both work.

- The `ubuntu-latest` image ships Homebrew at `/home/linuxbrew/.linuxbrew`, but not on every step's
  `PATH`. A step that runs only when `runner.os == 'Linux'` and a file matched does these things
  before the first `brew` call:
  - It runs `brew shellenv` from that prefix.
  - It appends `bin` and `sbin` to `$GITHUB_PATH`.
  - It appends `HOMEBREW_PREFIX`, `HOMEBREW_CELLAR` and `HOMEBREW_REPOSITORY` to `$GITHUB_ENV`.

  It fails with an error when the image has no Homebrew. It adds no action, so there is no new pin
  and no download.
- Nothing else in the job depends on the OS. The file selection is Python, and `tar`, `jq` and `git`
  behave the same on both runners.
- Make the formula install on Linux. A formula that downloads a macOS-only asset, or needs macOS
  frameworks, fails `brew install` there. A macOS cask cannot install there, so a cask tap splits
  as in [Cask split](#cask-split).
- **`brew audit` skips the macOS-only checks on Linux.** A pass on Linux is not a pass on macOS.
  `brew install` and `brew test` also exercise the Linux build only. Keep a macOS run, as the split
  below does.

### Formula split

A hosted macOS arm64 runner can queue for longer than the merge queue allows. A required check that
waits on it can eject a pull request from the queue. So a tap runs both systems and requires them
at different points:

| When | Runner | Required |
| --- | --- | --- |
| `pull_request` and `merge_group` | `ubuntu-latest` | yes: the blocking check |
| nightly `schedule` | `macos-latest` | no: report-only, so a macOS break shows up the next morning |
| the release | `macos-latest` | yes: the release waits for it |

```yaml
jobs:
  tap-test-linux:
    uses: sjors-agentic/ci-workflows/.github/workflows/homebrew-tap-test.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: formula
      runs-on: ubuntu-latest
  tap-test-macos:
    if: ${{ github.event_name == 'schedule' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/homebrew-tap-test.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: formula
```

The release workflow calls the macOS job without the `if`. Its trigger and its needs are the tap's
to define.

### Cask split

A macOS cask cannot install on Linux. A required check must not wait for a hosted macOS runner. So a
cask tap checks the file on Linux and leaves the artifact to macOS:

| When | Runner | Inputs | What runs |
| --- | --- | --- | --- |
| `pull_request`, `merge_group` and `push` | `ubuntu-latest` | `install: false`, `online: false` | `brew style` and an offline `brew audit --cask <name>` |
| nightly when changed, the release and `workflow_dispatch` | `macos-latest` | the defaults | `brew style`, `brew audit --online --cask <name>`, install and uninstall |

The job names each cask on the command line. Keep it so: `brew audit --tap` and `--changed` skip
macOS-only casks on Linux. CI here has not run the first row on a macOS-only cask: `brew style` plus
the offline audit on Ubuntu is untested for one. Try it on your tap before you require it.

The second row needs macOS:

- For a cask, `--online` downloads the artifact and opens it to check the app or package inside. It
  checks the architectures, the minimum macOS version and the case of the file names. Those checks
  use macOS tools, such as `hdiutil` for a disk image and `lipo` for a binary.
- Signature and notarization checks use `codesign`, `spctl` and `gktool`, which only macOS has.
  `brew audit` runs them for Homebrew's official taps only. This workflow does not check the
  signature of a third-party cask.
- The install step installs a macOS app or package.

```yaml
jobs:
  since:
    uses: sjors-agentic/ci-workflows/.github/workflows/nightly-since.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      actions: read
    with:
      max-age-hours: 0
  cask-linux:
    if: ${{ github.event_name == 'pull_request' || github.event_name == 'merge_group' || github.event_name == 'push' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/homebrew-tap-test.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: cask
      runs-on: ubuntu-latest
      install: false
      online: false
  cask-macos:
    needs: since
    if: ${{ !cancelled() && (github.event_name == 'workflow_dispatch' || github.event_name == 'schedule' && (needs.since.result != 'success' || needs.since.outputs.changed != 'false')) }}
    uses: sjors-agentic/ci-workflows/.github/workflows/homebrew-tap-test.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: cask
```

A dispatch always runs the macOS job. A schedule skips it only when
[nightly-since](nightly-since.md) succeeds and answers `changed: false`: with `max-age-hours: 0`, an unchanged
head never runs again. The release workflow calls the macOS job without the `if`. It needs
`contents: read` only.

### Self-test

`homebrew-tap-test-linux` in `self-test.yml` calls the workflow with `runs-on: '"ubuntu-latest"'`
(the JSON form) on `fixtures/homebrew/tap`, in the lane `homebrew`. It is in the core shard. The required check
`self-test` waits for it when a file it uses changes, on a pull request and in the merge queue.
The macOS case, `tap-test` in `self-test-homebrew.yml`, runs on a release-please PR, on dispatch, and
nightly when the head changed. It is report-only: its result does not fail `self-test-homebrew`. It
is a block self-test, and no required check waits for one
([self-test path filters](README.md#self-test-path-filters)).

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `kind` | string | required | formula or cask. Casks are checked with --cask. |
| `paths` | string | `""` | Space-separated globs of the files to check, relative to tap-dir (`**` crosses `/`). Empty: Formula/** for a formula, Casks/** for a cask. |
| `install` | boolean | `true` | Install each file with brew and uninstall it again (a formula also runs brew test). A cask tap on Linux passes false: a macOS cask cannot install there. |
| `online` | boolean | `true` | Run brew audit with --online, which calls the GitHub API and downloads what it checks. A cask tap on Linux passes false: the online cask checks need macOS tools. |
| `tap-dir` | string | `.` | The tap root inside the caller's checkout. The self-test points it at a fixture. |
| `changed-only` | boolean | `true` | On a pull request, check only the files the change touched. The merge queue and any other event check every file. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `timeout-minutes` | number | `30` | Job timeout. |
| `runs-on` | string | `macos-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). macos-latest runs Homebrew on macOS. ubuntu-latest runs Homebrew on Linux, from the copy the image ships, and brew audit skips its macOS-only checks there. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
