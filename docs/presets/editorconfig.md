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

EditorConfig has no extends. The template copies the file to the repository root, and the
manifest records it as `synced`. To change it, change the preset in ci-workflows. A repository
that must differ removes the file from the template answers and owns it; the manifest then
records it as `local`.

## Check

```bash
editorconfig-checker
```
