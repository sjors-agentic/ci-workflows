# Composite actions (v2)

This directory is reserved for composite actions, one per directory:

```text
actions/
  <name>/
    action.yml   # runs: using: composite
    README.md    # inputs, outputs and a caller example
```

A caller pins one the same way as a workflow:

```yaml
- uses: srobroek/ci-workflows/actions/<name>@<40-hex sha> # vX.Y.Z
```

The rules that hold for the workflows hold here too:

- Shared logic stays in `scripts/ciwf/`, tested with pytest. An action can read its own files
  through `${{ github.action_path }}`, so it does not need `scripts/embed.py`.
- Every external `uses:` is pinned to a commit SHA with the version in a comment.
- No Docker actions: the self-hosted pool has no Docker.

v1 ships no composite actions. The first candidates are the tool installers that several
workflows repeat, such as the checksum-verified downloads in `security.yml`.
