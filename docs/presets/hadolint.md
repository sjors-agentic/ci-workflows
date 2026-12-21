# hadolint preset

`presets/hadolint/hadolint.yaml` is a baseline for [hadolint](https://github.com/hadolint/hadolint):

- `failure-threshold: warning`, so `info` and `style` findings print and do not fail (hadolint's
  default threshold is `info`);
- `trustedRegistries`: docker.io, ghcr.io, mcr.microsoft.com, quay.io, gcr.io and public.ecr.aws.
  A `FROM` image from any other registry raises DL3026.

## Copy it

hadolint reads only the first config it finds and merges nothing. It cannot extend a base, and a
synced copy would overwrite the repository's changes. Copy the file to `.hadolint.yaml` and edit it there. The manifest records it
as `local`. Later changes to the preset do not reach the repository.

```yaml
# .hadolint.yaml
failure-threshold: warning
trustedRegistries:
  - docker.io
  - registry.example.com
ignored:
  - DL3008 # apt packages are pinned by the base image's snapshot
```

## Check

```bash
hadolint Dockerfile
```

The `docker` part of [lint.yml](../lint.md#tool-parts) runs this over every Dockerfile and
Containerfile. Its `failure-threshold` option overrides the file's.
