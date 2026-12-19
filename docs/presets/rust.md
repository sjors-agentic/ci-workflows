# Rust presets

These tools read no shared config. The template copies these presets, or the drift hook
verifies them.

## rustfmt.toml

`presets/rust/rustfmt.toml` sets these keys:

- `edition = "2024"` and `newline_style = "Unix"`;
- `use_field_init_shorthand` and `use_try_shorthand`.

- A repository without a `rustfmt.toml` gets this file at its root. The manifest records it as
  `synced`.
- A repository with its own `rustfmt.toml` keeps it. The manifest records it as `verified`
  against `rust/rustfmt.toml`, and every preset key must have the preset's value.

Check: `cargo fmt --check`.

## clippy.toml

`presets/rust/clippy.toml` sets the six `allow-*-in-tests` keys. Test code may then use
`unwrap`, `expect`, `panic!`, indexing, printing and `dbg!`. The manifest records a new file as `synced`, or a repository's
own file as `verified`. A verified `clippy.toml` keeps its own thresholds and
`disallowed-methods` beside the shared keys.

## Cargo lints

`presets/rust/lints.toml` is the lint baseline: `unsafe_code = "forbid"`, `pedantic` at `warn`
(priority -1), and ten restriction lints at `warn`. The repository writes the baseline into
`[workspace.lints]`, or `[lints]` for a single crate:

```toml
[workspace.lints.rust]
unsafe_code = "forbid"

[workspace.lints.clippy]
pedantic = { level = "warn", priority = -1 }
unwrap_used = "deny"
# ...the other baseline keys
```

The manifest records `Cargo.toml` as `verified` against `rust/lints.toml`. These rules apply:

- Each baseline lint must be present at its level or a stricter one (`allow` < `warn` < `deny` < `forbid`).
- A group with a baseline priority, such as `pedantic`, must have that priority or a lower one. Cargo's default priority is 0.
- Extra keys pass.

A member crate with `[lints] workspace = true` is checked against the workspace root's
`[workspace.lints]`. The hook finds the root from `package.workspace`, or else in the nearest
parent directory.

Check: `cargo clippy --all-targets -- -D warnings`.

## deny.toml

`presets/rust/deny.toml.jinja` renders `deny.toml` from the template answers:

| Answer | Effect |
| --- | --- |
| `license` | Added to `licenses.allow`, after the four fixed licences (`Apache-2.0`, `MIT`, `MPL-2.0`, `Unicode-3.0`). |
| `deny_licence_exceptions` | `licenses.exceptions`, a list of `{crate, allow}`. |
| `deny_skip` | `bans.skip`, a list of `{crate, reason}`. |

It also sets these checks:

- deny wildcard versions, except for path dependencies;
- deny unknown registries and unknown git sources;
- warn on duplicate versions.

To change `deny.toml`, change the answers. Then run `copier update`.

Check: `cargo deny check`.
