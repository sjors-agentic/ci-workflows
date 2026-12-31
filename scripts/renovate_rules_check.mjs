#!/usr/bin/env node
// Evaluate the shared Renovate preset (renovate/default.json plus renovate/ci-workflows.json) with
// the pinned Renovate's own rule evaluator, and check each case's labels, automerge, dashboard
// approval and group. The validator (`renovate-config-validator --strict`) only checks the schema;
// this checks what the rules do.
//
// Run through `task renovate`, which puts the pinned renovate package on PATH:
//   npm exec --yes --package renovate@45.35.2 -- node scripts/renovate_rules_check.mjs [preset.json ...]
// With no argument it checks renovate/default.json. To check another repository's preset against
// the same cases, pass local JSON files; they merge in order, later files overriding earlier ones.
// A github>sjors-agentic/ci-workflows//renovate/<name> extends resolves to this checkout, so a preset
// that extends this one needs only its own file. Any other github> extends is skipped with a note:
// add its file to the list. A #ref pin on any extends, or a non-empty ignorePresets, is an error.
// Set RENOVATE_DIR to a renovate package directory to bypass the PATH lookup. RENOVATE_VERSION
// (default: the version in Taskfile.yml's renovate_version) must equal the loaded package's version.
//
// How a case is evaluated, mirroring renovate/workers/repository/updates/flatten.js:
//   1. applyPackageRules, merge the update-type block, applyPackageRules again.
//   2. A vulnerability alert from Renovate's own alert path (GHSA/OSV) is appended as a forced rule
//      after all packageRules, as init/vulnerability.js does. The php2shell case needs no extra rule:
//      config:recommended's security:php2shell rule marks it isVulnerabilityAlert without force.
//   3. Upgrades sharing a branchName are aggregated with generateBranchConfig, so a group's labels
//      (union), automerge (all members) and dashboard approval (any member) are the real ones.

import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "..");

function pinnedVersion() {
  if (process.env.RENOVATE_VERSION) return process.env.RENOVATE_VERSION;
  const m = /^\s+renovate_version:\s*"([^"]+)"/m.exec(readFileSync(path.join(repo, "Taskfile.yml"), "utf8"));
  if (!m) throw new Error("renovate_version not found in Taskfile.yml");
  return m[1];
}

// `npm exec --package renovate@X` adds <cache>/node_modules/.bin to PATH; follow its symlink.
function findRenovate() {
  if (process.env.RENOVATE_DIR) return path.resolve(process.env.RENOVATE_DIR);
  for (const dir of (process.env.PATH ?? "").split(path.delimiter)) {
    const bin = path.join(dir, "renovate-config-validator");
    if (existsSync(bin)) return path.resolve(path.dirname(realpathSync(bin)), "..");
  }
  throw new Error("renovate is not on PATH: run through `npm exec --package renovate@<version> -- node ...`");
}

const renovateDir = findRenovate();
const version = JSON.parse(readFileSync(path.join(renovateDir, "package.json"), "utf8")).version;
if (version !== pinnedVersion()) throw new Error(`renovate ${version} loaded, ${pinnedVersion()} pinned`);

const load = (p) => import(pathToFileURL(path.join(renovateDir, "dist", p)).href);
const { getConfig } = await load("config/defaults.js");
const { resolveConfigPresets } = await load("config/presets/index.js");
const { mergeChildConfig } = await load("config/utils.js");
const { applyPackageRules } = await load("util/package-rules/index.js");
const { applyUpdateConfig } = await load("workers/repository/updates/flatten.js");
const { generateBranchConfig } = await load("workers/repository/updates/generate.js");

const PRESET_REF = /^github>sjors-agentic\/ci-workflows\/\/renovate\/([\w-]+)$/;

// Presets come from the working tree, so the check covers uncommitted edits. config:recommended
// and the other internal presets resolve offline. A github> extends of this repository's own
// presets (renovate/<name>.json here, unpinned) is read from this checkout and expanded recursively. Any
// other github> extends cannot be resolved offline: pass the file as an argument instead.
const readJson = (file) => JSON.parse(readFileSync(file, "utf8"));

// Unsupported inputs fail loudly: a silent pass would test a different config than Renovate runs.
async function expand(file) {
  const preset = readJson(file);
  if (preset.ignorePresets?.length)
    throw new Error(`${file}: ignorePresets is not supported (it changes which presets resolve); remove it to check this file`);
  let acc = {};
  for (const e of preset.extends ?? []) {
    if (e.includes("#"))
      throw new Error(`${file}: ${e}: pinned presets are not supported; check against the pinned revision's checkout`);
    const own = PRESET_REF.exec(e);
    if (own) acc = mergeChildConfig(acc, await expand(path.join(repo, "renovate", `${own[1]}.json`)));
    else if (e.startsWith("github>")) console.warn(`note: ${file}: ${e} is not resolved offline; pass its file as an argument`);
    else acc = mergeChildConfig(acc, (await resolveConfigPresets({ extends: [e] }, {})).config);
  }
  const { extends: _extends, ...rest } = preset;
  return mergeChildConfig(acc, rest);
}

