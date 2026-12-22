# Shared Taskfiles

`taskfiles/` holds the tasks that every repository's CI and developers run. A repository includes
them as [remote Taskfiles](https://taskfile.dev/docs/remote-taskfiles) and writes only its own
tasks. Task v3.55.0 or later is required: remote Taskfiles are generally available since 3.53.1
(no experiment flag), and 3.54.0 fixed a cache-poisoning bug in git includes.

| File | Tasks |
|---|---|
| `ci.yml` | `setup`, `lint`, `lint-changed`, `check`, `test`, `test-heavy`, `ci` |
| `rust.yml` | `check-rust`, `test-rust` |
| `python.yml` | `python-install`, `check-python`, `test-python` |
| `ts.yml` / `ts-bun.yml` | `ts-install`, `check-ts`, `test-ts` (pnpm, or Bun; include one) |
| `go.yml` | `check-go`, `test-go` |
| `shell.yml` | `check-shell`, `test-shell` |
| `terraform.yml` | `check-terraform`, `test-terraform` (`TF: tofu` for OpenTofu) |
| `docs.yml` | `docs-build`, `docs-serve` |

`check` and `test` run `check-<lang>` and `test-<lang>` for every word in `LANGS`, so a repository
includes one file per language it lists. `ci` runs `lint`, `check` and `test` in that order.

## Use them

```yaml
version: '3.55'

vars:
  LANGS: rust python

includes:
  ci:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/ci.yml?ref=vX.Y.Z
    flatten: true
  rust:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/rust.yml?ref=vX.Y.Z
    flatten: true
  python:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/python.yml?ref=vX.Y.Z
    flatten: true

tasks:
  gen:
    desc: Regenerate the schemas.
    cmds:
      - uv run --frozen scripts/gen.py
```

Beside it, `.taskrc.yml` and a `.gitignore` line:

```yaml
remote:
  trusted-hosts: [github.com]
  cache-expiry: 720h
```

```
.task/
```

- **Pin an exact release tag**, never `v2`-style moving tags. Task clones with `depth=1`, so a
  commit SHA does not work (`Remote branch <sha> not found`). Release tags are immutable. Renovate
  bumps the tag with the `customManagers` entry in `renovate/ci-workflows.json`, together with the
  workflow pins.
- **No `checksum:`.** The tag is immutable, and a checksum would need a manual change on every bump.
  Task 3.55.0 does enforce one: a mismatch stops before any task runs, and a pinned include skips
  the trust prompt. A raw URL takes a commit SHA, so `self-test` includes the files from
  `https://raw.githubusercontent.com/sjors-agentic/ci-workflows/<sha>/taskfiles/<file>`, pinned to
  the run's own commit (`task taskfiles-remote -- <sha>`).
- **`trusted-hosts`** stops Task asking before it runs a downloaded file. Each remote file asks
  once, and again when its content changes, so only trust a host while its tags are immutable.
  In CI the same list can come from `TASK_REMOTE_TRUSTED_HOSTS=github.com`. Without a terminal,
  an include that is neither trusted nor pinned exits 104 and runs nothing.
- **Offline.** With the default expiry, a git include needs the network on every run. `cache-expiry:
  720h` runs from the cache, and a bumped tag is a new URL, so it still downloads. `--offline` (or
  `TASK_REMOTE_OFFLINE=1`) runs from the cache whatever its age. A first run with no cache and no
  network cannot work.
- **Include one level deep.** A remote Taskfile that includes another relative file runs the nested
  tasks from the parent of the repository, so these files do not include each other. Include each
  language file from the repository's own Taskfile.
- **`flatten: true`** puts the tasks in the repository's namespace, which `check` and `test` need to
  find `check-<lang>`. They declare no variable defaults, because a default declared in an included
  file overrides the including file's value.
- **Precedence.** A variable inherited from the environment overrides `env:` and an undeclared
  template variable such as `CI_SKIP`. A `NAME=value` argument overrides global `vars:` and undeclared
  variables. Only task-level `vars:` and inline values resist both, so a shared task keeps a
  safety value inline. Arguments arrive after `--` as `{{.CLI_ARGS}}`, read with `set --` and
  quoted once.

## Change a shared task

A top-level task with the same name as a flattened one is an error (`Found multiple tasks`). To
replace a task, exclude it from the include. To extend one, also include the file under a namespace,
`internal: true`, and call it:

```yaml
includes:
  ci:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/ci.yml?ref=vX.Y.Z
    flatten: true
    excludes: [lint]
  base:
    taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/ci.yml?ref=vX.Y.Z
    internal: true

tasks:
  lint:
    desc: Hooks, then the repository's own lint.
    cmds:
      - task: base:lint
      - ./scripts/extra-lint.sh
```

## Called from the shared workflows

`lint.yml` (`task` input), `docs-publish.yml` (`build-task`) and `contracts.yml` (`cel-tasks`) run a
named task with `task <name>`. `lint.yml` first checks `task --list-all --json`, and falls back to
the built-in checks when the task is not listed, and skips that call when the Cargo target guard has
blocked the run, because loading a Taskfile can run repository shell code. `lint.yml` and
`docs-publish.yml` install Task 3.55.0 with `go-task/setup-task`. The contracts action uses a `task`
already on `PATH`, or installs Task 3.55.0 through mise. All three set
`TASK_REMOTE_TRUSTED_HOSTS=github.com`.
