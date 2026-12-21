# lychee preset

`presets/lychee/lychee.toml` is the base config for [lychee](https://lychee.cli.rs):

- accepts `200..=299` and `429` (a throttled host is not a dead link);
- retries three times, waits two seconds, and times out after 20;
- excludes private, loopback and link-local addresses;
- excludes `node_modules`, `vendor`, `target` and `.venv`;
- keeps `429` and `5xx` results out of the cache.

## Extend it

lychee merges repeated `--config` options, and the later one wins. Scalars are replaced and arrays
are appended. The `links` part of [lint.yml](../lint.md#tool-parts) passes the base from its
ci-workflows checkout, then the repository's `lychee.toml` if `root` contains it:

```bash
lychee --config <ci-workflows>/presets/lychee/lychee.toml --config lychee.toml README.md docs
```

A repository that wants the same result locally has the template copy the base to
`.config/ciwf/lychee.toml` and runs `lychee --config .config/ciwf/lychee.toml --config lychee.toml .`.
The repository's `lychee.toml` holds only its own settings:

```toml
exclude = ['^https://intranet\.example/']
exclude_path = ["docs/archive"]
```

## Check

`--offline` checks file links and skips every remote one. The `links` part uses it on every event
except `schedule` and `workflow_dispatch`.
