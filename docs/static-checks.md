# static-checks.yml

`supply-chain.yml`, `security.yml` and `secrets-scan.yml` as three parts of one job, so a caller pays
for one runner and one setup instead of three. Each part runs the composite action its own workflow
runs (`actions/supply-chain`, `actions/security`, `actions/secrets-scan`), so the checks, the verdicts
and the SARIF artifacts (`sarif-supply-chain`, `sarif-security`, `sarif-secrets-scan`) are the same.

- Every input of the three workflows is here under a `supply-chain-`, `security-` or `secrets-scan-`
  prefix, with the same default. So are the outputs.
- `supply-chain`, `security` and `secrets-scan` (booleans, default `true`) turn a part off. A part that
  is off shows `off` in the summary, never pass.
- One job means one checkout: `exact-head`, `runs-on` and `timeout-minutes` (default 45, the sum of the
  three defaults) are shared.
- The secrets part runs first, then supply-chain, then security. The parts share one job timeout, so a
  supply-chain or security run that uses it up cannot take the history scan with it, and the scan reads
  the checkout before any other tool has read config that the checkout controls.
- Every enabled part runs, even after an earlier part failed. The last step writes one row per part to
  the job summary and fails the job when any enabled part did not succeed.
- With the secrets part on, the checkout holds the full history. On a pull request that part scans a
  worktree of the PR head, so it reads the same commits and the same `.gitleaks.toml` as
  `secrets-scan.yml` (tests/test_static_checks.py builds a history where they differ).
- Permissions: `contents: read` and `actions: read` (the security part's Scorecard), the union of the
  three.
- A fourth part, `package-contents` (`off`, `report` or `block`, default `off`), lists what each
  publishable crate, npm package and Python distribution would ship and reports or blocks the agent and
  tooling paths in it ([package-contents.md](package-contents.md)). It runs last, in `caller/`, with the
  runner's cargo and npm, and installs uv only when the runner has none. `package-contents-allow` and
  `package-contents-paths` go with it. Off, it shows `off` in the summary and runs no step.

## Layout

The job checks out the caller into `caller/` and this repository, at `job.workflow_sha` and sparse, into
`.ci-workflows/` beside it. Every part runs in `caller/`, so osv-scanner, trivy and checkov read only
the caller's tree, and a caller path can never overlay the actions. A part runs only when that checkout
succeeded (the checkout runs only when every step before it did). After that, a later part runs even
when an earlier part failed. The order is secrets, supply-chain, security. On a pull request the secrets
part scans a worktree of the PR head. The worktree is a new directory under `RUNNER_TEMP` for each job,
outside both checkouts, and a step that always runs removes it, whatever the later parts do, so a persistent runner's next job starts clean. `supply-chain.yml`,
`security.yml` and `secrets-scan.yml` use the same layout.

## Adopting it

None of the three is a required check, so no ruleset changes. The change has three parts, and they go
in one PR, because ci-gate's plan keys must equal its gated job ids ([ci-gate.md](ci-gate.md)):

1. **The job.** Replace the `supply-chain`, `security` and `secrets-scan` jobs with one
   `static-checks` job:

   ```yaml
   jobs:
     static-checks:
       needs: plan
       if: ${{ !cancelled() && needs.plan.result == 'success' && fromJSON(needs.plan.outputs.lanes).static-checks }}
       uses: sjors-agentic/ci-workflows/.github/workflows/static-checks.yml@<40-hex sha> # vX.Y.Z
       permissions: {contents: read, actions: read}
       with:
         supply-chain-languages: '["rust"]'
         security-languages: auto
         runs-on: ${{ vars.CI_RUNNER || 'ubuntu-latest' }}
   ```

   Rename each input with its part's prefix (`severity` on the supply-chain job becomes
   `supply-chain-severity`), and each output read (`needs.supply-chain.outputs.verdict` becomes
   `needs.static-checks.outputs.supply-chain-verdict`).

