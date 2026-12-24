# Publishing to a registry

Four composites publish a release from a job in the caller's own workflow: `publish-crates`,
`publish-npm`, `publish-pypi` and `publish-homebrew`. This page gives one caller job per
registry. It also states the rules that keep an existing trusted publisher working after a
repository adopts them.
Each action's README lists its inputs and steps.

## Why there is no reusable `publish.yml`

A trusted publisher names a repository, a workflow file and, optionally, an environment. Each
registry reads a different claim of the job's OIDC token to match that workflow file
(design §8.1):

| Registry | Claim it matches | A reusable workflow in sjors-agentic/ci-workflows |
|---|---|---|
| PyPI | `job_workflow_ref`, the file that holds the job | refused: [PyPI troubleshooting](https://docs.pypi.org/trusted-publishers/troubleshooting/#reusable-workflows-on-github) |
| npm | the calling workflow's file name | works, but each caller file needs its own trust entry |
| crates.io | `workflow_ref`, the calling workflow | works |

A publish job inside a reusable workflow of this repository would carry
`job_workflow_ref: sjors-agentic/ci-workflows/...`, and PyPI refuses it. A composite runs inside the
caller's job, so every registry sees the caller's file. The caller writes one job of about 20
lines per registry, from the recipes below.

## Rules for a trusted-publishing job

These rules hold for `publish-crates`, `publish-npm` and `publish-pypi`. `publish-homebrew` uses a
tap-scoped App token instead of OIDC; its README lists what it needs.

- Run the job on `ubuntu-latest`, fixed in the caller and never taken from `vars.CI_RUNNER`.
  The `guard` step fails unless the runner is GitHub-hosted Linux. The job also stays off the
  pool because it holds `id-token: write`.
- Grant `id-token: write` and `contents: read` on the job only.
- Keep the workflow file name the trust entry names. Renaming the file breaks the entry until
  the owner registers the new name.
- Set `environment:` on the job to the environment that the trust entry names. Pass the matching
  value to the action's `environment` input. The table gives the pairs:

  | Trust entry names | Job `environment:` | Action `environment` input |
  |---|---|---|
  | the default (`crates`, `npm`, `pypi`, `pypi-rc`) | that name | `auto` |
  | no environment | omit the key | `none` |
  | another environment, such as `release` | that name | that name |

  On a real run the action reads the job's OIDC `environment` claim and fails when it does not
  match. A name is 1 to 255 characters: letters, digits, `.`, `_` and `-`, starting with a letter
  or digit. For a PyPI candidate, the `channel` step refuses the name `pypi` in any letter case.
- Check out the release tag, not the branch tip.
- Put a `.github/release-families.yml` in the repository. The actions read the component, the
  version and the channel from the tag through it ([rc-gate.md](rc-gate.md)). A single-crate
  library needs one component with one stable family.

## crates.io

Call `publish-crates` after the release job. In a repository whose release-please runs from
`release-please.yml`, the job goes in that file:

```yaml
publish:
  needs: release-please
  if: ${{ needs.release-please.outputs.release_created == 'true' }}
  runs-on: ubuntu-latest  # fixed: trusted publishing needs a hosted runner
  timeout-minutes: 20
  environment: release  # the environment the crate's trust entry names; omit for none
  permissions:
    contents: read
    id-token: write
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with:
        ref: ${{ needs.release-please.outputs.tag_name }}
        persist-credentials: false
    - uses: dtolnay/rust-toolchain@e3de266d830a87de7ef0d2a8fd0427848d6e58f1 # stable
      with: {toolchain: stable}
    - uses: sjors-agentic/ci-workflows/actions/publish-crates@<sha> # vX.Y.Z
      with:
        tag: ${{ needs.release-please.outputs.tag_name }}
        environment: release  # the same value as the job's environment; none when it has none
```

- The plan step skips a crate whose version is already on crates.io and prints a notice. A
  re-run after a partial publish is therefore safe.
- Pass `no-verify: true` for a crate whose default build needs a toolchain the hosted runner
  lacks, such as an esp-idf crate. CI must build that crate on its own target.
- `publish-crates` rejects candidate tags in the `channel` step, because a published candidate
  stays in the crates.io index for good.

## npm

```yaml
publish:
  needs: release
  runs-on: ubuntu-latest
  timeout-minutes: 15
  permissions:
    contents: read
    id-token: write
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with:
        ref: ${{ needs.release.outputs.tag_name }}
        persist-credentials: false
    - uses: actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce # v7.2.0
      with: {node-version: "24", package-manager-cache: false}
    - run: npm install --global npm@11.6.2  # trusted publishing needs npm 11.5.1 or later; pin one exact version
    - uses: sjors-agentic/ci-workflows/actions/publish-npm@<sha> # vX.Y.Z
      with:
        packages: packages/web
        tag: ${{ needs.release.outputs.tag_name }}
        provenance: "true"  # false from a private repository, which gets no provenance
        environment: none
```

- npm matches the calling workflow's file name. When a local reusable workflow holds the publish
  job, the trust entry names the file that calls it.
- Each package's `version` must equal the tag's version. A monorepo with one component per
  package passes one tag per call.
- `protect-latest` is off by default (`"false"`). With `protect-latest: "true"`, the action refuses a
  stable publish that would move `latest` backward, such as a late re-run of an older release. It
  also refuses a dist-tag E404 unless `first-publish: "true"`, which the initial publish of a new
  package sets. `first-publish` and `protect-latest` accept only `true` or `false`. Both default to
  `false` when omitted. Case and surrounding whitespace are ignored; an explicitly empty value is
  invalid. Any other value, such as `auto`, fails validation even when the guard is off.
  It is a preflight, not a lock; see the
  [action README](../actions/publish-npm/README.md).
  Accepted gaps: the guard rejects a malformed reply (a duplicate tag, a line that is not exactly
  `<tag>: <SemVer version>`, a version that is not SemVer, an empty or truncated map), but it cannot
  tell a well-formed false answer from a true one. That needs a registry that lies on purpose, such
  as one that reports a `latest` lower than the real one, or serves another package's map. It also
  trusts the npm CLI's own output, which it parses as text because `npm dist-tag ls` has no JSON
  output, and it trusts `first-publish: "true"` to name a new package.

## PyPI

Build in one job and publish in another, so that the job holding `id-token: write` runs no
build code:

```yaml
build:
  needs: release
  runs-on: ubuntu-latest
  permissions: {contents: read}
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with: {ref: "${{ needs.release.outputs.tag_name }}", persist-credentials: false}
    - uses: sjors-agentic/ci-workflows/actions/setup-ci@<sha> # vX.Y.Z
      with: {tools: "uv@0.13.16 python@3.12.16", install: none}
    - uses: sjors-agentic/ci-workflows/actions/build-python@<sha> # vX.Y.Z
    - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
      with:
        name: dist
        path: |
          dist/*.whl
          dist/*.tar.gz
publish:
  needs: [release, build]
  runs-on: ubuntu-latest
  environment: pypi  # pypi-rc for a candidate
  permissions:
    contents: read
    id-token: write
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with: {ref: "${{ needs.release.outputs.tag_name }}", persist-credentials: false}
    - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
      with: {name: dist, path: dist/}
    - uses: sjors-agentic/ci-workflows/actions/publish-pypi@<sha> # vX.Y.Z
      with:
        tag: ${{ needs.release.outputs.tag_name }}
```

The pinned PyPA action runs a container, so the job must be GitHub-hosted Linux. The default is
`verify-metadata: true`. With it, `dist/` must hold exactly the distributions that
`.github/release-assets/<component>.txt` lists. `build-python` also writes `BUILD-SHA256SUMS`
into `dist/`. The upload above therefore takes only the wheels and the sdist.

## Package contents

`publish-crates`, `publish-npm` and `publish-pypi` list what they are about to upload before the
upload, and report each agent or tooling path in it, such as `.pi/`, `.github/` or `Taskfile.yml`
([package-contents.md](package-contents.md)). The default in v3.8.0 is `package-contents: report`,
which warns and never fails. Set `package-contents: block` on the step to fail the publish instead;
v4.0.0 makes that the default. `package-contents: off` skips the check. With `block`, `publish-npm` packs each
package directory with its scripts, checks that tarball and publishes it, so `prepublishOnly`, `publish` and
`postpublish` scripts do not run ([package-contents.md](package-contents.md#what-each-lister-reads)).

## Homebrew

`publish-homebrew` renders a formula or cask from the release's `SHA256SUMS` and opens a PR on
the tap with a release-App token scoped to the tap. It publishes stable tags only. See its
[README](../actions/publish-homebrew/README.md) for the template placeholders.

## Prove an adoption without publishing

Every action takes `dry-run: true`. It runs every check and skips the token exchange, the
environment claim check and the upload:

- `publish-crates` runs `cargo publish --dry-run`. When the crate's version is already on
  crates.io, the plan step skips it and cargo packages nothing. `guard`, `channel` and `plan`
  still run.
- `publish-npm` runs `npm publish --dry-run`.
- `publish-pypi` runs the metadata check and skips the upload.
- `publish-homebrew` renders the file and prints the PR a real run would open.

To exercise an adoption on a pull request, run the action in a job on the `pull_request` event.
That job differs from the release job:

- it checks out the PR revision, not the release tag, so the families file and the versions
  under review are the ones checked;
- it passes the tag a release of the current version gets as the `tag` input, for example `v`
  plus the version in `.release-please-manifest.json`;
- it sets `dry-run: "true"` on the action, and has no `environment:` and no `id-token: write`.
