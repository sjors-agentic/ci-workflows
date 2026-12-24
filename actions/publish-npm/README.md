# actions/publish-npm

Publishes npm packages with trusted publishing (design §8.1, §8.2). A candidate goes to dist-tag
`next` and never to `latest`. Run it as a step of a job in the caller's `release.yml`, because npm
matches the calling workflow's file name.

The action installs no Node. Run `setup-ci` or `actions/setup-node` first, with Node 22.14.0 and
later, and npm 11.5.1 and later.

```yaml
publish-npm:
  needs: [plan, classify, attest]  # every job whose outputs a step reads is listed here
  if: ${{ needs.classify.outputs.npm-dist-tag != 'none' }}  # a candidate of a component without an RC channel skips
  runs-on: ubuntu-latest  # fixed here, never from plan: trusted publishing needs a hosted runner
  environment: npm
  permissions:
    contents: read
    id-token: write
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with: {persist-credentials: false}
    - uses: sjors-agentic/ci-workflows/actions/setup-ci@<sha> # vX.Y.Z
      with: {tools: "node@24.24.0", install: none}
    - uses: sjors-agentic/ci-workflows/actions/version-stamp@<sha> # vX.Y.Z
      with: {version: "${{ needs.classify.outputs.stamp-version }}"}
    - uses: sjors-agentic/ci-workflows/actions/publish-npm@<sha> # vX.Y.Z
      with:
        packages: packages/web
        tag: ${{ github.ref_name }}
        provenance: ${{ fromJSON(needs.plan.outputs.capabilities).npm_provenance }}
```

## Steps

1. `guard` fails unless the runner is GitHub-hosted Linux.
2. `channel` resolves the dist-tag: `latest` for a stable tag, and the component's `channels.npm`
   for a candidate. It fails when that channel is `none`. `dist-tag` is `auto` or that channel
   itself; any other value fails before npm runs.
   - `dry-run` must be exactly `true` or `false`.
   - On a real run the job needs `id-token: write`. With `environment: auto` the job's OIDC
     `environment` claim must be `npm`. With `environment: none` the claim must be absent. Any
     other value names the environment the claim must equal, for a trust entry that names
     another environment.
3. `npm-check` requires npm 11.5.1 and later, and Node 22.14.0 and later.
4. `npm publish <path> --access <access> --tag <dist-tag>` runs for each package.
   - `protect-latest` is off by default. `protect-latest` and `first-publish` accept only `true` or
     `false`. Both default to `false` when omitted. Case and surrounding whitespace are ignored; an
     explicitly empty value is invalid. Any other value, such as `auto`, fails validation even when
     the guard is off.
   - With `protect-latest: true`, the action reads the registry's dist-tag map of `<name>`
     (`npm dist-tag ls`, which fetches `/-/package/<name>/dist-tags`) before a stable publish. It
     fails when `latest` points at a higher version. A sequential re-run of an older release
     therefore cannot move `latest` backward. npm skips its own check of this when `--tag` is
     explicit.
   - The read targets the registry npm publishes to: the package scope's `@scope:registry`, then
     the configured default `scope`'s, then `registry`, publishConfig first. All of those scopes
     are pinned on the read, so a read mirror in `.npmrc` cannot answer for it. It uses an empty
     npm cache, so a network failure fails the check instead of returning stale metadata.
   - An empty or unparsable answer, and a `latest` that is not a whole SemVer version, fail the
     check. A map without `latest` (only `next`) passes. A registry that does not serve the
     dist-tags endpoint answers E404, so it fails unless `first-publish` is set, and then the
     check cannot protect `latest` there.
   - The check is a preflight, not a lock. Two stable publishes of one package that run at the
     same time can both pass it. Serialize stable publishers of a package when that matters,
     for example with one `concurrency` group.
   - With `protect-latest: true`, a dist-tag E404 is refused unless `first-publish: true` is set
     for the initial publish, because the answer is the same for a
     new package and for an existing one this run cannot read (restricted, whatever `access` is).
     Set `first-publish: true` for the first publish of a package only, and drop it after.
     It applies to every package of the call.
   - `<path>` is the absolute path of the checked directory or tarball. So npm never reads
     `packages/web` as a git spec, or `pkgdir` as a registry name.
   - The package version must equal the tag's version, which `version-stamp` writes in an earlier
     step.
   - A version already on the registry gets a notice and no publish, so a re-run is safe.
   - `--provenance` is added only when `provenance` is true, and `--dry-run` when `dry-run` is
     true.

Pass the `npm_provenance` capability as `provenance`. A private repository supports trusted
publishing but gets no provenance (design §17.4). Register the trust entry as design §8.5
describes.

## Not exercised

`self-test-publish.yml` runs `npm publish --dry-run` only. It does not exercise these:

- a real publish
- the npm trust entries (owner-managed)
- `--provenance`
- the OIDC environment claim check, which needs a job in a real environment

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `packages` | string | required | Package directories (with a package.json) or .tgz files, one per line. Each package version must equal the tag's version. |
| `dist-tag` | string | `auto` | auto, or the tag's channel itself: latest for a stable tag, the component's npm channel (next) for a candidate. Any other value fails. |
| `access` | string | `public` | public or restricted. |
| `protect-latest` | string | `false` | true fails a stable publish when the latest dist-tag points at a higher version. |
| `first-publish` | string | `false` | true lets protect-latest treat an E404 for a package as a new package. Set it for a first publish only. |
| `provenance` | string | `false` | true passes --provenance. Pass the npm_provenance capability (design §17.4); false from a private repository, which gets none. |
| `tag` | string | required | The release tag, such as `github.ref_name` on a tag push. |
| `component` | string | `""` | Component of the families file. Empty reads it from the tag. |
| `families-file` | string | `.github/release-families.yml` | The tag-family table. |
| `environment` | string | `auto` | Auto checks the job's OIDC token for environment npm. None expects no environment (design §17.4). A name expects that environment. |
| `dry-run` | string | `false` | Exactly true or false. true adds npm's --dry-run and skips the environment claim check. |
| `package-contents` | string | `report` | off, report or block (docs/package-contents.md). Before npm publish, list what each package (npm pack --dry-run --ignore-scripts, or the .tgz itself; in block mode a directory is packed with its scripts and that tarball is published) would ship and warn (report) or fail (block) on each agent or tooling path in it, such as .pi/, .github/ or Taskfile.yml. v4.0.0 makes block the default. |
| `package-contents-allow` | string | `""` | Newline-separated fnmatch globs (`*` crosses `/`) of shipped paths never reported, package-relative or repository-relative, for a deliberate export. |

#### Outputs

| Output | Description |
|---|---|
| `published` | JSON list of {name, version, dist-tag, path} published. Empty with dry-run. A version already on the registry is left out. |
| `planned` | JSON list of the same shape that a real run would publish, for a dry run to inspect. |
| `package-contents-verdict` | pass, warn (report mode found a denied path), fail (block mode found one), error (the listing failed), empty (nothing to list) or off. |
| `package-contents-denied` | Number of denied paths the packages would ship, after package-contents-allow. |

<!-- interface:end -->
