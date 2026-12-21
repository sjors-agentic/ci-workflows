# ast-grep preset

`presets/ast-grep/` holds [ast-grep](https://ast-grep.github.io) rules that apply to any repository:

| Rule | Language | Fails on |
|---|---|---|
| `python-pragma-no-cover-reason` | Python | `# pragma: no cover` with nothing after it |
| `rust-coverage-off-reason` | Rust | `#[coverage(off)]` without a comment on the line above |

Both have `severity: error`. A warning would not fail `ast-grep scan`.

## Extend it

The template copies `rules/` to `.config/ciwf/ast-grep/rules/` and `tests/` to
`.config/ciwf/ast-grep/tests/`. It copies `sgconfig.yml` to the repository root as a starting point:

```yaml
ruleDirs:
  - .config/ciwf/ast-grep/rules
  - rules
testConfigs:
  - testDir: .config/ciwf/ast-grep/tests
```

The repository's own rules go in `rules/`. Both directories must exist: ast-grep stops on a missing
rule directory, so an empty `rules/` needs a `.gitkeep`. The repository owns `sgconfig.yml`, so the
manifest records it as `local`.

## Check

```bash
ast-grep scan
ast-grep test --skip-snapshot-tests
```

The `patterns` part of [lint.yml](../lint.md#tool-parts) runs `ast-grep scan`. It is `not-run`
when `root` has no `sgconfig.yml`.
