# typos preset

`presets/typos/typos.toml` is the base config for [typos](https://github.com/crate-ci/typos). It
skips `CHANGELOG.md` (release-please writes it from commit subjects), `vendor` and `testdata`
trees, SVG files and minified assets. A line that ends in `typos:disable-line` is not checked.

## Extend it

The `spell` part of [lint.yml](../lint.md#tool-parts) runs `typos --hidden --config <base>`. typos
merges `--config` with the repository's own `typos.toml`, `_typos.toml`, `.typos.toml` or
`pyproject.toml` (`[tool.typos]`). Tested with typos 1.53.0:

- keys that only one file sets are merged, so a repository adds `extend-words` and
  `extend-exclude` entries beside the base's;
- for a key both files set, the base wins, because `--config` has the higher precedence. A
  repository cannot override a scalar the base sets. It can add to the base's lists.

The repository's own config holds its words:

```toml
[default.extend-words]
recieve = "recieve"
```

A repository that wants the same result locally has the template copy the base to
`.config/ciwf/typos.toml` and runs `typos --hidden --config .config/ciwf/typos.toml`.
