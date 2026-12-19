# pyright preset

`presets/pyright/pyright.json` raises these diagnostics to `error`:

- `reportUnnecessaryTypeIgnoreComment`;
- `reportUnusedImport`;
- `reportUnusedVariable`.

It sets `reportMissingTypeStubs` to `warning`. It does not set `typeCheckingMode`; the repository
chooses it.

## Extend it

The template copies the preset to `.config/ciwf/pyright.json`. The repository extends it from
`pyrightconfig.json`:

```json
{
  "extends": ".config/ciwf/pyright.json",
  "typeCheckingMode": "strict"
}
```

Or from `pyproject.toml`:

```toml
[tool.pyright]
extends = ".config/ciwf/pyright.json"
typeCheckingMode = "strict"
```

pyright 1.1.414 reads `extends` in both files.

## Check

```bash
pyright
```
