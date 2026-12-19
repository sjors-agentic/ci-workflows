# Biome preset

`presets/biome/biome-base.json` (Biome 2.6.11 schema) sets:

- the formatter: spaces, indent width 2, line width 100;
- the linter: the `recommended` preset, `a11y` recommended, and
  `noExcessiveCognitiveComplexity` at `error` with a limit of 15;
- the `organizeImports` assist.

## Extend it

The template copies the preset to `.config/ciwf/biome-base.json`. The repository's
`biome.json` extends it:

```json
{
  "$schema": "https://biomejs.dev/schemas/2.6.11/schema.json",
  "extends": ["./.config/ciwf/biome-base.json"],
  "vcs": { "enabled": true, "clientKind": "git", "useIgnoreFile": true }
}
```

Put repository settings (`files.includes`, rule overrides) in `biome.json`. Keys there override
the base.

The base is not named `biome.json`. Biome 2 reads a `biome.json` below the root as a second
root configuration and stops with "Found a nested root configuration".

## Check

```bash
biome ci .
```
