# contracts.yml

Runs the contract gates of design §15 for each contract kind in a repository. One `contracts`
job runs [actions/contracts](../actions/contracts/README.md). When CEL rules are present, a
`cel-engines` matrix runs the supported-profile suite with one cell per engine.

```yaml
jobs:
  plan:
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}

  contracts:
    needs: [plan]
    if: ${{ !cancelled() && fromJSON(needs.plan.outputs.lanes).contracts }}
    uses: sjors-agentic/ci-workflows/.github/workflows/contracts.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      required: ${{ needs.plan.outputs.contracts-required }}
      base-sha: ${{ needs.plan.outputs.base-sha }}
      head-sha: ${{ needs.plan.outputs.head-sha }}
      plan-digest: ${{ needs.plan.outputs.contracts-plan-digest }}
      openapi-docs: docs/api/{stem}.html
      conformance-command: task contracts-conformance

  ci-gate:
    needs: [plan, contracts]
    if: always()
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.plan.outputs.lanes }}
      planner: plan
```

`plan` selects its `contracts` lane when `contracts-required` is not empty. `ci-gate` fails a
selected `contracts` job that did not succeed. It accepts the skip of an unselected one.

The job needs `permissions: contents: read` and takes no secrets. It reads the base commit and
the last stable tag through `github.token`, so a private repository needs no extra grant.

## What it checks

Tool versions are the `toolchain-api` Contract tooling pins. The action checks each
`<tool> --version` against its pin. Gate numbers are that skill's "Required CI gates".

| Kind | Found by default |
|---|---|
| `typespec` | a directory with `tspconfig.yaml` |
| `jsonschema` | `**/*.schema.json` |
| `openapi` | `**/openapi*.{json,yaml,yml}` and `**/*.openapi.{json,yaml,yml}` |
| `proto` | a directory with `buf.yaml` |
| `jsonrpc` | the manifest, or the `openrpc-paths`, `mcp-snapshots` and `jsonrpc-test-command` inputs |
| `cel` | the manifest only |

`typespec`:

- gate 1: `tsp format --check "**/*.tsp"`;
- gate 2: `tsp compile . --warn-as-error`;
- gate 3: `git status --porcelain` on `generated-dirs`, after the compile and `generate-command`;
- gate 9, when the repository publishes a JSON Schema (a file in `jsonschema-paths` that is not
  meta-only): `generate-command` writes `docs-output`, which must exist and passes the drift check;
- gate 10: `conformance-command`.

The emitted `jsonschema` and `openapi` kinds run in the same job.

`jsonschema`:

- gate 7: `jsonschema metaschema`, `jsonschema lint` and the pattern-dialect lint;
- gate 8: `schema-compat` against the base, plus `json-schema-diff` for draft-07 schemas;
- gate 9, when `docs-output` is set outside a TypeSpec repository: `generate-command` writes it,
  and it must exist and pass the drift check;
- the schema mutations.

A file that matches `jsonschema-meta-only` gets gate 7 only, the pattern-dialect lint included,
even when it also matches `jsonschema-paths`. A meta-only match alone selects the kind.

`openapi`:

- gate 4: `redocly lint` with the committed `redocly.yaml`;
- gate 4: the status-key and `jsonSchemaDialect` check, and the pattern-dialect lint;
- gate 5: `redocly build-docs` to `openapi-docs`;
- gate 6: `oasdiff breaking --severity-levels <file>`;
- gate 7: `jsonschema metaschema` and `jsonschema lint` on the payload schemas (OpenAPI 3.1 and
  later), projected into one document under `$defs`. Lint skips the rules about that wrapper's
  root and the OpenAPI number formats (`int32`, `int64`, `float`, `double`);
- gate 8: `schema-compat` on `components.schemas` and on each inline request and response schema,
  also behind a referenced `requestBody` or response. The pattern-dialect lint reads the same
  schemas;
- the HTTP mutations.

The action bundles each document with `redocly bundle` from its own commit's tree, so relative
`$ref` files resolve on both sides. Gates 6 and 8 compare every document that exists at both
commits, so a change in a referenced file alone is compared too.

`proto`, per module:

- `buf format -d --exit-code` and `buf lint`;
- `buf breaking --against "<repo>/.git#ref=<base>,subdir=<module>"`;
- with a `buf.gen.yaml`: `buf generate` from the module directory, then `git status --porcelain`
  on `buf-generated-dirs`. A `buf.gen.yaml` without `buf-generated-dirs` fails.

`jsonrpc`:

