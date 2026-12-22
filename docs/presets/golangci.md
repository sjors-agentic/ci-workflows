# golangci-lint preset

`presets/golangci/golangci.yml` is a golangci-lint v2 config (`lang-go-quality`). It runs:

- the `standard` linters;
- `gocognit` with a limit of 15, and `gocyclo` with a limit of 12;
- `gosec`, `misspell` and `revive`;
- the `gofmt` formatter.

## Use it

golangci-lint v2 has no extends.

- A repository without a `.golangci.yml` gets this file at its root. The manifest records it as
  `synced`.
- A repository with its own `.golangci.yml` keeps it. The manifest records it as `verified`. Each
  preset key must have the preset's value, and each enabled linter must be in the list. The
  repository can enable more linters and add settings.

## Hygiene linters (opt-in)

The preset does not enable `unparam`, `dupl` or `gocritic`. Add them to the repository's own
`.golangci.yml`. The manifest still records the file as `verified`, since a repository may enable more
linters than the preset:

```yaml
linters:
  enable:
    - dupl # duplicated blocks; the default threshold is 150 tokens
    - gocritic # bug, style and performance diagnostics
    - unparam # parameters and results that never vary or are never used
```

Enable them one at a time on an existing codebase: each reports old code on its first run.

## Check

```bash
golangci-lint run ./...
golangci-lint fmt --diff
```
