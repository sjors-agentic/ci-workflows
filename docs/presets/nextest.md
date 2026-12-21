# nextest preset

`presets/nextest/nextest.toml` sets the `ci` profile: `fail-fast = false`, a `slow-timeout` of 30 s
with `terminate-after = 4`, and the JUnit path. It holds no retries. actions/test adds `--retries`
on `merge_group` only, through its `flaky` input ([test.md](../test.md#flaky-tests)).

## Use it

The template copies the preset to `.config/ciwf/nextest.toml`. actions/test finds it there. It
passes the file to nextest as a tool config, ahead of its own defaults. Each layer wins over the
next:

1. command-line flags, such as the action's `--retries`;
2. the repository's `.config/nextest.toml`;
3. `.config/ciwf/nextest.toml` (this preset);
4. the action's own defaults (`fail-fast = false` and the JUnit path).

Repository settings go in `.config/nextest.toml`, which needs no `extends`.

## Overrides

The preset ends with commented examples to copy into `.config/nextest.toml`:

- a known-flaky test with `junit.flaky-fail-status = "success"` (no `retries`: a per-test
  `retries` retries on pull requests, and only the action's `flaky` input limits retries to
  `merge_group`);
- a test with a longer `slow-timeout`;
- a quarantine filterset, kept in a file that `quarantine-file` names.

## Check

```bash
cargo nextest run --profile ci --tool-config-file ciwf-preset:.config/ciwf/nextest.toml
```
