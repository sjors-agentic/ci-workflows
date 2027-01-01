# release-verified-run.yml

Finds the successful `merge_group` run of a workflow whose `head_sha` is the release tag's commit.
It downloads that run's one artifact `name` by its id, and uploads its files to the calling run as
one artifact. A release tag's workflow calls it instead of building and testing again, then signs,
attests and uploads exactly those files.

It fails closed, and names the run it looked for, when:

- no run of `workflow` in this repository has event `merge_group`, conclusion `success`, run
  attempt 1 and `head_sha` equal to `sha`, after [the wait](#waiting-for-the-merge-group-run) for
  one that is still going. A `pull_request` run, a fork's included, does not count. Nor does a
  `push` or `workflow_dispatch` run, a rerun, or a run of another workflow with the same name;
- the runs or the run's artifacts cannot be listed, or the list has a next page;
- the run has no unexpired artifact `name`, or more than one;
- after the download, the run is no longer that first attempt: a rerun started meanwhile;
- the artifact holds no files.

When more than one run matches, it takes the newest. Each was built from the same commit.

A rerun counts for nothing because its artifacts can come from either attempt. When the queue
run of a release entry fails, fix the cause and queue the entry again: the new merge group is a
new run.

## Why the tag's commit is the tested commit

A merge queue tests each entry on a temporary `gh-readonly-queue/<base>/pr-<n>-<sha>` branch. When
the entry's checks pass, GitHub merges that temporary branch into the base branch
([Managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)).
The base branch then points at the commit that the `merge_group` run tested: its `head_sha`.
release-please tags that commit.

Under the grouping strategy `ALLGREEN`, each entry's own commit must pass the required checks
([merge queue rule parameters](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset)).
A group of several entries then has one `merge_group` run per entry, each with that entry's
commit as `head_sha`, and the base branch takes every one of those commits. A release entry
need not be last in its group. Under `HEADGREEN` only the group's last commit must pass, so an
earlier entry's commit can land without a successful run, and its tag run then fails closed.

In a `HEADGREEN` queue ([test-tiers.md](test-tiers.md#merge-queue-settings)), queue the release
PR alone. Add it to an empty queue, and queue nothing else until it merges. The empty queue gives the
release PR a run on its own commit. It does not protect an ordinary PR that changes the release
build: [the build side](#build-side-the-merge-group-run) says how every group selects the build.

A tag on a commit that never went through the queue, such as a branch head tagged by hand, has
no such run either, and its tag run fails closed.

## Waiting for the merge-group run

A merge queue needs only the required checks to merge. Other jobs of the same `merge_group` run,
the job that uploads the release artifact included, can still be running then. A release tag that
comes right after the merge would find no successful run, fail, and roll back a healthy release.

So when no run qualifies yet, and a first-attempt `merge_group` run of `workflow` for `sha` in
this repository has not completed (it is queued or in progress), the job lists the runs again
every 30 seconds, for up to `wait-minutes`. Each poll logs the run's id and status. Every poll
applies the rules above to all candidate runs. The job selects a run as soon as one qualifies, and
keeps waiting while another first-attempt run is still pending, even when an earlier candidate
failed or was rerun. It fails when no candidate is left that qualifies or can still qualify, or
when the time is up.

It does not wait when no such run is left: a tag on a commit that never went through the queue,
or whose only run failed or was rerun, fails at once. It does not wait either when a run already
qualifies.

`wait-minutes` is 30 by default, takes whole minutes from 0 to 60, and 0 looks once. The wait
holds a runner, and GitHub bills its minutes in a private repository. A required check is the
other way to close the gap: when the queue cannot merge before the evidence job finishes, there
is nothing to wait for.

## Build side: the merge-group run

The release PR's queue entry does all the build and test work, so a failure blocks the merge and
nothing is tagged. Put the build in the workflow that reports the queue's required check, as a job
that the gate needs. Run it only on `merge_group`, and only when the change touches the released
version or the build and publish workflows. The queue then tests a change to the release build before
a tag needs it. When the plan job has no classification, make it fail. Do not let it skip the
build.

The base of that classification depends on the grouping strategy:

- **`ALLGREEN`:** compare with the entry's `merge_group.base_sha`, the commit the entry sits on.
  The base branch before the whole group would also select the entries behind the release entry.
- **`HEADGREEN`:** every group selects the build from the
  [queue base](plan.md#the-merge_group-diff-base), for example the
  [`base-sha` output](../actions/changed-files/README.md#the-base-sha-output). Or force the build
  on every `merge_group` run. With no known base, build or fail the run. Never skip the
  build. With `merge_group.base_sha`, a PR that changes the release build can merge behind a head
  that skipped the build, even when its own build failed.

```yaml
on:
  merge_group:
    types: [checks_requested]

jobs:
  release-build:
    if: ${{ github.event_name == 'merge_group' && needs.changes.outputs.release-build == 'true' }}
    needs: changes
    uses: ./.github/workflows/release-build.yml
    permissions:
      contents: read

  ci-gate:
    needs: [changes, release-build] # with every other gated job
```

`release-build.yml` builds each target in its own job and uploads intermediate artifacts. Its last
job downloads them, runs the checks of the distributions, and uploads exactly the checked files as
one artifact. A run takes each artifact name once, so no other job of the run can add to that
artifact. A job that took the name first makes the last job fail, and with it the run.

A called workflow's job reports success when a job inside it skips, so the gate cannot see a
skipped build job. End `release-build.yml` with one job that runs always, needs every other job,
and fails unless each succeeded and the last job uploaded the artifact:

```yaml
  verdict:
    needs: [wheels, archives, release-dist] # every other job
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - env:
          NEEDS: ${{ toJSON(needs) }}
        run: >-
          jq -e 'all(.[]; .result == "success")
          and (.["release-dist"].outputs["artifact-id"] // "" | test("^[1-9][0-9]*$"))' <<<"$NEEDS"
```

A called workflow inside the build, a test suite for example, needs the same: its own terminal
job, with an output that this verdict requires.

```yaml
  release-dist:
    needs: [wheels, archives]
    runs-on: ubuntu-latest
    outputs:
      artifact-id: ${{ steps.upload.outputs.artifact-id }}
    steps:
      - uses: actions/download-artifact@<40-hex> # vX.Y.Z
        with:
          pattern: "{wheels,archive}-*"
          path: release-dist
      # check the files here: versions, targets, contents
      - id: upload
        uses: actions/upload-artifact@<40-hex> # vX.Y.Z
        with:
          name: release-dist
          path: release-dist/
          if-no-files-found: error
          retention-days: 14 # from the queue run to the tag run
```

## Tag side: the caller

```yaml
on:
  push:
    tags: ["v*"]

jobs:
  verified:
    uses: sjors-agentic/ci-workflows/.github/workflows/release-verified-run.yml@<40-hex> # vX.Y.Z
    permissions:
      actions: read
    with:
      workflow: ci.yml
      name: release-dist

  sign:
    needs: verified
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/download-artifact@<40-hex> # vX.Y.Z
        with:
          name: verified-run
          path: verified
      # verified/release-dist/ holds the files the queue run checked
```

Only the `verified` job holds `actions: read`. The signing and upload jobs read the files from the
calling run's own `verified-run` artifact and keep their permissions. A dry run calls the same
workflow on a branch with `sha` left empty, and skips the signing and upload jobs.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `workflow` | string | required | The file name in .github/workflows of the workflow whose merge_group run built the artifacts, for example ci.yml. |
| `name` | string | required | The exact name of the one artifact to fetch from that run. Give the artifact that the build's last job uploads, so no other job of the run can add to it. |
| `sha` | string | `""` | The commit the run must have tested; the caller's commit when empty. |
| `artifact` | string | `verified-run` | The name of the artifact this run gets, holding the fetched files under the directory `name`. |
| `wait-minutes` | number | `30` | How long to wait for a merge_group run of the commit that is still queued or in progress, 0 to 60 whole minutes; 0 looks once. |

#### Outputs

| Output | Description |
|---|---|
| `run-id` | The id of the merge_group run the artifacts came from. |
| `artifact-id` | The id of the artifact of that run the files came from. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
