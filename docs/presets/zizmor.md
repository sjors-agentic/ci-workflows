# zizmor preset

`presets/zizmor/zizmor.yml` sets one policy: pin every `uses:` to a full commit SHA, first-party
actions too.

```yaml
rules:
  unpinned-uses:
    config:
      policies:
        "*": hash-pin
```

## Verified

zizmor cannot extend a config. A global `--config` also stops it reading the repository's own,
so a synced copy would hide the repository's settings. So `.github/zizmor.yml` stays the repository's file,
and the manifest records it as `verified`. `ciwf-hook manifest` rewrites the whole manifest from
its arguments. Append this pair to the `--verified` list in the repository's existing command and
keep the other arguments (see the [manifest example](README.md#manifest)):

```text
.github/zizmor.yml=zizmor/zizmor.yml
```

Use a release that ships `zizmor/zizmor.yml`. The hook rejects a preset its own release
lacks. Keep the manifest's `ciwf` version and the hook `rev` on that release.

`ciwf-presets-drift` fails when the file lacks `rules.unpinned-uses.config.policies."*"`, or
sets it to a weaker value. Other keys and other policies, such as `my-org/*: ref-pin`, pass.
Keep your own `ignore` lists and other rule settings in the same file.

`supply-chain.yml` passes `.github/zizmor.yml` as `--config`, or `zizmor.yml` when that is
absent. Put the preset's keys in the one it uses.

## Check

```bash
zizmor --offline --min-severity low .github/workflows
```