// Argument: local preset JSON files, merged in order (default renovate/default.json). A later file
// overrides an earlier one like an extending preset overrides the one it extends, and its
// packageRules come after. Relative paths are relative to the current directory.
async function buildConfig() {
  const files = process.argv.slice(2);
  if (!files.length) files.push(path.join(repo, "renovate", "default.json"));
  let merged = getConfig();
  for (const f of files) merged = mergeChildConfig(merged, await expand(path.resolve(f)));
  return merged;
}

let config;
try {
  config = await buildConfig();
} catch (err) {
  console.error(`error: ${err.message}`);
  process.exit(1);
}

const UPDATE_TYPES = ["major", "minor", "patch", "pin", "digest", "lockFileMaintenance", "replacement"];

async function evaluate(rawUpgrade, alert, repoConfig = {}, base = config) {
  const upper = (s) => s[0].toUpperCase() + s.slice(1);
  // A repository's own packageRules come after the preset's, as in an extending config.
  const rules = [...base.packageRules, ...(repoConfig.packageRules ?? [])];
  let cfg = { ...base, ...repoConfig, packageRules: rules, ...rawUpgrade };
  cfg.packageName ??= cfg.depName;
  if (alert) {
    // init/vulnerability.js appends one forced rule per advisory, after every other packageRule.
    cfg.packageRules = [
      ...rules,
      {
        matchDatasources: [cfg.datasource],
        matchPackageNames: [cfg.packageName],
        matchCurrentVersion: `< ${alert.firstPatchedVersion}`,
        vulnerabilityFixVersion: alert.firstPatchedVersion,
        isVulnerabilityAlert: true,
        force: { ...config.vulnerabilityAlerts },
      },
    ];
  }
  if (cfg.updateType === "lockFileMaintenance") {
    cfg = mergeChildConfig(cfg, cfg.lockFileMaintenance);
    cfg.isLockFileMaintenance = true;
    cfg = await applyPackageRules(cfg, "lock-file-maintenance-merge");
    cfg = mergeChildConfig(cfg, cfg.lockFileMaintenance);
    cfg = await applyPackageRules(cfg, "lock-file-maintenance-merge-2");
  } else {
    cfg[`is${upper(cfg.updateType)}`] = true;
    cfg = await applyPackageRules(cfg, "datasource-merge");
    cfg = mergeChildConfig(cfg, cfg[cfg.updateType]);
    for (const t of UPDATE_TYPES) delete cfg[t];
    cfg = await applyPackageRules(cfg, "update-type-merge");
  }
  delete cfg.packageRules;
  return applyUpdateConfig(cfg);
}

function branches(upgrades) {
  const byBranch = new Map();
  for (const u of upgrades) byBranch.set(u.branchName, [...(byBranch.get(u.branchName) ?? []), u]);
  return [...byBranch.values()].map((members) => {
    const b = generateBranchConfig(members);
    return {
      labels: b.labels,
      automerge: b.automerge === true,
      approval: b.dependencyDashboardApproval === true,
      group: b.upgrades.length > 1 || b.isGroup ? b.groupName : null,
      size: b.upgrades.length,
      branch: b.branchName,
    };
  });
}

// Renovate's lookup sets newMajor/newMinor/newPatch from the new version; branch topics use them.
function versionParts(value) {
  const m = /^[^0-9]*(\d+)(?:\.(\d+))?(?:\.(\d+))?/.exec(value);
  return m ? { newMajor: Number(m[1]), newMinor: Number(m[2] ?? 0), newPatch: Number(m[3] ?? 0) } : {};
}

// Dependency factories. versioning matches what each manager uses.
const dep = (manager, datasource, versioning, depName, updateType, currentValue, newValue, extra = {}) => ({
  manager,
  datasource,
  versioning,
  depName,
  updateType,
  currentValue,
  newValue,
  currentVersion: currentValue.replace(/^[\^~=]+/, ""),
  newVersion: newValue.replace(/^[\^~=]+/, ""),
  ...versionParts(newValue),
  ...extra,
});
const npm = (name, type, from, to, extra) => dep("npm", "npm", "npm", name, type, from, to, extra);
const action = (name, type, from, to, extra) =>
  dep("github-actions", "github-tags", "docker", name, type, from, to, extra);

const gomod = (name, type, from, to, extra) => dep("gomod", "go", "semver", name, type, from, to, extra);
const BABEL = { sourceUrl: "https://github.com/babel/babel" };
const babel = (name, type, from, to) => npm(name, type, from, to, BABEL);

