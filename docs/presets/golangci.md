# golangci-lint preset

`presets/golangci/golangci.yml` is a golangci-lint v2 config (`lang-go-quality`). It runs:

- the `standard` linters;
- `gocognit` with a limit of 15, and `gocyclo` with a limit of 12;
- `gosec`, `misspell` and `revive`;
- the `gofmt` formatter.

## Use it

golangci-lint v2 has no extends. The template copies the file to the repository root as
`.golangci.yml`, and the manifest records it as `synced`. A repository that must differ owns the
file, and the manifest records it as `local`.

## Check

```bash
golangci-lint run ./...
golangci-lint fmt --diff
```
