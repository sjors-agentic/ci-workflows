# jscpd preset

`presets/jscpd/.jscpd.json` is a jscpd config for duplicate-code detection. It sets:

- `minTokens` to 50, so a block under 50 tokens is not a clone;
- `gitignore` to true, so files that Git ignores are skipped;
- an `ignore` list for generated code and build output: `node_modules`, `vendor`, `target`, `dist`,
  `build`, `.venv`, `*.min.js`, `*.pb.go`, `*_pb2.py`, `*.generated.*`, lockfiles and snapshots.

jscpd has no extends, so the template copies the file to the repository root as `.jscpd.json`.

## Use it

`hygiene.yml` (docs/hygiene.md) reads a `.jscpd.json` at its `root`. A file there replaces the
workflow's `jscpd-min-tokens` input and its built-in ignore list, which holds the same patterns as
this file. jscpd reports clones and never fails the workflow. Run it by hand with:

```bash
npx jscpd --config .jscpd.json .
```

Add `--exit-code 1` to fail when a clone exists.