const ROUTINE = ["dependencies", "deps:routine"];
const MAJOR = ["dependencies", "major"];
const SECURITY = ["dependencies", "security"];
const NPM_GROUP = "npm minor and patch";
const ACTIONS_GROUP = "github actions";
const GOMOD_GROUP = "gomod minor and patch";

// The cargo-dist cases use what the custom manager emits from a real dist-workspace.toml, so the
// rules are checked against its depType rather than a copy of it.
const cargoDistPreset = readJson(path.join(repo, "renovate", "cargo-dist.json"));
const { extractPackageFile } = await load("modules/manager/custom/regex/index.js");
const distWorkspace = readFileSync(path.join(repo, "tests", "data", "slopvac-dist-workspace.toml"), "utf8");
const [pinned] = (await extractPackageFile(distWorkspace, "dist-workspace.toml", cargoDistPreset.customManagers[0])).deps;
const cargoDist = (type, from, to, extra) =>
  dep("custom.regex", pinned.datasource, "semver-coerced", pinned.depName, type, from, to, { depType: pinned.depType, ...extra });
const CARGO_DIST_NOTES = cargoDistPreset.packageRules[0].prBodyNotes;
const CARGO_DIST_FIELDS = { addLabels: ["cargo-dist"], minimumReleaseAge: "7 days", prBodyNotes: CARGO_DIST_NOTES };
// renovate/cargo-dist.json on its own, which sets no labels of its own besides addLabels.
const standalone = mergeChildConfig(getConfig(), await expand(path.join(repo, "renovate", "cargo-dist.json")));