2. **The lane file.** Lane names are job ids, so the plan must stop naming the three old jobs and name
   `static-checks` instead. Replace the three lanes with one `static-checks` lane:
   - its path filter must select it for every change that selected any of the three. Pick the first
     rule that fits, in this order:
     1. Any old lane without `paths` and `paths-ignore`: no filter. The new lane runs on every change.
     2. All three use `paths` with no `!glob`: `paths` is the union of their globs.
     3. All three use `paths-ignore`: `paths-ignore` holds only the globs that all three list. A glob
        that only one or two of them ignore is dropped. With no glob in common, use no filter.
     4. Anything else is a `!glob` in a `paths` list, or `paths` on one lane and `paths-ignore` on
        another. Use no filter, because a combined list could skip a change that ran one of the old
        lanes. A negation only works on what comes before it in its own list (plan.md, the lane file).

     For example, if `supply-chain` ignores `["docs/**", "**/*.md"]`, `security` ignores
     `["docs/**", "src/**"]` and `secrets-scan` ignores `["docs/**"]`, the new lane ignores
     `["docs/**"]`. A change to `src/` still runs it, as it ran `supply-chain`. A change to `README.md`
     still runs it too, as it ran `security`.
   - its `tier` and `stage` match the old lanes. When they differ, take every tier any of the
     old lanes had, and `fast` unless all three were `slow`;
   - `force`, and plan.yml's `release-pr-lanes` input, name `static-checks` where they named any of the three.

   With `plan-adapter: booleans`, a plan that still holds `supply-chain`, `security` or
   `secrets-scan` fails the gate, and so does a plan that lacks `static-checks`. A caller without a
   plan (`plan-adapter: none`) changes only `needs`.

3. **The gate.** In the `ci-gate` job's `needs`, replace the three jobs with `static-checks`.
   Remove them from `advisory` too, if they were listed there.

`nightly.yml` and `sarif-upload.yml` callers need no change, because the artifact names are the same.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `supply-chain` | boolean | `true` | Run the supply-chain part. |
| `security` | boolean | `true` | Run the security part. |
| `secrets-scan` | boolean | `true` | Run the secrets-scan part. |
| `supply-chain-languages` | string | `auto` | auto, or a JSON array to force ("rust"), exclude ("!go"), detect ("auto"). Names: rust, python, js, go, ruby, actions. Others are ignored with a notice. |
| `supply-chain-mode` | string | `auto` | auto: diff on pull_request and merge_group, full otherwise; an exact-head checkout is full too. full: every resolved auditor. A merge group with no audited file is a no-op. |
| `supply-chain-full-scan-reason` | string | `""` | Non-empty forces full mode on a PR or merge group, for example when your CI classifier saw a .github/actions or mise.toml change. |
| `supply-chain-dependency-review` | string | `auto` | auto: run actions/dependency-review-action on pull_request when the repository is public or code-security is true. off: never. It compares the whole PR, not only root. |
| `supply-chain-code-security` | boolean | `false` | Set true for a private repository with GitHub Code Security (dependency graph). Public repositories have it. |
| `supply-chain-report-only` | string | `""` | Auditor names (space or comma separated) or `all` whose findings are reported but never fail. Errors still fail. |
| `supply-chain-enforce` | boolean | `true` | false computes and outputs the verdict but never fails the job (self-test, adoption dry runs). |
| `supply-chain-severity` | string | `high` | Lowest severity that fails: low, moderate, high or critical. Applies to osv-scanner (CVSS), dependency-review and zizmor; the other auditors fail on any finding. |
| `supply-chain-ignore-file` | string | `""` | Optional osv-scanner.toml-format file of global waivers. Per-directory osv-scanner.toml files always apply, each to its own subtree, for every auditor. |
| `supply-chain-exclude-paths` | string | `""` | Newline-separated fnmatch globs (repository-relative, `*` crosses `/`) that no auditor reads; osv-scanner results under them are dropped. |
| `supply-chain-root` | string | `.` | Directory to audit, relative to the repository root. |
| `supply-chain-go-version` | string | `1.27.5` | Go toolchain for govulncheck and osv-scanner's Go call analysis. |
| `supply-chain-osv-call-analysis` | boolean | `true` | true: osv-scanner runs Go call analysis, which needs the Go toolchain to load every package (cgo packages need their system libraries). A tool error from osv-scanner is retried once without it, with a warning. false: never run it; Go vulnerabilities then count without a reachability check. |
| `supply-chain-goos` | string | `["linux"]` | JSON array of GOOS values; govulncheck runs once per value, for example ["linux","windows"]. |
| `supply-chain-zizmor-online` | boolean | `false` | Run zizmor's online audits with the GITHUB_TOKEN. Costs REST calls; use it weekly. |
| `supply-chain-sarif` | boolean | `true` | Off pull_request, write SARIF per tool and workspace into the `sarif-supply-chain` artifact. Upload it with sarif-upload.yml. |
| `supply-chain-cache` | boolean | `true` | Restore the auditors' caches. Only trusted runs save them (docs/caching.md). false disables every GitHub cache. |
| `security-languages` | string | `auto` | auto, or a JSON array to force ("docker"), exclude ("!k8s") or detect ("auto"). Names: actions, docker, terraform, k8s. Others are ignored with a notice. |
| `security-root` | string | `.` | Directory to check, relative to the repository root. |
| `security-exclude-paths` | string | `""` | Newline-separated fnmatch globs (repository-relative) that no check reads. |
| `security-actionlint` | boolean | `true` | Run actionlint on workflow files. The pin check covers action.yml files. |
| `security-pins` | boolean | `true` | Run the SHA-pin check on `uses:` and `FROM` references. |
| `security-scorecard` | boolean | `true` | Run the OpenSSF Scorecard CLI, report-only. It runs only for a public repository on schedule or workflow_dispatch. |
| `security-trivy` | boolean | `true` | Run trivy config on Dockerfiles, Kubernetes manifests and Helm charts. |
| `security-checkov` | boolean | `true` | Run checkov on Terraform. |
| `security-enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `security-severity` | string | `high` | Lowest severity that fails trivy: low, moderate, high or critical. actionlint, the pin check and checkov fail on any finding. |
| `security-sarif` | boolean | `true` | Off pull_request, save SARIF per tool in the `sarif-security` artifact for sarif-upload.yml. |
| `security-cache` | boolean | `true` | Restore the uv cache that holds checkov. Only trusted runs save it (docs/caching.md). false disables it. |
| `secrets-scan-mode` | string | `auto` | auto: range on pull_request and merge_group, history otherwise. range or history forces one. |
| `secrets-scan-config` | string | `""` | gitleaks config path. Empty means .gitleaks.toml when present, else the gitleaks defaults. |
| `secrets-scan-baseline` | string | `""` | gitleaks baseline report (JSON) of accepted historical findings. Empty means none. |
| `secrets-scan-enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `secrets-scan-sarif` | boolean | `true` | Off pull_request, save the redacted SARIF as the `sarif-secrets-scan` artifact for sarif-upload.yml. |
| `package-contents` | string | `off` | off, report or block (docs/package-contents.md). report warns on each agent or tooling path a publishable crate, npm package or Python sdist or wheel would ship; block fails on one. It lists with cargo package --list, npm pack --dry-run and uv build, and publishes nothing. |
| `package-contents-allow` | string | `""` | Newline-separated fnmatch globs (`*` crosses `/`) of shipped paths never reported, package-relative or repository-relative, for a deliberate export. |
| `package-contents-paths` | string | `""` | Package directories to check, space or newline separated, each with its Cargo, npm or uv workspace members. Empty means the repository root. |
| `exact-head` | string | `auto` | auto, true or false, for the one checkout every part reads. true checks out the PR head commit, not the merge commit. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Ruby needs a runner with Ruby (hosted has it). |
| `timeout-minutes` | number | `45` | Job timeout, for all three parts. The default is the sum of the three workflows' defaults. |

