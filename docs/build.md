# build.yml

Builds one component for every target, then checksums the result. It takes the version, stamps it
in every leg, and uploads each leg as an artifact for the signing and release jobs (design §2.2,
§6.4, §6.5 and §7). It publishes nothing. Concurrency belongs to the caller.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  build:
    uses: sjors-agentic/ci-workflows/.github/workflows/build.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: rust
      component: slopvac
      targets: rust-5
      version: ${{ needs.cut.outputs.version }}
      finalize: true
      setup: '{"tools": "rust@1.100.1 uv@0.13.16"}'
      build: '{"wheel": "maturin-bin", "bins": "slopvac", "include": "LICENSE,README.md"}'
```

## Jobs

1. `matrix` expands `targets` on a hosted runner. The preset `rust-5` is the four triples of
   design §6.5: arm64 macOS, and x86_64 gnu, arm64 gnu and x86_64 musl on Linux. Intel macOS
   (`x86_64-apple-darwin`, `macos-15-intel`) is no longer built, tested or released; the preset
   keeps its name so callers do not change. A list is `[{"target": "...", "os": "..."}]`. Python and JS build once, with target `any`.
   Kind `tauri` fails with a pointer to design §6.5: a Tauri app builds in its own caller jobs.
2. `build` runs one leg per target. Each leg checks out the caller, then this repository at
   `job.workflow_sha`. It runs `setup-ci`, then `version-stamp` when `version` is set, then
   `build-rust`, `build-python` or `build-js`. Legs whose `os` is `ubuntu-latest` use the `runs-on`
   input. The other legs use their hosted image. A pool leg gets `pool-timeout-minutes`.
3. `checksums` downloads every leg, checks each leg's `BUILD-SHA256SUMS`, and writes one
   `SHA256SUMS` over all artifacts.

## Artifacts

| Name | Holds | Retention |
|---|---|---|
| `build-<kind>-<target>` | The leg's output directory. The target is `any` for python and js. | 3 days |
| `final-<component>-<target>` | The same files, unchanged. Only with `finalize: true`. | 3 days |
| `checksums-<component>` | `SHA256SUMS`. | 3 days |

`finalize: true` is for a component with `signing: none` (design §7). A signing job writes
`final-*` itself, so a signed component leaves it off. Retention follows design §20.7.

## Passing inputs

`setup` takes the `setup-ci` inputs as a JSON object. `build` takes the inputs of the build action for
the `kind`. The input tables are in `actions/build-rust`, `actions/build-python` and
`actions/build-js`. `version`, `extra` and `stamp-command` go to `version-stamp`.

## Library-only PyO3 wheels

A PyO3 library ships one wheel per target and one sdist. `working-directory` is the directory of
`pyproject.toml`; `manifest-path` under `[tool.maturin]` may point at a crate elsewhere. The wheels
are `kind: rust` legs with `wheel-only: true`, and the sdist is one `kind: python` call with
`sdist-only: true`. Leg artifacts are named `build-<kind>-<target>`, so one run takes one call per
kind and target. Publish the `final-<component>-*` artifacts of `finalize: true`: they leave out
`BUILD-SHA256SUMS`, which a package index refuses.

`wheel-only` and `sdist-only` need an empty or missing `out-dir`, and delete nothing. The examples
name one directory for each, so the two also work as steps of one job.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  wheels:
    uses: sjors-agentic/ci-workflows/.github/workflows/build.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: rust
      component: mylib
      finalize: true
      targets: >-
        [{"target": "x86_64-unknown-linux-gnu", "os": "ubuntu-latest"},
        {"target": "aarch64-unknown-linux-gnu", "os": "ubuntu-24.04-arm"},
        {"target": "x86_64-unknown-linux-musl", "os": "ubuntu-latest"},
        {"target": "aarch64-unknown-linux-musl", "os": "ubuntu-24.04-arm"},
        {"target": "aarch64-apple-darwin", "os": "macos-latest"},
        {"target": "x86_64-pc-windows-msvc", "os": "windows-latest"}]
      setup: '{"tools": "rust@1.100.1 uv@0.13.16", "install": "none"}'
      build: '{"working-directory": "packages/python", "wheel": "maturin-abi3", "wheel-only": true, "manylinux": "2_28", "zig": true, "out-dir": "dist-wheel"}'
  sdist:
    uses: sjors-agentic/ci-workflows/.github/workflows/build.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: python
      component: mylib-sdist
      finalize: true
      setup: '{"tools": "rust@1.100.1 uv@0.13.16 python@3.12.16", "install": "none"}'
      build: '{"working-directory": "packages/python", "sdist-only": true, "out-dir": "dist-sdist"}'
```

`zig` and `manylinux` apply to the Linux legs only; `manylinux` skips the musl legs, which get
`musllinux_1_2`. `self-test-build`'s `pyo3` job builds x86_64 gnu and the sdist; it runs none of
the musl, arm64, macOS or Windows legs of this recipe.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `kind` | string | required | rust, python or js. tauri is refused: a Tauri app builds in its own caller jobs (design §6.5). |
| `targets` | string | `""` | JSON list of {"target", "os"}, or the preset rust-5 (four triples, design §6.5; no Intel macOS). Empty means one leg, target any, for python and js. |
| `version` | string | `""` | Release version, X.Y.Z or X.Y.Z-rc.N. Empty means no stamp. Set, version-stamp runs in every leg before the build. |
| `stamp-command` | string | `""` | Passed to version-stamp. A repo task that replaces the built-in writers. |
| `extra` | string | `""` | Passed to version-stamp as `extra` (release-please extra-files entries, one per line). |
| `setup` | string | `{}` | JSON object of setup-ci inputs: tools, mise-toml, install, install-args, install-dirs, cargo-tools, rust-cache, cache-key, cache-save, system-packages. |
| `build` | string | `{}` | JSON object of inputs for the build action of this kind (build-rust, build-python or build-js). The keys are the action's input names. |
| `component` | string | required | Component name. Names the checksums and final-* artifacts. |
| `finalize` | boolean | `false` | Also upload each leg as final-<component>-<target>, unchanged, for a component with signing none (design §7). |
| `runs-on` | string | `"ubuntu-latest"` | JSON runs-on, a JSON string or label list. A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Used for legs whose os is ubuntu-latest, and for the checksums job. Other os values use their hosted image. |
| `timeout-minutes` | number | `60` | Leg timeout on a hosted runner. |
| `pool-timeout-minutes` | number | `75` | Leg timeout on the pool, which includes the wait for a slot (design §20.7). |
| `dry-run` | boolean | `false` | Accepted for the shared interface. build.yml publishes nothing, so it has no effect. |

#### Outputs

| Output | Description |
|---|---|
| `artifact-name` | Prefix of the leg artifacts. A leg's artifact is this prefix and its target. |
| `artifacts` | JSON list of every artifact file name the legs produced, read from the downloaded legs. |
| `checksums-artifact` | Name of the artifact that holds SHA256SUMS. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
