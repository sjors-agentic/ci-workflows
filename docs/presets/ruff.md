# Ruff preset

`presets/ruff/ruff.toml` sets line length 100. It selects these rule sets:

- `B`, `E`, `F`, `I`, `RUF`, `SIM`, `UP` and `W`;
- `C90` (mccabe), with a complexity limit of 15;
- `S` (flake8-bandit). The base ignores `S101` (`assert`) in `tests/**` and `**/test_*.py`.

## Extend it

The template copies the preset to `.config/ciwf/ruff.toml`. The repository's `pyproject.toml`
extends it:

```toml
[tool.ruff]
extend = ".config/ciwf/ruff.toml"
target-version = "py312"

[tool.ruff.lint]
extend-select = ["D"]
```

Use `extend-select` and `extend-ignore` to add to the base. `select` replaces the base's list.

## Check

```bash
ruff check .
ruff format --check .
```