- OpenRPC: `jsonschema validate` against the vendored OpenRPC 1.14.9 meta-schema;
- OpenRPC: gate 8 on the params and the result of each method;
- MCP: every selected `tools/list` snapshot against the base, a new one against an empty tool
  list. A removed tool fails. So does a narrowed input or output schema;
- stdio: `jsonrpc-test-command`.

`cel` runs the `business-rules-ci` tasks through `task`. Every step needs a task. The `suite` task gets the engine as its CLI argument (`task <suite-task> -- <engine>`):

- drift, check, bundle and conformance;
- `cli-tests`, with `cel-expr` 0.4.0 (`cel-expr-version`), verified before use;
- one `cel-engines` cell per engine, which runs the suite on the bundle the check verified.
  `contracts.yml` hands the `cel-bundle` directory to each cell as an artifact and replaces the
  checked-out directory with it. With engines listed, a missing `cel-bundle` fails.

Gate 5 is required for every HTTP contract. Without `openapi-docs`, the kind fails. Gate 10 is
required for every TypeSpec project. Without `conformance-command`, the kind fails, unless an
allow-file entry with a reason exempts the project (`rule: conformance-exempt`).

`generate-command` takes a command per kind. When a kind has a command or generated directories
(`contracts.kinds.<kind>.generated`), gate 3 runs the command and checks the directories. A
directory without a command to regenerate it fails. Gates 3 and 9 trust the configured
generator: an output that is already correct passes whether or not the command rewrote it.

### schema-compat

`schema-compat` is ciwf's additive-only check (`scripts/ciwf/schema_compat.py`). It compares the
base document with the head document, subschema by subschema, and fails on any change that lets
the head reject a document the base accepted.

| Rule | Fails when |
|---|---|
| `property-removed` | a property of the base is gone |
| `definition-removed` | a `$defs`, `definitions` or `components.schemas` entry is gone |
| `type-narrowed` | the head allows fewer types, or an OpenAPI 3.0 `nullable: true` was dropped |
| `enum-narrowed` | a new `enum` or `const`, or a removed enum value. Values compare by type and exact value: `0.5` equals `0.50`, not `"0.5"` |
| `format-narrowed`, `pattern-narrowed` | a `format` or `pattern` was added or changed |
| `bound-narrowed` | a lower bound was raised or added, an upper bound lowered or added, or `multipleOf` or `uniqueItems` added. `minimum` and `exclusiveMinimum` count as one endpoint, and so do the maximum keywords |
| `required-added` | a property is newly required |
| `sealed-property-added` | a property was added to a model sealed at the base, optional or not |
| `seal-added` | an open model is now sealed, or its additional properties were narrowed |
| `ref-changed` | a `$ref` was added or points elsewhere |
| `branch-removed` | fewer `anyOf` or `oneOf` branches |
| `combinator-added` | a new `oneOf` (other than a single always-true branch), a new `anyOf` without an always-true branch, or more `allOf` members |
| `id-changed` | an `$id` changed |
| `schema-narrowed` | a subschema that accepted every value now accepts none |
| `schema-removed` | the document is gone: a deletion, or a rename that the allow-file does not map |
| `method-removed`, `tool-removed` | an OpenRPC method or an MCP tool is gone |

A head subschema of `true` or `{}` accepts every value, but its removed properties, definitions
and `$id` still fail. Numbers in JSON documents compare as exact decimals. An invalid keyword
value, such as `"type": 123`, is the metaschema gate's finding; `schema-compat` skips it. A model is sealed when
`additionalProperties` or `unevaluatedProperties` is `false` or `{"not": {}}`. The TypeSpec 1.18 emitters write `{"not": {}}`. The check does not compare
`if`/`then`/`else`, `dependentSchemas`, `contains`, `patternProperties` or `propertyNames`, and
it pairs `anyOf` and `oneOf` branches by position. It compares a `$ref` target where the target
is defined, not at each place that uses it.

### Mutations

With `mutations: true` (the default), the action applies each mutation to a copy of every head
document and requires the gates to fail on the copy:

- JSON Schema, through `schema-compat`:
  - remove a property;
  - narrow a type;
  - add a required property;
  - add an optional property to a sealed model.
- OpenAPI, through oasdiff with the severity file:
  - `new-required-request-property`;
  - `request-property-max-decreased`;
  - `response-property-enum-value-added`;
  - `request-property-removed`.
- OpenAPI, through `schema-compat`: the sealed-model addition. oasdiff does not flag it.

Each mutation is its own gate, `mutation:<name>`. It is `n/a` when no document has anything that
mutation can change. Bump oasdiff only after these mutations pass.

