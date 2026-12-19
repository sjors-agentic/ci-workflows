# markdownlint preset

`presets/markdownlint/markdownlint.yaml` turns on every default rule, turns off `MD013` (line
length), and limits `MD024` (duplicate headings) to sibling headings.

## Extend it

The template copies the preset to `.config/ciwf/markdownlint.yaml`. The repository's
`.markdownlint-cli2.yaml` extends it:

```yaml
---
config:
  extends: .config/ciwf/markdownlint.yaml
ignores:
  - CHANGELOG.md
```

Rule settings under `config:` override the base.

## Check

```bash
markdownlint-cli2 "**/*.md"
```
