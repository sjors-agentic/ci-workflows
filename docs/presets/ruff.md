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

## Hygiene rules (opt-in)

`presets/ruff/ruff-hygiene.toml` extends the base and adds five rule sets that catch needless work
and dead branches: `PERF`, `FURB`, `C4`, `PIE` and `RET`. The base stays as it is, because adding a
rule to a Ruff base is a breaking change for every repository that extends it.

The template copies the file to `.config/ciwf/ruff-hygiene.toml`, next to `ruff.toml`. Extend it
instead of the base:

```toml
[tool.ruff]
extend = ".config/ciwf/ruff-hygiene.toml"
```

`presets/ruff/ruff-hygiene-report.toml` extends that file with `ERA` (commented-out code) and
`ARG` (unused arguments). Both rules are noisy. Ruff has no warning level, so run them as a report
that never fails. Keep the report out of `[tool.ruff]`, so the repository's normal `ruff check` stays
strict. This command keeps the repository's own settings, exclusions included.
The `--no-fix --no-fix-only` flags stop it from rewriting files when the repository sets `fix` or `fix-only`.

```bash
ruff check --no-fix --no-fix-only --extend-select ERA,ARG --exit-zero .
```

`ruff check --config .config/ciwf/ruff-hygiene-report.toml` also works. It replaces the repository's
`pyproject.toml` settings, so it reports files that `extend-exclude` skips. Use it only for a repository
with no settings of its own.

## Check

```bash
ruff check .
ruff format --check .
```