## Base and plan

- `base-sha` comes from `plan`. Without it, the workflow takes the base from the event:
  - a PR: the PR base;
  - a merge group: the [merge_group diff base](plan.md#the-merge_group-diff-base);
  - a push: the commit before the push;
  - a release-please PR, a schedule or a dispatch: the last stable `vX.Y.Z` tag.
- The action fails when it finds no base, or cannot fetch it. A repository with no stable tag
  therefore passes `base-sha` on a schedule or a release-please PR.
- The manifest is the `contracts` section of `.github/ci-lanes.yml`, read at the base and at the
  head. A path input overrides the manifest for its kind.

  ```yaml
  contracts:
    exclude: ["specs/**", "archive/**"]
    kinds:
      jsonschema:
        paths: ["**/*.schema.json", "packages/schemas/events.json"]
        inputs: ["scripts/gen-schemas.py"]
        generate: task check-contracts-ts
        generated: ["packages/contracts/src/generated"]
        lint-exclude: ["empty_object_as_true"]
      typespec:
        emits: ["jsonschema", "openapi"]
        generated: ["contracts/generated"]
        conformance: task contracts-conformance
      cel:
        paths: ["rules/**"]
        engines: ["go", "python"]
        tasks: {drift: cel-drift}
  ```

- The action recomputes the plan's path pairs from both manifests and both trees with
  `ciwf.contracts_plan`. It fails `plan-mismatch` when its digest differs from `plan-digest`. A
  base commit without a manifest counts with the default globs.
- Every planned pair must reach the gates of its kind, at each commit whose path plan's own
  selection (the manifest globs and exclude) holds: a rename at both. A path input or an
  `exclude` that drops one fails `plan-not-covered: <kind> <status> <path>`. A move into an
  excluded directory, such as `archive/`, needs only its removal checked.
- A deleted document fails `schema-removed` and names its base path. That includes a document
  whose manifest entry the same PR removed.
- A required kind that did not run fails `required-not-run: <kind>`. A kind that compared no
  document and ran no command counts as not run, even when it found paths. Pass plan's `contracts-required` as `required`.

## Allow-file

`contracts/breaking-allow.yml` (input `allow-file`) records intentional breaks for every kind:

```yaml
allow:
  - schema: schemas/v1/run.schema.json   # or operation: "POST /runs" for oasdiff
    rule: property-removed               # a schema-compat rule, an oasdiff id or a buf rule
    pointer: /properties/legacy          # optional: this subschema and below
    reason: legacy moved to v2
    version: 2.0.0                       # the new schema version
    expires: 2027-06-30                  # optional
  - schema: schemas/v1/old.schema.json
    rule: renamed
    to: schemas/v1/new.schema.json
    reason: the file name follows the model
    version: 2.0.0
    expires: 2027-06-30
```

Each entry needs a reason. A break and a rename also need a new version and an expiry date. An
entry without them fails the run. An expired entry stops applying, and the action reports it as a
warning. A `conformance-exempt` entry needs a reason only. `renamed` compares the old document with
the new one instead of reporting a removal.

## Outputs and results

`results` holds one object per kind that the action started: `status` (`pass`, `fail` or `error`), `gates`, the
`base_paths` and `head_paths` it checked, `findings` (gate, path, rule, message; the first 50),
`allowed` and `notes`. The step summary shows the same table.

## Self-test

`self-test-contracts.yml` runs one job per group of cases (`cel`, `jsonrpc`, `jsonschema`, `openapi`
and `other`) in `fixtures/contracts/cases/<case>/`. Each case holds a base tree, a head tree and
the expected result. `scripts/selftest_contracts.py` builds the two commits, runs the check step
of the action, and compares the outputs with the expectation. The `with:` plumbing of the composite
itself is covered by the `contracts.yml` calls below. Each kind has a
passing case and a failing case. The breaking checks compare the head with the base commit.
The workflow also calls `contracts.yml` on this repository four times:

- a passing run;
- a required kind that does not run;
- CEL with two engines. The bundle is built in the job and never committed, so each cell must
  receive it. One engine fails its cell, so the exported verdict must fail.
- CEL again in the same run, with one engine. Its artifacts must not collide with the first
  call's, and its verdict must pass.

The TypeSpec cases use `fixtures/contracts/typespec/ok`, a project compiled with
`@typespec/compiler` 1.18.0. Its `generated/` output is committed unedited, and the unit tests
in `tests/test_schema_compat.py` run every mutation against it.

Not exercised:

- `buf generate` itself: the module would need a plugin binary or the Buf Schema Registry. The
  case `proto-gen-no-dirs` covers the configuration check.
- Skipping the job on a README-only PR in a JSON-Schema-only repository. That decision is
  `plan.yml`'s `contracts-skippable`.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `kinds` | string | `auto` | auto: the kinds present at the base or the head, plus required. Or a JSON list. |
| `required` | string | `[]` | plan's contracts-required (JSON list). A required kind that did not run fails required-not-run. |
| `base-sha` | string | `""` | plan's base-sha. Empty resolves it here (the PR base or the merge group's merge base with its base branch, else the last stable tag). |
| `head-sha` | string | `""` | plan's head-sha. Empty uses the commit the event checks out, the PR head under exact-head. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. A non-empty head-sha wins. |
| `plan-digest` | string | `""` | plan's contracts-plan-digest. A different recomputed digest fails plan-mismatch; `unresolved` (plan had no merge group base) requires every kind present in base..head. |
| `lanes-file` | string | `.github/ci-lanes.yml` | The lane file whose contracts section is the manifest. |
| `exclude` | string | `""` | JSON list of globs no kind reads. Empty uses the manifest, else the defaults (actions/contracts). |
| `allow-file` | string | `contracts/breaking-allow.yml` | The allow-file for intentional breaks. |
| `typespec-projects` | string | `""` | JSON list of TypeSpec project directories. |
| `generated-dirs` | string | `""` | JSON list of the TypeSpec generated directories (gate 3). |
| `generate-command` | string | `""` | JSON map of kind to its regenerate command (gate 3). |
| `conformance-command` | string | `""` | Gate 10, the labeled corpus harness (required for TypeSpec). |
| `docs-output` | string | `""` | Gate 9, the generated reference docs of a published JSON Schema (required with TypeSpec). |
| `typespec-version` | string | `1.18.0` | The @typespec/compiler version tsp --version must print. |
| `jsonschema-paths` | string | `""` | JSON list of globs of owned, published JSON Schemas. |
| `jsonschema-meta-only` | string | `""` | JSON list of globs checked by gate 7 only. |
| `jsonschema-lint-exclude` | string | `""` | JSON list of Sourcemeta lint rules to skip. |
| `openapi-paths` | string | `""` | JSON list of OpenAPI globs. |
| `redocly-config` | string | `""` | The committed redocly.yaml (gate 4). |
| `oasdiff-severity` | string | `""` | The oasdiff severity file (gate 6). |
| `openapi-docs` | string | `""` | Gate 5 output, required for every HTTP contract; {stem} is the document's name. |
| `buf-modules` | string | `""` | JSON list of buf module directories. |
| `buf-generated-dirs` | string | `""` | JSON list of the directories buf generate writes. |
| `openrpc-paths` | string | `""` | JSON list of OpenRPC document globs. |
| `mcp-snapshots` | string | `""` | JSON list of committed MCP tools/list snapshot globs. |
| `jsonrpc-test-command` | string | `""` | The scripted-peer test over the committed frame corpus. |
| `cel-tasks` | string | `""` | JSON map from CEL step to task name (business-rules-ci names by default). |
| `cel-engines` | string | `""` | JSON list of CEL engines. Empty uses the manifest's engines. |
| `cel-expr-version` | string | `0.4.0` | The cel-expr release for the cli-tests step. The action verifies it first. |
| `cel-bundle` | string | `""` | The CEL bundle directory. Empty uses the manifest's bundle. Each cel-engines cell gets the verified bundle. |
| `mutations` | boolean | `true` | Apply ciwf's schema and HTTP mutations to the head documents; each must fail. |
| `setup` | string | `{}` | JSON object of setup-ci inputs (tools, install, install-dirs, ...), or "none" to skip setup-ci. |
| `enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `dry-run` | boolean | `false` | Same as enforce false. |
| `runs-on` | string | `"ubuntu-latest"` | JSON runs-on, a JSON string or label list. A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `20` | Job timeout on hosted runners. |
| `pool-timeout-minutes` | number | `35` | Job timeout when runs-on is a pool runner; it includes the wait for a slot (design §20.7). |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass or fail, over the contracts job and every cel-engines cell. |
| `results` | JSON per kind (actions/contracts results). |
| `required` | The required kinds, as JSON. |
| `ran` | JSON list of the kinds that ran. |
| `problems` | JSON list of run-level failures (plan-mismatch, required-not-run, allow-file errors). |
| `cel-engines` | JSON list of the CEL engines the cel-engines matrix ran. |
| `cel-verdicts` | JSON: engine -> pass, fail or missing, one per cel-engines cell. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
