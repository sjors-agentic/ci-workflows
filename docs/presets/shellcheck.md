# shellcheck preset

`presets/shellcheck/shellcheckrc` is a [shellcheck](https://www.shellcheck.net) config. It turns
on:

- `external-sources=true` and `source-path=SCRIPTDIR`, so `source ./lib.sh` is followed instead of
  raising SC1091;
- the optional checks `check-extra-masked-returns`, `check-set-e-suppressed` and `deprecate-which`.

## Use it

shellcheck has no include. The template copies the whole file to `.shellcheckrc` at the repository
root, and the manifest records it as `synced`. The `shell` part of [lint.yml](../lint.md#tool-parts)
reads it, because shellcheck looks for `.shellcheckrc` in the script's directory and its parents.

## Check

```bash
shellcheck run.sh
```
