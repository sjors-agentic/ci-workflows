# mypy preset

`presets/mypy/mypy.ini` turns on `strict`, `warn_unreachable` and `warn_unused_configs`, and
the `ignore-without-code`, `redundant-expr` and `truthy-bool` error codes.

## Use it

mypy has no extends. A repository that adopts mypy takes the file whole as `mypy.ini`, and the
manifest records it as `synced`. A repository that keeps `[tool.mypy]` in `pyproject.toml` owns
that table, and the manifest records nothing for it.

## Check

```bash
mypy .
```
