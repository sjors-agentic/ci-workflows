# Package contents

A published crate, npm package or Python distribution carries every file its manifest lets in. Agent
and tooling directories stay tracked in git, so a crate without a Cargo `include` ships `.pi/`,
`.github/` and `Taskfile.yml` to crates.io. The package-contents check lists what each publishable
package *would* ship and reports, or blocks, the paths on one deny list. It only lists: it runs
`cargo package --list`, `npm pack --dry-run`, and `uv build` into a temporary directory that it deletes.

**Migration: callers set `block` now; v4.0.0 makes it the default in publish actions.**

## Where it runs

| Where | Input | Default in v3.8.0 |
|---|---|---|
| `static-checks.yml`, as its fourth part | `package-contents` | `off` |
| `actions/publish-crates`, before the token exchange | `package-contents` | `report` |
| `actions/publish-npm`, before `npm publish` | `package-contents` | `report` |
| `actions/publish-pypi`, before the upload | `package-contents` | `report` |
| `taskfiles/package.yml`, task `package:contents` | `PACKAGE_CONTENTS` | `block` |

A failing default is a major change ([README.md](README.md#what-counts-as-breaking)). So v3.8.0 keeps
every existing caller's result: the CI check is off and the publish actions only warn. v4.0.0 makes
`block` the default of the publish actions, where the check is the last line of defense before an
upload.

No reusable workflow of this repository calls the publish actions. Callers run them in their own
jobs ([publish.md](publish.md)), so a caller sets `package-contents: block` on its own publish step.

## Modes

- `off`: nothing runs. In a publish action the outputs read `off` and `0`.
- `report`: one `::warning` per denied path, naming the package and the rule. The step always passes.
  A lister that fails, or a bug in the check itself, is a warning too, with the verdict `error`.
- `block`: one `::error` per denied path. The step fails when any path is denied or a lister failed.

**No package found.** In `static-checks.yml` and the Task, the check judges each directory in
`package-contents-paths` on its own:

- **No manifest there:** a misconfigured path. It fails in `block` mode and warns in `report` mode,
  naming that path: "no publishable package at <path>; set package-contents-paths to the package
  directories". This holds even when other paths list or skip packages, and it makes a `pass` verdict
  `empty`.
- **Only unpublishable packages there** (`publish = false` crates, `"private": true` npm packages):
  nothing can ship, so the path passes. A notice names the packages: "no publishable package: demo-rust
  (publish = false), web (private)".
- **Packages listed:** the check lists and matches them against the deny list.

When every path holds only unpublishable packages, the verdict is `empty` and the step passes in every
mode. The check does not search the whole tree for manifests, because fixtures, vendored trees and
`node_modules` hold manifests that are never published. In a publish action an empty plan (every crate
already on crates.io) stays a notice and passes.

Each mode writes a job-summary table: package, ecosystem, file count and denied paths.

## Inputs

| Input | Where | Meaning |
|---|---|---|
| `package-contents` | static-checks, publish actions | `off`, `report` or `block`. |
| `package-contents-allow` | static-checks, publish actions | Newline-separated fnmatch globs (`*` crosses `/`, a directory covers its tree) of shipped paths that are never reported, for a deliberate export. For a package directory in the checkout, a glob matches the path inside the package (`AGENTS.md`) or the repository path (`packages/web/AGENTS.md`). For a prebuilt archive (the wheels and sdists of `publish-pypi`, an npm `.tgz` or `.tar.gz`, any wheel) and a directory outside the checkout, it matches the path inside the package only. |
| `package-contents-paths` | static-checks | Package directories to check, space or newline separated. Empty means the repository root. |

The Task reads the same values from `PACKAGE_CONTENTS`, `PACKAGE_CONTENTS_ALLOW` and
`PACKAGE_CONTENTS_PATHS`. Outputs: `package-contents-verdict` (`pass`, `warn`, `fail`, `error` or
`empty`, which means a configured path holds no manifest or no package there can ship), `package-contents-denied` (a count), and in static-checks `package-contents-results` (JSON,
one entry per package with its denied paths and rules).

## What each lister reads

In `static-checks.yml` and the Task, each directory in `package-contents-paths` (default `.`) is
checked for all three ecosystems:

- **Cargo:** a `Cargo.toml` there. `cargo metadata --no-deps` gives the workspace members at or below
  the directory. A member with `publish = false` is skipped with a notice. Each other member runs
  `cargo package --list --allow-dirty -p <crate>`, which compiles nothing.
- **npm:** a `package.json` there, and its workspaces: `workspaces` in package.json, else the
  `packages:` list of `pnpm-workspace.yaml` (`!` excludes, and `{web,cli}` and `{1..3}` expand as npm
  expands them). A workspace pattern that matches no `package.json` is an error. A `"private": true` package is
  skipped. Each other package runs `npm pack --dry-run --json --ignore-scripts` in its directory, so
  no `prepack` or `prepare` script runs.
- **Python:** a `pyproject.toml` with a `[build-system]` there, and the `[tool.uv.workspace]` members
  that have one. `uv build --out-dir <temp>` builds the sdist and the wheel. The check lists both
  archives, then deletes them. A build backend that compiles (maturin, scikit-build) compiles here too.

The publish actions check what they are about to upload:

- `publish-crates`: the crates of its plan.
- `publish-npm`: each entry of `packages`. A `.tgz` or `.tar.gz` file is read as it is. A directory
  depends on the mode, below.
- `publish-pypi`: each wheel and sdist already in `dist-dir`. It builds nothing.

**publish-npm and lifecycle scripts.** In `block` mode, the action runs `npm pack` in each package
directory, with its scripts (`prepack`, `prepare`, `postpack`), into a directory under `RUNNER_TEMP`.
It checks that tarball, then publishes that same tarball, so the files checked are the files uploaded.
Publishing a tarball runs no script, so a `prepublishOnly`, `publish` or `postpublish` script does not
run in `block` mode. Move such a step into `prepack` or an earlier job step. In `report` mode (the
v3.8.0 default) and `off` mode, the publish step is the v3.7.0 one, and the check lists the directory
with `npm pack --dry-run --ignore-scripts`. A file that a `prepack` or `prepare` script writes is
then published without being checked: that gap is why `block` packs for real.

A package directory outside the checkout, such as one staged under `RUNNER_TEMP`, is listed by its
absolute path, with no file annotation.

An sdist's and an npm tarball's paths are read without their top directory (`name-1.0/`, `package/`),
so every path is relative to the package root. A symlink or hardlink member counts under its own
name. The check does not follow its target.

## The deny list

One list in `scripts/ciwf/package_contents.py` (`DENY`) serves all three listers. An entry ending in
`/` is a directory, and any other entry a file or directory name. Both match at any depth, unless the
entry is marked as root-only.

**Agent and editor state:** `.pi/`, `.omp/`, `.claude/`, `.agents/`, `.codex/`, `.cursor/`, `.kiro/`,
`.beads/`, `.specify/`, `specs/`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.vscode/`, `.idea/`.

**CI and tooling config:** `.github/`, `.gitlab-ci.yml`, `.ciwf/`, `Taskfile.yml`, `Taskfile.yaml`,
`.taskrc*`, `.pre-commit-config.yaml`, `prek.toml`, `mise.toml`, `mise.lock`, `.mise*`,
`release-please-config.json`, `.release-please-manifest.json`, `renovate.json*`, `.renovaterc*`,
`clippy.toml`, `deny.toml`, `_typos.toml`, `.typos.toml`, `moon.yml`, `.moon/`, `.cargo/`, `.config/`,
`.gitattributes`, `.gitignore`, `.editorconfig`.

**Crates only:** `tests/`, `benches/`, `examples/` and `fuzz/` at the crate root, and `**/__fuzz__/**`
at any depth. A unit-test module such as `src/tests/mod.rs` is not at the root, so it ships.

cargo's own files (`Cargo.toml.orig`, `.cargo_vcs_info.json`, `Cargo.lock`) match no entry.

### The one exception: an sdist's root `.gitignore`

The check does not report the `.gitignore` at the root of a Python sdist
(`<name>-<version>/.gitignore`). hatchling always writes the repository's `.gitignore` there, even
when `only-include` or `exclude` leaves it out. A build from the sdist reads it to select the same
files.

The proof is `fixtures/package-contents/python/hatch`, built with uv 0.13.4 and hatchling 1.33.0. With
`only-include = ["src"]`, and with `exclude = [".gitignore"]` added, the sdist still holds
`.gitignore`. Every other `.gitignore` stays denied: one in a subdirectory of an sdist
(`fixtures/package-contents/python/hatch-nested`), and any in a wheel, a crate or an npm tarball.

## Fix a finding

Ship from an allowlist rather than excluding paths one by one:

- **Cargo:** `include = ["/src/**", "/Cargo.toml", "/README.md", "/LICENSE"]` in `[package]`.
- **npm:** `"files": ["dist", "index.js"]` in package.json.
- **hatch:** `only-include = ["src"]` under `[tool.hatch.build.targets.sdist]`, and `packages` under
  `[tool.hatch.build.targets.wheel]`.

A file that ships on purpose goes in `package-contents-allow`. A path that no entry denies, such as
`tsconfig.base.json` in `@srobroek/harness-kit`, needs no allow glob.

## Local

```yaml
includes:
  package:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/package.yml?ref=vX.Y.Z
    flatten: true
vars:
  PACKAGE_CONTENTS_PATHS: . packages/web
```

`task package:contents` runs `ciwf-package-contents`, the script CI runs, at the file's release. The
first run installs it with `uv tool install`, and later runs need no network. It blocks by default
(`PACKAGE_CONTENTS: report` warns only). A Cargo or npm check takes about a second, so it fits a
pre-push hook. A Python check builds the sdist and the wheel, which can take far longer, so it is no
prek hook.
