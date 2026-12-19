# EditorConfig preset

`presets/editorconfig/.editorconfig` sets these defaults for all files:

- UTF-8 and LF line endings;
- a final newline and no trailing whitespace;
- 2-space indentation.

These files differ:

| Files | Setting |
| --- | --- |
| `*.rs`, `*.py`, `go.mod` | 4-space indentation |
| `*.go` | tab indentation |
| `justfile`, `*.just` | 4-space indentation |
| `*.sh`, `*.bash`, `*.bats` | `switch_case_indent` (read by shfmt) |
| `*.md` | trailing whitespace kept |

## Use it

EditorConfig has no extends.

- A repository without an `.editorconfig` gets this file at its root. The manifest records it as
  `synced`. To change it, change the preset in ci-workflows.
- A repository with its own `.editorconfig` keeps it. The manifest records it as `verified`. Each
  preset section and key must be in the file with the preset's value. Extra sections and keys pass.

## Check

```bash
editorconfig-checker
```