#### Outputs

| Output | Description |
|---|---|
| `supply-chain-sarif` | 'true' when the run saved SARIF in the `sarif-supply-chain` artifact. A caller uploads it only then. |
| `supply-chain-verdict` | pass, fail, error, empty (nothing to audit) or skipped (a merge group that changed no audited file). |
| `supply-chain-findings` | Findings at or above the threshold, summed over every auditor (report-only included). |
| `supply-chain-failed` | Comma-separated auditors that failed the verdict. |
| `supply-chain-languages` | The resolved languages, as a JSON array. |
| `supply-chain-mode` | The plan the run follows: full, diff (pull_request or merge_group) or no-op (a merge group that changed no audited file). |
| `supply-chain-mode-reason` | The reason for the plan in mode. |
| `supply-chain-results` | JSON: auditor -> {"status": ran\|empty\|skipped\|error, "count", "ids", "waived", "report_only", "reason", "targets"}. |
| `supply-chain-cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |
| `security-sarif` | 'true' when the run saved SARIF in the `sarif-security` artifact. A caller uploads it only then. |
| `security-verdict` | pass, fail, error or empty. |
| `security-findings` | Findings that count toward the verdict, summed over the checks. |
| `security-languages` | The resolved languages, as a JSON array. |
| `security-results` | JSON: check -> {"status": ran\|empty\|skipped\|error, "count", "ids", "reason", "report_only"}. |
| `security-cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |
| `secrets-scan-sarif` | 'true' when the run saved SARIF in the `sarif-secrets-scan` artifact. A caller uploads it only then. |
| `secrets-scan-verdict` | pass, fail (leaks found) or error. |
| `secrets-scan-findings` | Number of leaks found. |
| `package-contents-verdict` | pass, warn (report mode found a denied path), fail (block mode found one), error (a lister failed) or empty (a configured path holds no package manifest, or no package can be published). No value when package-contents is off. |
| `package-contents-denied` | Number of denied paths the packages would ship, after package-contents-allow. |
| `package-contents-results` | JSON list: {"package", "ecosystem", "where", "files", "denied": [{"path", "rule"}]}, or {"package", "ecosystem", "where", "error"} for a lister that failed. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