// expect: one entry per resulting PR branch, in order of first upgrade.
// fields: values every evaluated upgrade of the case must carry.
const cases = [
  { name: "cargo-dist 0.x minor waits for approval and never automerges",
    upgrades: [cargoDist("minor", "0.34.0", "0.35.0")], fields: CARGO_DIST_FIELDS,
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "cargo-dist 0.x patch does not automerge",
    upgrades: [cargoDist("patch", "0.34.0", "0.34.1")], fields: CARGO_DIST_FIELDS,
    expect: [{ labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 }] },
  { name: "cargo-dist stable minor and patch neither automerge nor group",
    upgrades: [cargoDist("minor", "1.0.0", "1.1.0"), dep("custom.regex", "pypi", "pep440", "ast-grep-cli", "patch", "1.0.0", "1.0.1")],
    expect: [
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "cargo-dist major waits for approval", upgrades: [cargoDist("major", "1.1.0", "2.0.0")], fields: CARGO_DIST_FIELDS,
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "cargo-dist security fix does not automerge", fields: { ...CARGO_DIST_FIELDS, minimumReleaseAge: null },
    upgrades: [cargoDist("patch", "1.1.0", "1.1.1", { isVulnerabilityAlert: true })],
    expect: [{ labels: SECURITY, automerge: false, approval: false, group: null, size: 1 }] },
  { name: "cargo-dist standalone: major waits for approval", base: standalone, fields: CARGO_DIST_FIELDS,
    upgrades: [cargoDist("major", "1.1.0", "2.0.0")],
    expect: [{ labels: [], automerge: false, approval: true, group: null, size: 1 }] },
  { name: "cargo-dist standalone: 0.x minor waits for approval", base: standalone, fields: CARGO_DIST_FIELDS,
    upgrades: [cargoDist("minor", "0.34.0", "0.35.0")],
    expect: [{ labels: [], automerge: false, approval: true, group: null, size: 1 }] },
  { name: "control: the same name from github-tags keeps the default policy",
    fields: { addLabels: [], minimumReleaseAge: "3 days", prBodyNotes: [] },
    upgrades: [
      dep("custom.regex", "github-tags", "semver", "axodotdev/cargo-dist", "minor", "1.0.0", "1.1.0"),
      dep("custom.regex", "pypi", "pep440", "ast-grep-cli", "patch", "1.0.0", "1.0.1"),
    ],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: "custom.regex minor and patch", size: 2 }] },
  { name: "stable minor (npm)", upgrades: [npm("lodash", "minor", "4.1.0", "4.2.0")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "stable patch (npm)", upgrades: [npm("lodash", "patch", "4.1.0", "4.1.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "stable minor and patch, same manager, grouped",
    upgrades: [npm("lodash", "minor", "4.1.0", "4.2.0"), npm("chalk", "patch", "5.1.0", "5.1.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: NPM_GROUP, size: 2 }] },
  { name: "stable minor with range (npm ^1.2.0)", upgrades: [npm("lodash", "minor", "^1.2.0", "^1.3.0")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "stable minor (github-actions v4.1.0)", upgrades: [action("actions/checkout", "minor", "v4.1.0", "v4.2.0")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "stable minors (github-actions) grouped",
    upgrades: [action("actions/checkout", "minor", "v4.1.0", "v4.2.0"), action("actions/cache", "patch", "v4.0.0", "v4.0.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: ACTIONS_GROUP, size: 2 }] },
  { name: "digest (docker)",
    upgrades: [dep("dockerfile", "docker", "docker", "node", "digest", "22", "22", { currentDigest: "sha256:aaaaaaa", newDigest: "sha256:bbbbbbb" })],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "pin (docker)",
    upgrades: [dep("dockerfile", "docker", "docker", "node", "pin", "22", "22", { newDigest: "sha256:bbbbbbb" })],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "pinDigest (github-actions) grouped with a stable minor",
    upgrades: [
      action("actions/checkout", "pinDigest", "v4.1.0", "v4.1.0", { currentDigest: "a".repeat(40), newDigest: "b".repeat(40) }),
      action("actions/cache", "minor", "v4.0.0", "v4.1.0"),
    ],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: ACTIONS_GROUP, size: 2 }] },
  { name: "digest of a 0.x action (github-actions) stays in the action group",
    upgrades: [action("example/tool", "digest", "v0.2.0", "v0.2.0", { currentDigest: "a".repeat(40), newDigest: "b".repeat(40) })],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "lockFileMaintenance",
    upgrades: [{ manager: "npm", datasource: "npm", versioning: "npm", depName: "lockFileMaintenance", updateType: "lockFileMaintenance" }],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "major (npm)", upgrades: [npm("lodash", "major", "4.1.0", "5.0.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "major (github-actions)", upgrades: [action("actions/checkout", "major", "v4.1.0", "v5.0.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "0.x -> 1.0 is a major", upgrades: [npm("tool", "major", "0.9.0", "1.0.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "0.x minor (npm)", upgrades: [npm("tool", "minor", "0.4.0", "0.5.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "0.x minor with range (npm ^0.4.0)", upgrades: [npm("tool", "minor", "^0.4.0", "^0.5.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "0.x patch (npm): ungrouped, routine, no automerge", upgrades: [npm("tool", "patch", "0.4.0", "0.4.1")],
    expect: [{ labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 }] },
  { name: "0.x minor, v-prefixed (github-actions v0.2.0 -> v0.3.0)", upgrades: [action("example/tool", "minor", "v0.2.0", "v0.3.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "0.x patch, v-prefixed (github-actions): ungrouped, no automerge", upgrades: [action("example/tool", "patch", "v0.2.0", "v0.2.1")],
    expect: [{ labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 }] },
  { name: "mixed manager: 0.x minor + stable minor split into two PRs",
    upgrades: [npm("tool", "minor", "0.4.0", "0.5.0"), npm("lodash", "minor", "4.1.0", "4.2.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "mixed manager: 0.x patch + stable patches; only the stable ones group",
    upgrades: [npm("tool", "patch", "0.4.0", "0.4.1"), npm("lodash", "patch", "4.1.0", "4.1.1"), npm("chalk", "patch", "5.1.0", "5.1.1")],
    expect: [
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: NPM_GROUP, size: 2 },
    ] },
  { name: "mixed github-actions: v0.x minor + stable minor split",
    upgrades: [action("example/tool", "minor", "v0.2.0", "v0.3.0"), action("actions/checkout", "minor", "v4.1.0", "v4.2.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  // Groups inherited from earlier presets (config:recommended's group:recommended and
  // group:monorepos, ci-workflows.json) survive a rule that merely skips the preset's own group,
  // so the 0.x and major rules clear them explicitly.
  { name: "inherited go-openapi group: 0.x minor + 0.x patch split, neither automerges",
    upgrades: [gomod("github.com/go-openapi/spec", "minor", "v0.20.0", "v0.21.0"), gomod("github.com/go-openapi/strfmt", "patch", "v0.21.0", "v0.21.1")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
    ] },
  { name: "inherited go-openapi group: two stable updates group under the preset's name and automerge",
    upgrades: [gomod("github.com/go-openapi/spec", "minor", "v1.20.0", "v1.21.0"), gomod("github.com/go-openapi/strfmt", "patch", "v1.21.0", "v1.21.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: GOMOD_GROUP, size: 2 }] },
  { name: "inherited go-openapi group: 0.x patch + stable patch split",
    upgrades: [gomod("github.com/go-openapi/spec", "patch", "v0.20.0", "v0.20.1"), gomod("github.com/go-openapi/strfmt", "patch", "v1.21.0", "v1.21.1")],
    expect: [
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "inherited go-openapi group: major + stable minor split",
    upgrades: [gomod("github.com/go-openapi/spec", "major", "v1.20.0", "v2.0.0"), gomod("github.com/go-openapi/strfmt", "minor", "v1.21.0", "v1.22.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "inherited monorepo group (babel): stable updates group under the preset's name",
    upgrades: [babel("@babel/core", "minor", "7.1.0", "7.2.0"), babel("@babel/preset-env", "patch", "7.1.0", "7.1.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: NPM_GROUP, size: 2 }] },
  { name: "inherited monorepo group (babel): 0.x minor + stable minor split",
    upgrades: [babel("@babel/helper-x", "minor", "0.4.0", "0.5.0"), babel("@babel/core", "minor", "7.1.0", "7.2.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "inherited monorepo group (babel): major + stable minor split",
    upgrades: [babel("@babel/core", "major", "7.1.0", "8.0.0"), babel("@babel/preset-env", "minor", "7.1.0", "7.2.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "inherited monorepo group (babel): two majors stay in one approval PR",
    upgrades: [babel("@babel/core", "major", "7.1.0", "8.0.0"), babel("@babel/preset-env", "major", "7.1.0", "8.0.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: "babel monorepo", size: 2 }] },
  { name: "ci-workflows pin v0.2.0 -> v0.2.1 (ci-workflows.json automerge) does not automerge",
    upgrades: [action("sjors-agentic/ci-workflows", "patch", "v0.2.0", "v0.2.1")],
    expect: [{ labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 }] },
  { name: "ci-workflows pin v0.2.0 -> v0.3.0 needs approval and does not automerge",
    upgrades: [action("sjors-agentic/ci-workflows", "minor", "v0.2.0", "v0.3.0")],
    expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "ci-workflows pin v1.2.0 -> v1.2.1 still automerges",
    upgrades: [action("sjors-agentic/ci-workflows", "patch", "v1.2.0", "v1.2.1")],
    expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "GHSA alert, stable minor (force path): security, own PR, automerges",
    upgrades: [npm("lodash", "minor", "4.1.0", "4.2.0", { isVulnerabilityAlert: false })],
    alert: { firstPatchedVersion: "4.2.0" },
    expect: [{ labels: SECURITY, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "GHSA alert, 0.x patch (force path)",
    upgrades: [npm("tool", "patch", "0.4.0", "0.4.1")],
    alert: { firstPatchedVersion: "0.4.1" },
    expect: [{ labels: SECURITY, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "GHSA alert, major (force path): no dashboard approval",
    upgrades: [npm("lodash", "major", "4.1.0", "5.0.0")],
    alert: { firstPatchedVersion: "5.0.0" },
    expect: [{ labels: SECURITY, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "GHSA alert, 0.x minor (force path): automerges like any security fix",
    upgrades: [npm("tool", "minor", "0.4.0", "0.5.0")],
    alert: { firstPatchedVersion: "0.5.0" },
    expect: [{ labels: SECURITY, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "GHSA alert alongside a stable minor: separate PRs",
    upgrades: [npm("lodash", "minor", "4.1.0", "4.2.0"), npm("chalk", "minor", "5.1.0", "5.2.0")],
    alerts: { lodash: { firstPatchedVersion: "4.2.0" } },
    expect: [
      { labels: SECURITY, automerge: true, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "security:php2shell (docker php 8.2.34 -> 8.2.35): security, no force",
    upgrades: [dep("dockerfile", "docker", "docker", "php", "patch", "8.2.34", "8.2.35")],
    expect: [{ labels: SECURITY, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "php2shell alongside a stable patch in the same manager: separate PRs",
    upgrades: [
      dep("dockerfile", "docker", "docker", "php", "patch", "8.2.34", "8.2.35"),
      dep("dockerfile", "docker", "docker", "node", "patch", "22.1.0", "22.1.1"),
    ],
    expect: [
      { labels: SECURITY, automerge: true, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "replacement", upgrades: [npm("old-pkg", "replacement", "1.0.0", "1.0.0", { newName: "new-pkg" })],
    expect: [{ labels: ["dependencies"], automerge: false, approval: false, group: null, size: 1 }] },
];

// The ci-workflows fast lane: its own branch, at any time, offered at once, whatever the generic
// groups say and whatever a repository sets at the top level. packageRules win over top-level
// settings, so benchhand-next's own schedule and minimumReleaseAge must not hold the pins back.
// `lane` lists, per upgrade, the groupName, schedule and minimumReleaseAge the rules resolved.
const CIWF = "sjors-agentic/ci-workflows";
const CIWF_BRANCH = "renovate/ci-workflows";
const FAST = { groupName: "ci-workflows", schedule: ["at any time"], minimumReleaseAge: null, branchName: CIWF_BRANCH };
const slow = (repo) => ({ groupName: ACTIONS_GROUP, schedule: repo?.schedule ?? ["before 6am on Monday"], minimumReleaseAge: repo?.minimumReleaseAge ?? "3 days", branchName: "renovate/github-actions" });
// benchhand-next's renovate.json on main: top-level settings, and (packageRules L90-95) a rule that
// groups every minor, patch and digest of several managers, github-actions included.
const BENCHHAND_GROUP_RULE = {
  description: "Group minor and patch updates per ecosystem to keep the PR count down.",
  matchUpdateTypes: ["minor", "patch", "digest", "pin", "pinDigest"],
  groupName: "{{manager}} non-major",
  matchManagers: ["pep621", "npm", "gomod", "github-actions", "mise"],
};
const BENCHHAND = { minimumReleaseAge: "7 days", schedule: ["before 6am on monday"] };
// The same rule once it leaves the ci-workflows pins to the fast lane.
const BENCHHAND_FIXED = {
  ...BENCHHAND,
  packageRules: [{ ...BENCHHAND_GROUP_RULE, matchPackageNames: ["!sjors-agentic/ci-workflows"] }],
};
const BENCHHAND_WITH_RULE = { ...BENCHHAND, packageRules: [BENCHHAND_GROUP_RULE] };
const NON_MAJOR = { groupName: "github-actions non-major", schedule: ["before 6am on monday"], minimumReleaseAge: "7 days", branchName: "renovate/github-actions-non-major" };
const sha = (c) => c.repeat(40);
const digestOf = (name) => action(name, "digest", "v1.5.1", "v1.5.1", { currentDigest: sha("a"), newDigest: sha("b") });
const laneCases = [];
for (const [suffix, repo] of [["", undefined], [" (repo sets minimumReleaseAge 7 days and schedule before 6am on monday)", BENCHHAND]]) {
  laneCases.push(
    { name: `ci-workflows minor lands in the ci-workflows branch${suffix}`, repo,
      upgrades: [action(CIWF, "minor", "v1.5.1", "v1.6.0")],
      lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
    { name: `ci-workflows patch lands in the ci-workflows branch${suffix}`, repo,
      upgrades: [action(CIWF, "patch", "v1.5.1", "v1.5.2")],
      lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
    { name: `ci-workflows digest lands in the ci-workflows branch${suffix}`, repo,
      upgrades: [digestOf(CIWF)],
      lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
    { name: `ci-workflows pin lands in the ci-workflows branch${suffix}`, repo,
      upgrades: [action(CIWF, "pin", "v1.5.1", "v1.5.1", { newDigest: sha("b") })],
      lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
    { name: `ci-workflows pinDigest lands in the ci-workflows branch${suffix}`, repo,
      upgrades: [action(CIWF, "pinDigest", "v1.5.1", "v1.5.1", { currentDigest: sha("a"), newDigest: sha("b") })],
      lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
    { name: `ci-workflows minor and patch pins in two files share one PR${suffix}`, repo,
      upgrades: [action(CIWF, "minor", "v1.5.1", "v1.8.0"), action(CIWF, "patch", "v1.5.1", "v1.5.2")],
      lane: [FAST, FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: "ci-workflows", size: 2 }] },
    { name: `ci-workflows major keeps dashboard approval and the major label${suffix}`, repo,
      upgrades: [action(CIWF, "major", "v1.5.1", "v2.0.0")],
      lane: [{ ...FAST, branchName: "renovate/major-ci-workflows" }], expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
    { name: `other github-actions updates still group into github actions${suffix}`, repo,
      upgrades: [action("actions/checkout", "minor", "v4.1.0", "v4.2.0"), action("actions/cache", "patch", "v4.0.0", "v4.0.1"), digestOf("actions/setup-node")],
      lane: [slow(repo), slow(repo), slow(repo)], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: ACTIONS_GROUP, size: 3 }] },
    { name: `ci-workflows pins beside other actions: two PRs, only the fast lane is immediate${suffix}`, repo,
      upgrades: [action("actions/checkout", "minor", "v4.1.0", "v4.2.0"), action(CIWF, "minor", "v1.5.1", "v1.6.0"), action("actions/cache", "patch", "v4.0.0", "v4.0.1")],
      lane: [slow(repo), FAST, slow(repo)],
      expect: [
        { labels: ROUTINE, automerge: true, approval: false, group: ACTIONS_GROUP, size: 2 },
        { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
      ] },
  );
}
// A consumer rule that groups or schedules all of a manager's updates comes after the preset, so it
// takes the ci-workflows pins back. That is expected and documented in the README ("Consumer
// rules"): such a rule must exclude sjors-agentic/ci-workflows.
const consumer = [
  { name: "consumer rule grouping all github-actions (benchhand-next today) defeats the lane: pins join its weekly group", repo: BENCHHAND_WITH_RULE,
    upgrades: [action(CIWF, "minor", "v1.5.1", "v1.6.0")],
    lane: [{ ...NON_MAJOR, schedule: ["at any time"], minimumReleaseAge: null }], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
  { name: "consumer grouping rule that excludes ci-workflows keeps the lane; other actions take the consumer group", repo: BENCHHAND_FIXED,
    upgrades: [action(CIWF, "minor", "v1.5.1", "v1.6.0"), action(CIWF, "patch", "v1.5.1", "v1.5.2"), action("actions/checkout", "minor", "v4.1.0", "v4.2.0")],
    lane: [FAST, FAST, NON_MAJOR],
    expect: [
      { labels: ROUTINE, automerge: true, approval: false, group: "ci-workflows", size: 2 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "consumer grouping rule that excludes ci-workflows: major keeps approval and the major label", repo: BENCHHAND_FIXED,
    upgrades: [action(CIWF, "major", "v1.5.1", "v2.0.0")],
    lane: [{ ...FAST, branchName: "renovate/major-ci-workflows" }], expect: [{ labels: MAJOR, automerge: false, approval: true, group: null, size: 1 }] },
  { name: "consumer grouping rule that excludes ci-workflows: digest stays in the lane", repo: BENCHHAND_FIXED,
    upgrades: [digestOf(CIWF)],
    lane: [FAST], expect: [{ labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 }] },
];
cases.push(...laneCases, ...consumer);

// Same dependency at two current versions (two files pinned differently) shares a branch unless the
// branch topics differ. Each pair below must split into the expected PRs.
const pairs = [
  { name: "same dependency, two files: 0.x minor (v0.1.0 -> v0.2.1) + 0.x patch (v0.2.0 -> v0.2.1)",
    upgrades: [action("sjors-agentic/ci-workflows", "minor", "v0.1.0", "v0.2.1"), action("sjors-agentic/ci-workflows", "patch", "v0.2.0", "v0.2.1")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
    ] },
  { name: "same dependency, two files: 0.x minor + 0.x patch (npm)",
    upgrades: [npm("tool", "minor", "0.1.0", "0.2.1"), npm("tool", "patch", "0.2.0", "0.2.1")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: false, approval: false, group: null, size: 1 },
    ] },
  { name: "same dependency, two files: major (v1.5.0 -> v2.0.0) + stable minor (v2.0.0 -> v2.1.0)",
    upgrades: [action("example/tool", "major", "v1.5.0", "v2.0.0"), action("example/tool", "minor", "v2.0.0", "v2.1.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "same dependency, two files: 0.x -> 1.0 major + stable minor to 1.1",
    upgrades: [npm("tool", "major", "0.9.0", "1.0.0"), npm("tool", "minor", "1.0.0", "1.1.0")],
    expect: [
      { labels: MAJOR, automerge: false, approval: true, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "same dependency, two files: GHSA fix + routine minor of one major",
    upgrades: [npm("lodash", "minor", "4.1.0", "4.2.0"), npm("lodash", "minor", "4.5.0", "4.6.0")],
    alerts: { lodash: { firstPatchedVersion: "4.2.0" } },
    expect: [
      { labels: SECURITY, automerge: true, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
  { name: "same dependency, two files: php2shell fix + routine php patch",
    upgrades: [
      dep("dockerfile", "docker", "docker", "php", "patch", "8.2.34", "8.2.35"),
      dep("dockerfile", "docker", "docker", "php", "patch", "8.2.40", "8.2.41"),
    ],
    expect: [
      { labels: SECURITY, automerge: true, approval: false, group: null, size: 1 },
      { labels: ROUTINE, automerge: true, approval: false, group: null, size: 1 },
    ] },
];

const show = (g) =>
  typeof g === "string"
    ? g
    : g.map((b) => `${b.labels.join("+")} merge=${b.automerge} approve=${b.approval} group=${b.group ?? "-"} n=${b.size}${b.branch ? ` branch=${b.branch}` : ""}`).join(" | ");
const noBranch = (g) => (typeof g === "string" ? g : g.map(({ branch: _branch, ...rest }) => rest));
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);

const laneOf = ({ groupName, schedule, minimumReleaseAge, branchName }) => ({ groupName, schedule, minimumReleaseAge: minimumReleaseAge ?? null, branchName });
let laneUpgrades = [];
let failed = 0;
const evaluated = []; // every upgrade of every case, for the invariant below
const all = [...cases, ...pairs];
for (const c of all) {
  let got;
  try {
    const upgrades = [];
    laneUpgrades = upgrades;
    for (const u of c.upgrades) {
      const alert = c.alert ?? c.alerts?.[u.depName];
      upgrades.push(await evaluate(u, alert, c.repo, c.base));
    }
    evaluated.push(...upgrades.map((u) => ({ caseName: c.name, u })));
    got = branches(upgrades);
  } catch (err) {
    got = `error: ${err.stack ?? err}`;
  }
  let lane = "";
  if (c.lane && got.length !== undefined && typeof got !== "string") {
    const seen = c.upgrades.map((_, i) => laneOf(laneUpgrades[i]));
    if (!eq(seen, c.lane)) lane = `lane ${JSON.stringify(seen)} expected ${JSON.stringify(c.lane)}`;
  }
  for (const [key, want] of Object.entries(c.fields ?? {})) {
    for (const u of laneUpgrades) {
      // addLabels accumulates over the two applyPackageRules passes; Renovate dedupes it on the PR.
      const got = Array.isArray(want) ? [...new Set(u[key])] : u[key];
      if (!eq(got, want)) lane ||= `${key} ${JSON.stringify(got)} expected ${JSON.stringify(want)}`;
    }
  }
  const ok = eq(noBranch(got), c.expect) && !lane;
  if (!ok) failed++;
  console.log(`${ok ? "ok  " : "FAIL"} ${c.name}\n       ${show(got)}`);
  if (!ok) console.log(`       expected: ${show(c.expect)}${lane ? `\n       ${lane}` : ""}`);
}

// Invariant: pool every upgrade of every case and group by the final branchName Renovate computed.
// A branch must never mix deps:routine with major or security, whatever the version pairs. Each
// upgrade is judged by its own labels, not the union Renovate puts on the PR. Upgrades of one
// dependency from different cases may meet here, which is exactly the two-files situation.
const byBranch = new Map();
for (const e of evaluated) byBranch.set(e.u.branchName, [...(byBranch.get(e.u.branchName) ?? []), e]);
let collisions = 0;
for (const [branch, members] of byBranch) {
  const kinds = new Set(members.map(({ u }) => ((u.labels ?? []).includes("deps:routine") ? "routine" : (u.labels ?? []).includes("security") ? "security" : (u.labels ?? []).includes("major") ? "major" : "other")));
  const mixed = kinds.has("routine") && (kinds.has("major") || kinds.has("security"));
  if (mixed) {
    collisions++;
    console.log(`FAIL branch ${branch} mixes ${[...kinds].join("+")}: ${members.map((m) => m.caseName).join("; ")}`);
  }
}
// Invariant: a security PR never waits for minimumReleaseAge, on the alert path and on php2shell.
const waiting = evaluated.filter(({ u }) => (u.labels ?? []).includes("security") && u.minimumReleaseAge != null);
for (const { caseName, u } of waiting) {
  failed++;
  console.log(`FAIL security upgrade ${u.depName} has minimumReleaseAge ${JSON.stringify(u.minimumReleaseAge)}: ${caseName}`);
}
if (!waiting.length) console.log("ok   invariant: every security upgrade has minimumReleaseAge null");

// Negative cases: input the checker cannot evaluate faithfully must exit non-zero with a message,
// never pass. Only in the default run; each case re-runs this script on a temporary preset file.
if (process.argv.length === 2) {
  const tmp = mkdtempSync(path.join(os.tmpdir(), "renovate-check-"));
  const negatives = [
    { name: "pinned extends (#ref) is rejected", preset: { extends: ["github>sjors-agentic/ci-workflows//renovate/default#v1.7.0"] }, message: "pinned presets are not supported" },
    { name: "pinned extends of another repository is rejected", preset: { extends: ["github>example/other//preset#v1"] }, message: "pinned presets are not supported" },
    { name: "ignorePresets is rejected", preset: { extends: ["github>sjors-agentic/ci-workflows//renovate/default"], ignorePresets: ["security:php2shell"] }, message: "ignorePresets is not supported" },
  ];
  try {
    for (const n of negatives) {
      const file = path.join(tmp, "preset.json");
      writeFileSync(file, JSON.stringify(n.preset));
      const r = spawnSync(process.execPath, [fileURLToPath(import.meta.url), file], { encoding: "utf8", env: process.env });
      const ok = r.status !== 0 && r.status !== null && r.stderr.includes(n.message);
      if (!ok) failed++;
      console.log(`${ok ? "ok  " : "FAIL"} ${n.name}\n       exit ${r.status}${ok ? "" : `, stderr: ${r.stderr.trim()}`}`);
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
}

if (collisions) failed += collisions;
else console.log(`\nok   invariant: ${byBranch.size} branches over ${evaluated.length} upgrades, none mixes deps:routine with major or security`);

console.log(`\nrenovate ${version}: ${failed ? "FAILED" : "all"} ${all.length} cases, ${failed} failures (${collisions} branch collisions)`);
process.exit(failed ? 1 : 0);
