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

## Check

```bash
golangci-lint run ./...
golangci-lint fmt --diff
```
