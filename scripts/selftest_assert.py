"""Self-test assertions: `python3 scripts/selftest_assert.py <group>` with NEEDS=toJSON(needs).

Each expectation names a case job in one of the self-test workflows (self-test.yml or a self-test-<area>.yml shard) and the outputs it must produce. A case job
that did not succeed fails its group, except a case listed in `optional` for that event.
"""

from __future__ import annotations

import json
import os
import sys

ID = {
    "rust": "RUSTSEC-2021-0003",
    "jinja2": "CVE-2019-10906",
    "requests": "CVE-2018-18074",
    "lodash": "GHSA-35jh-r3h4-6jhm",
    "go": "GO-2021-0113",
    "rack": "CVE-2022-30123",
}


# Every auditor supply-chain reports, in its results output (ciwf.supply_plan.AUDITORS).
SUPPLY_AUDITORS = ("osv-scanner", "dependency-review", "cargo-deny", "pip-audit", "govulncheck", "bundler-audit", "zizmor")


def supply(verdict: str, languages: list[str], **auditors) -> dict:
    """auditors: name -> ("ran", id or 0) | ("skipped",) | ("error",) | ("ran", "targets=2")."""
    return {"verdict": verdict, "languages": languages, "auditors": auditors}


def tc(verdict: str, checks: dict[str, str] | None = None, **langs: str) -> dict:
    return {"verdict": verdict, "langs": langs, "checks": checks or {}}


TOOL_PARTS = ("shell", "spell", "docker", "patterns", "imports", "markdown", "links")
BAD_YML = "fixtures/config/bad-yml/.github/workflows/x.yml"
BAD_YAML = "fixtures/config/bad-yaml/.github/workflows/x.yaml"
CONFIG_OK = {"yamllint": "pass", "schemastore": "pass", "taplo": "pass", "cargo-target-dir": "pass"}

# setup-ci legs: the cache families each language set must restore (actions/setup-ci).
SETUP_FAMILIES = {
    "rust": {"rust"},
    "python": {"uv"},
    "npm": {"npm"},
    "pnpm": {"pnpm"},
    "bun": {"bun"},
    "go": {"go-mod", "go-build"},
    "everything": {"uv", "npm", "go-mod", "go-build", "rust"},
}
SETUP_TOOLS = {"rust": {"rust"}, "python": {"uv", "python"}, "npm": {"node"}, "pnpm": {"node"}, "bun": {"bun"}, "go": {"go"}}
SETUP_TOOLS["everything"] = {"uv", "python", "node", "go", "rust"}
SETUP_FAMILIES["python-macos"], SETUP_TOOLS["python-macos"] = SETUP_FAMILIES["python"], SETUP_TOOLS["python"]
SETUP_FAMILIES["npm-windows"], SETUP_TOOLS["npm-windows"] = SETUP_FAMILIES["npm"], SETUP_TOOLS["npm"]


EXPECT: dict[str, dict[str, dict]] = {
    "supply": {
        "supply-rust-vulnerable": supply(
            "fail", ["rust"], **{"osv-scanner": ("ran", ID["rust"]), "cargo-deny": ("ran", ID["rust"])}
        ),
        "supply-rust-clean": supply("pass", ["rust"], **{"osv-scanner": ("ran", 0), "cargo-deny": ("ran", 0)}),
        "supply-python-vulnerable": supply(
            "fail", ["python"], **{"osv-scanner": ("ran", ID["requests"]), "pip-audit": ("ran", ID["jinja2"])}
        ),
        # The nested providers/app project depends on contracts/, a local path package that pip-audit skips.
        "supply-python-clean": supply("pass", ["python"], **{"osv-scanner": ("ran", 0), "pip-audit": ("ran", "targets=3")}),
        "supply-ts-vulnerable": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-ts-clean": supply("pass", ["js"], **{"osv-scanner": ("ran", 0)}),
        "supply-go-vulnerable": supply("fail", ["go"], **{"osv-scanner": ("ran", ID["go"]), "govulncheck": ("ran", ID["go"])}),
        "supply-go-clean": supply("pass", ["go"], **{"osv-scanner": ("ran", 0), "govulncheck": ("ran", 0)}),
        "supply-ruby-vulnerable": supply(
            "fail", ["ruby"], **{"osv-scanner": ("ran", ID["rack"]), "bundler-audit": ("ran", ID["rack"])}
        ),
        "supply-waiver-expired": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-waiver-scoped": supply("fail", ["js"], **{"osv-scanner": ("ran", ID["lodash"])}),
        "supply-mixed-rust": supply("pass", ["rust"], **{"cargo-deny": ("ran", "targets=2")}),
        "supply-forced-empty": supply("error", ["go"], govulncheck=("error",)),
        "supply-actions-vulnerable": supply("fail", ["actions"], zizmor=("ran", "zizmor/dangerous-triggers")),
        "supply-actions-clean": supply("pass", ["actions"], zizmor=("ran", 0)),
        "supply-actions-online-vulnerable": supply("fail", ["actions"], zizmor=("ran", "zizmor/dangerous-triggers")),
        "supply-actions-online-clean": supply("pass", ["actions"], zizmor=("ran", 0)),
        "supply-exclude": supply("fail", [], **{"osv-scanner": ("ran", ID["rust"]), "cargo-deny": ("skipped",)}),
    },
    "dep-review": {"supply-dep-review": {"dependency_review_ran": True}},
    "merge-group": {"supply-merge-group-live": {"merge_group_planned": True}},
    "security": {
        "security-vulnerable": {"verdict": "fail", "fire": ["actionlint", "pins", "trivy", "checkov"]},
        "security-clean": {"verdict": "pass", "clean": ["actionlint", "pins", "trivy", "checkov"]},
        # Every switch off on the vulnerable fixture: nothing runs, so nothing fails.
        "security-switches-off": {"verdict": "empty", "off": ["actionlint", "pins", "trivy", "checkov"]},
    },
    # A report-only check that ran makes the verdict pass, never fail.
    "scorecard": {"security-scorecard": {"verdict": "pass"}},
    "secrets": {
        "secrets": {"verdict": "fail", "min_findings": 1},
        "secrets-clean": {"verdict": "pass", "findings": "0"},
    },
    # One job, three parts: each part's fault reaches its own verdict, and the clean run passes every part.
    # package-contents: (package, ecosystem, denied paths) per listed package, in order; file counts vary with cargo.
    "static-checks": {
        "static-checks-faults": {
            "supply-chain-verdict": "fail",
            "security-verdict": "fail",
            "secrets-scan-verdict": "fail",
            "package-contents-verdict": "warn",
            "package-contents-denied": "3",
            "package-contents": [
                ("ciwf-pcfix-include", "cargo", []),
                ("ciwf-pcfix-leak", "cargo", [".github/CODEOWNERS", ".pi/settings.json"]),
                ("ciwf-pcfix-npm-leak", "npm", [".claude/settings.json"]),
            ],
        },
        "static-checks-clean": {
            "supply-chain-verdict": "pass",
            "security-verdict": "pass",
            "secrets-scan-verdict": "pass",
            "package-contents-verdict": "pass",
            "package-contents-denied": "0",
            "package-contents": [
                ("ciwf-pcfix-include", "cargo", []),
                ("ciwf-pcfix-npm-files", "npm", []),
                ("ciwf-pcfix-npm-allow", "npm", []),
                ("ciwf-pcfix (sdist)", "python", []),
                ("ciwf-pcfix (wheel)", "python", []),
            ],
        },
        # Enforced: the called job fails, the faulted part says why, and every later part still ran and passed.
        # No package-contents input: the shipped default is off, so the part has no verdict.
        "static-checks-enforced-supply-chain": {
            "result": "failure",
            "package-contents-verdict": "",
            "supply-chain-verdict": "fail",
            "security-verdict": "pass",
            "secrets-scan-verdict": "pass",
        },
        "static-checks-enforced-security": {
            "result": "failure",
            "supply-chain-verdict": "pass",
            "security-verdict": "fail",
            "secrets-scan-verdict": "pass",
        },
        "static-checks-enforced-secrets": {
            "result": "failure",
            "supply-chain-verdict": "pass",
            "security-verdict": "pass",
            "secrets-scan-verdict": "fail",
        },
        # Block mode: the job fails and names every denied path. Only an sdist's root .gitignore is exempt.
        "static-checks-enforced-package-contents": {
            "result": "failure",
            "supply-chain-verdict": "",
            "package-contents-verdict": "fail",
            "package-contents-denied": "5",
            "package-contents": [
                ("ciwf-pcfix-leak", "cargo", [".github/CODEOWNERS", ".pi/settings.json"]),
                ("ciwf-pcfix-npm-leak", "npm", [".claude/settings.json"]),
                ("ciwf-pcfix-nested (sdist)", "python", ["src/ciwf_pcfix_nested/.gitignore"]),
                ("ciwf-pcfix-nested (wheel)", "python", ["ciwf_pcfix_nested/.gitignore"]),
            ],
        },
        # Setup failed before the ci-workflows checkout: the job fails and no part ran, so none has a verdict.
        "static-checks-setup-failure": {
            "result": "failure",
            "supply-chain-verdict": "",
            "security-verdict": "",
            "secrets-scan-verdict": "",
        },
    },
    # lint.yml's hygiene steps on fixtures/hygiene/bad's Python project: `found` checks ran with findings.
    "lint-hygiene": {
        "lint-hygiene-warn": {"hygiene-verdict": "pass", "hygiene": {"vulture": "found", "complexity": "found"}},
        "lint-hygiene-enforce": {"hygiene-verdict": "fail", "hygiene": {"complexity": "found"}},
        # hygiene-exclude-paths covers the file that holds the planted function: the same check passes.
        # The check still ran, on the source that is not excluded, and found nothing.
        "lint-hygiene-exclude": {"hygiene-verdict": "pass", "hygiene": {}, "hygiene_clean": ["complexity"]},
    },
    "lint": {
        "lint-rust-bad": {"verdict": "fail", "failed": "cargo-fmt"},
        "lint-rust-clean": {"verdict": "pass"},
        "lint-python-bad": {"verdict": "fail", "failed": "ruff-check"},
        "lint-python-clean": {"verdict": "pass"},
        "lint-ts-bad": {"verdict": "fail", "failed": ["biome", "tsc"]},
        "lint-ts-clean": {"verdict": "pass"},
        "lint-go-bad": {"verdict": "fail", "failed": "go-vet"},
        "lint-go-clean": {"verdict": "pass"},
        # task-required: a listed task runs alone; an unlistable Taskfile is an error that runs nothing
        # else; without it the same Taskfile falls back to the built-in ruff.
        "task-required-ok": {"verdict": "pass", "checks": {"task lint": "pass"}, "absent": ["ruff-check"]},
        "task-required-fault": {
            "verdict": "error",
            "checks": {"task-required": "error"},
            "absent": ["task lint", "ruff-check"],
        },
        "task-fallback-default": {"verdict": "pass", "checks": {"ruff-check": "pass"}, "absent": ["task lint", "task-required"]},
    },
    # results.<part> for each tool part (shell, spell, ...): the status of every part.
    "parts": {
        "parts-ok": {"verdict": "pass", "parts": dict.fromkeys([p for p in TOOL_PARTS if p != "docker"], "pass")},
        "parts-bad": {"verdict": "fail", "parts": dict.fromkeys(TOOL_PARTS, "fail")},
    },
    # results.typecheck: languages -> status, and named checks -> status.
    "typecheck": {
        "tc-ts-ok": tc("pass", ts="pass"),
        "tc-ts-bad": tc("fail", ts="fail", checks={"tsc": "fail"}),
        "tc-py-pyright-ok": tc("pass", python="pass", checks={"pyright": "pass"}),
        "tc-py-pyright-bad": tc("fail", python="fail", checks={"pyright": "fail"}),
        "tc-py-mypy-ok": tc("pass", python="pass", checks={"mypy": "pass"}),
        "tc-py-mypy-bad": tc("fail", python="fail", checks={"mypy": "fail"}),
        "tc-rust-ok": tc("pass", rust="pass", checks={"cargo-check": "pass"}),
        "tc-rust-bad": tc("fail", rust="fail", checks={"cargo-check": "fail"}),
        "tc-rust-covered": tc("pass", rust="covered"),
        # The guard error replaces clippy and cargo check: no Rust check may appear in the results.
        # No repository command runs: not the prek hook, not the task, not clippy.
        # `hygiene: shear` is set too: the guard keeps the hygiene step from running repository code as well.
        "tc-rust-guard": {
            **tc("error"),
            "lint": {"cargo-target-dir": "error"},
            "absent": ["prek", "task lint", "clippy"],
            "hygiene-skipped": True,
        },
        "tc-typecheck-job": {
            **tc("fail", ts="fail", rust="covered", checks={"tsc": "fail"}),
            "lint": {"biome": "fail", "clippy": "pass"},
            "absent": ["cargo-check"],
        },
        "tc-go-ok": tc("pass", go="pass", checks={"go-build": "pass", "go-vet": "pass"}),
        "tc-go-bad": tc("fail", go="fail", checks={"go-build": "pass", "go-vet": "fail"}),
    },
    # config: sub-check -> status, or (status, the files that must fail).
    "config": {
        "cfg-lint-ok": {"verdict": "pass", "config": CONFIG_OK},
        "cfg-lint-bad-yml": {"verdict": "fail", "config": {"schemastore": ("fail", [BAD_YML])}},
        "cfg-lint-bad-yaml": {"verdict": "fail", "config": {"schemastore": ("fail", [BAD_YAML])}},
        "config-direct": {
            "direct": {
                "ok": {"verdict": "pass", "config": CONFIG_OK},
                "bad-yml": {"verdict": "fail", "config": {"schemastore": ("fail", [BAD_YML])}},
                "bad-yaml": {"verdict": "fail", "config": {"schemastore": ("fail", [BAD_YAML])}},
                "bad-other": {
                    "verdict": "fail",
                    "config": {
                        "yamllint": ("fail", ["fixtures/config/bad-other/dup.yml"]),
                        "schemastore": (
                            "fail",
                            [
                                "fixtures/config/bad-other/Cargo.toml",
                                "fixtures/config/bad-other/multi/two.yml",
                                "fixtures/config/bad-other/pyproject.toml",
                            ],
                        ),
                        "taplo": ("fail", ["fixtures/config/bad-other/mise.toml"]),
                        "cargo-target-dir": ("fail", ["fixtures/config/bad-other/.github/workflows/target.yml"]),
                    },
                },
            }
        },
    },
    "pr-title": {"pr-title-accepted": {"verdict": "pass"}, "pr-title-rejected": {"verdict": "fail"}},
    "docs": {"docs": {"published": ""}},
    # homebrew-tap-test.yml has no outputs: the case passes when every brew step passed on Homebrew for Linux.
    "homebrew": {"homebrew-tap-test-linux": {}},
    # cache-*-cold and cache-*-warm run the same call twice; warm needs cold. Only the schedule
    # saves here (self-test has no push, and a hosted merge group restores only), so a hit is
    # required on the schedule only.
    "cache": {
        "cache-off": {"verdict": "pass", "cache": {"enabled": False, "on": []}},
        "cache-lint-cold": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "js", "go", "rust"]}},
        "cache-lint-warm": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "js", "go", "rust"], "warm": True}},
        "cache-supply-cold": {"verdict": "pass", "cache": {"enabled": True, "on": ["uv", "go", "cargo", "cargo-deny-db"]}},
        "cache-supply-warm": {
            "verdict": "pass",
            "cache": {"enabled": True, "on": ["uv", "go", "cargo", "cargo-deny-db"], "warm": True},
        },
    },
    # warm-cache.yml on the schedule: the second probe finds the marker the mark call saved.
    "warm-cache": {
        "warm-probe": {"key": "^ciwf-warm-v1-"},
        "warm-mark": {},
        "warm-probe-again": {"cold": "false", "key": "^ciwf-warm-v1-"},
    },
    "smoke": {
        "release-please-github-token": {"committer-name": "", "committer-email": ""},
        "release-please-app": {
            "committer-name": "github-actions[bot]",
            "committer-email": "41898282+github-actions[bot]@users.noreply.github.com",
        },
        "smoke-pages-deploy": {},
    },
}


def check_supply(out: dict, exp: dict) -> list[str]:
    errs = []
    results = json.loads(out.get("results") or "{}")
    if out.get("verdict") != exp["verdict"]:
        errs.append(f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}")
    if json.loads(out.get("languages") or "null") != exp["languages"]:
        errs.append(f"languages {out.get('languages')}, expected {json.dumps(exp['languages'])}")
    for name, want in exp["auditors"].items():
        r = results.get(name, {})
        if r.get("status") != want[0]:
            errs.append(f"{name}: status {r.get('status')!r}, expected {want[0]!r} ({r.get('reason', '')})")
            continue
        if len(want) < 2:
            continue
        if want[1] == 0 and r.get("count") != 0:
            errs.append(f"{name}: {r.get('count')} finding(s) {r.get('ids')}, expected none")
        elif isinstance(want[1], str) and want[1].startswith("targets="):
            if r.get("targets") != int(want[1].split("=")[1]):
                errs.append(f"{name}: {r.get('targets')} targets, expected {want[1]}")
        elif isinstance(want[1], str) and want[1] not in r.get("ids", []):
            errs.append(f"{name}: {want[1]} not in {r.get('ids')}")
    return errs


def check_merge_group(out: dict) -> list[str]:
    # The live merge queue run: the base commit was found, and nothing errored.
    errs = []
    if out.get("mode-reason") == "merge_group base commit not found":
        errs.append("merge_group.base_sha was not in the checkout")
    results = json.loads(out.get("results") or "{}")
    mode, verdict = out.get("mode"), out.get("verdict")
    if mode == "no-op":
        if verdict != "skipped":
            errs.append(f"no-op run has verdict {verdict!r}, expected 'skipped'")
        if sorted(results) != sorted(SUPPLY_AUDITORS):
            errs.append(f"no-op results cover {sorted(results)}, expected every auditor")
        ran = [n for n, r in results.items() if r.get("status") != "skipped"]
        if ran:
            errs.append(f"no-op run did not skip {ran}")
    elif mode in ("diff", "full"):
        # The fixture is the clean Rust twin, and every audited file under it is a Cargo file. A
        # diff therefore changed Cargo.toml or Cargo.lock, and a full scan changed a workflow:
        # both run osv-scanner and cargo-deny, and both pass.
        if verdict != "pass":
            errs.append(f"{mode} run on the clean fixture has verdict {verdict!r}, expected 'pass'")
        for name in ("osv-scanner", "cargo-deny"):
            if results.get(name, {}).get("status") != "ran":
                errs.append(f"{name} status {results.get(name, {}).get('status')!r}, expected 'ran'")
    else:
        errs.append(f"mode {mode!r}, expected diff, full or no-op")
    return errs


# Keyed on the UTC day: a warm run just after midnight restores yesterday's entry.
DAILY = ("cargo-deny-db", "ruby-advisory-db")


def check_cache(out: dict, exp: dict, event: str) -> list[str]:
    """exp: enabled, the caches that must be on, and warm (a second run that must hit)."""
    try:
        c = json.loads(out.get("cache") or "")
    except json.JSONDecodeError:
        return [f"cache output {out.get('cache')!r} is not JSON"]
    trusted = event == "schedule"  # hosted runners: a merge group restores only (docs/caching.md)
    errs = []
    if c.get("enabled") is not exp["enabled"]:
        errs.append(f"cache enabled {c.get('enabled')!r}, expected {exp['enabled']}")
    if c.get("save") is not (trusted and exp["enabled"]):
        errs.append(f"cache save {c.get('save')!r} on {event}, expected {trusted and exp['enabled']}")
    caches = c.get("caches", {})
    for name, status in caches.items():
        want = {"hit", "partial"} if name in DAILY else {"hit"}
        if name not in exp["on"]:
            if exp["enabled"] is False and status != "off":
                errs.append(f"cache {name}: {status}, expected off")
        elif status == "off":
            errs.append(f"cache {name}: off, expected a restore")
        elif exp.get("warm") and trusted and status not in want:
            errs.append(f"cache {name}: {status} on the second {event} run, expected {' or '.join(sorted(want))}")
    errs += [f"cache {name}: missing from the report" for name in exp["on"] if name not in caches]
    return errs


def check_config(verdict: str, results: dict, exp: dict) -> list[str]:
    errs = [] if verdict == exp["verdict"] else [f"verdict {verdict!r}, expected {exp['verdict']!r}"]
    for name, want in exp["config"].items():
        status, files = want if isinstance(want, tuple) else (want, None)
        r = results.get(name, {})
        if r.get("status") != status:
            errs.append(f"config {name}: status {r.get('status')!r}, expected {status!r}")
        if files is not None and r.get("failed") != files:
            errs.append(f"config {name}: failed {r.get('failed')}, expected {files}")
    return errs


def check_parts(out: dict, exp: dict) -> list[str]:
    errs = [] if out.get("verdict") == exp["verdict"] else [f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}"]
    results = json.loads(out.get("results") or "{}")
    got = {name: results.get(name, {}).get("status") for name in exp["parts"]}
    errs += [f"{name}: status {got[name]!r}, expected {want!r}" for name, want in exp["parts"].items() if got[name] != want]
    return errs


def check_typecheck(out: dict, exp: dict) -> list[str]:
    errs = [] if out.get("verdict") == exp["verdict"] else [f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}"]
    results = json.loads(out.get("results") or "{}")
    errs += [
        f"lint check {k}: {results.get(k, {}).get('status')!r}, expected {v!r}"
        for k, v in exp.get("lint", {}).items()
        if results.get(k, {}).get("status") != v
    ]
    tc_checks = {k for lang in results.get("typecheck", {}).get("languages", {}).values() for k in lang.get("checks", {})}
    errs += [f"check {k} ran, expected it not to" for k in exp.get("absent", []) if k in results or k in tc_checks]
    part = results.get("typecheck", {})
    langs = part.get("languages", {})
    got = {k: v.get("status") for k, v in langs.items()}
    if got != exp["langs"]:
        errs.append(f"typecheck languages {got}, expected {exp['langs']}")
    checks = {k: v.get("status") for lang in langs.values() for k, v in lang.get("checks", {}).items()}
    errs += [f"check {k}: {checks.get(k)!r}, expected {v!r}" for k, v in exp["checks"].items() if checks.get(k) != v]
    if exp.get("hygiene-skipped") and (out.get("hygiene-verdict") or out.get("hygiene-results")):
        errs.append(f"hygiene ran (verdict {out.get('hygiene-verdict')!r}), expected the Cargo target guard to skip it")
    return errs


# typecheck-direct: (case, root, languages to run, typecheck-required, part status, languages, checks)
TYPECHECK_DIRECT = [
    ("ts-solution", "fixtures/typecheck/ts-solution", ["ts"], False, "pass", {"ts": "pass"}, {"tsc": "pass"}),
    ("ts-vacuous", "fixtures/typecheck/ts-vacuous", ["ts"], False, "fail", {"ts": "fail"}, {"typecheck-script": "fail"}),
    ("ts-vacuous-p", "fixtures/typecheck/ts-vacuous-p", ["ts"], False, "fail", {"ts": "fail"}, {"typecheck-script": "fail"}),
    ("py-unconfigured", "fixtures/typecheck/python/unconfigured", ["python"], False, "not-run", {"python": "not-run"}, {}),
    ("py-required", "fixtures/typecheck/python/unconfigured", ["python"], True, "fail", {"python": "fail"}, {}),
    (
        "rust-target-outside",
        "fixtures/setup/target-outside",
        ["rust"],
        False,
        "fail",
        {"rust": "fail"},
        {"cargo-target-dir": "fail"},
    ),
    ("shell", "fixtures/typecheck/shell/bad", ["shell"], False, "fail", {"shell": "fail"}, {"sh -n": "fail", "bash -n": None}),
    ("shell-ok", "fixtures/typecheck/shell/ok", ["shell"], False, "pass", {"shell": "pass"}, {"bash -n": "pass"}),
]


def check_typecheck_direct() -> int:
    """Runs ciwf.typecheck per case, as lint.yml's typecheck steps do, and compares the part result."""
    import subprocess
    import tempfile

    failures = 0
    env_base = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.abspath(__file__)))}
    for case, root, langs, required, status, want_langs, want_checks in TYPECHECK_DIRECT:
        with tempfile.TemporaryDirectory() as tmp:
            store, out = os.path.join(tmp, "tc.json"), os.path.join(tmp, "out")
            env = {**env_base, "CIWF_ROOT": root, "CIWF_TYPECHECK_FILE": store, "GITHUB_OUTPUT": out}
            env["CIWF_TYPECHECK_REQUIRED"] = str(required).lower()
            for lang in [*langs, "merge"]:
                subprocess.run([sys.executable, "-P", "-m", "ciwf.typecheck", lang], env=env, check=True)
            with open(out, encoding="utf-8") as f:
                part = json.loads(next(ln for ln in f if ln.startswith("typecheck="))[10:])
        got_langs = {k: v["status"] for k, v in part["languages"].items()}
        checks = {k: v["status"] for lang in part["languages"].values() for k, v in lang.get("checks", {}).items()}
        errs = [] if part["status"] == status else [f"status {part['status']!r}, expected {status!r}"]
        errs += [] if got_langs == want_langs else [f"languages {got_langs}, expected {want_langs}"]
        errs += [f"check {k}: {checks.get(k)!r}, expected {v!r}" for k, v in want_checks.items() if checks.get(k) != v]
        for e in errs:
            print(f"::error title=typecheck-direct {case}::{e}")
        print(f"{'FAIL' if errs else 'ok  '} {case}: {json.dumps(part)[:300]}")
        failures += bool(errs)
    return 1 if failures else 0


def key_version(family: str) -> str:
    """The key version setup_ci writes for a family; read from it so the two never disagree."""
    from ciwf.setup_ci import GO_BUILD_KEY_VERSION, KEY_VERSION  # the setup-ci legs check out scripts/ciwf

    return GO_BUILD_KEY_VERSION if family == "go-build" else KEY_VERSION


def check_setup() -> list[str]:
    """One setup-ci leg, inside its own job: CASE, EXPECT, OUTCOME and OUT (the step outputs)."""
    case, outcome = os.environ["CASE"], os.environ["OUTCOME"]
    if os.environ["EXPECT"] == "fail":
        return [] if outcome == "failure" else [f"setup-ci {case}: outcome {outcome}, expected failure"]
    if outcome != "success":
        return [f"setup-ci {case}: outcome {outcome}"]
    out = json.loads(os.environ["OUT"])
    errs = []
    want_save = os.environ.get("EVENT") == "schedule"  # self-test has no push trigger; hosted merge_group skips (T4)
    for key, want in (("pool", "false"), ("pool-class", "none"), ("may-save", str(want_save).lower())):
        if out.get(key) != want:
            errs.append(f"{key} {out.get(key)!r}, expected {want!r}")
    report = json.loads(out.get("cache-report") or "{}")
    on = {name for name, r in report.get("caches", {}).items() if r["hit"] != "off"}
    if on != SETUP_FAMILIES[case] | {"mise"}:
        errs.append(f"caches on {sorted(on)}, expected {sorted(SETUP_FAMILIES[case] | {'mise'})}")
    for name in SETUP_FAMILIES[case] - {"rust"}:
        key = report["caches"].get(name, {}).get("key", "")
        version = key_version(name)
        prefix = f"{version}-{name}-{os.environ.get('RUNNER_OS', 'Linux')}-{os.environ.get('RUNNER_ARCH', 'X64')}-"
        if not key.startswith(prefix):
            errs.append(f"{name} key {key!r} does not follow {version}-<family>-<os>-<arch>-...")
    if not want_save and any(r.get("saved") for r in report.get("caches", {}).values()):
        errs.append(f"a {os.environ.get('EVENT')} run saved a cache: {report}")
    tools = set(json.loads(out.get("tools") or "{}"))
    if not SETUP_TOOLS[case] <= tools:
        errs.append(f"tools {sorted(tools)}, expected at least {sorted(SETUP_TOOLS[case])}")
    print(f"setup-ci {case}: {json.dumps(report)}")
    return errs


def check(group: str, job: str, out: dict, exp: dict) -> list[str]:
    if "any" in exp:  # alternatives: the first that matches wins
        tries = [check(group, job, out, alt) for alt in exp["any"]]
        return [] if any(not t for t in tries) else [e for t in tries for e in t]
    if group == "typecheck":
        return check_typecheck(out, exp)
    if group == "parts":
        return check_parts(out, exp)
    if group == "config":
        if "direct" in exp:
            errs = []
            for step, e in exp["direct"].items():
                o = json.loads(out.get(step) or "{}")
                errs += [f"{step}: {x}" for x in check_config(o.get("verdict", ""), json.loads(o.get("results") or "{}"), e)]
            return errs
        results = json.loads(out.get("results") or "{}").get("config", {}).get("checks", {})
        return check_config(out.get("verdict", ""), results, exp)
    if group == "cache":
        print(f"{job}: cache {out.get('cache')}")
        errs = check_cache(out, exp["cache"], os.environ.get("EVENT", ""))
        return errs + (
            [] if out.get("verdict") == exp["verdict"] else [f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}"]
        )
    if group == "supply":
        return check_supply(out, exp)
    if group == "dep-review":
        r = json.loads(out.get("results") or "{}").get("dependency-review", {})
        errs = [] if r.get("status") == "ran" else [f"dependency-review status {r.get('status')!r} ({r.get('reason', '')})"]
        # The case runs with exact-head: 'true', which must make the audit full and say why.
        if out.get("mode") != "full" or "exact-head" not in (out.get("mode-reason") or ""):
            errs.append(f"mode {out.get('mode')!r} ({out.get('mode-reason')!r}), expected full for exact-head")
        return errs
    if group == "scorecard":
        r = json.loads(out.get("results") or "{}").get("scorecard", {})
        errs = []
        if r.get("status") != "ran" or not r.get("report_only"):
            errs.append(f"scorecard: status {r.get('status')!r} ({r.get('reason')}), expected a report-only run")
        if out.get("verdict") != exp["verdict"]:
            errs.append(f"verdict {out.get('verdict')!r}, expected {exp['verdict']!r}")
        return errs
    if group == "merge-group":
        return check_merge_group(out)
    errs = []
    if group == "security":
        results = json.loads(out.get("results") or "{}")
        for name in exp.get("fire", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or not r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')}, expected a finding")
        for name in exp.get("off", []):
            r = results.get(name, {})
            if (r.get("status"), r.get("reason")) != ("skipped", f"{name}: false"):
                errs.append(f"{name}: status {r.get('status')!r} ({r.get('reason')}), expected skipped by its switch")
        for name in exp.get("clean", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or r.get("count"):
                errs.append(f"{name}: status {r.get('status')!r} count {r.get('count')} {r.get('ids')}, expected ran with 0")
    if "package-contents" in exp:
        results = json.loads(out.get("package-contents-results") or "[]")
        got = [(r.get("package"), r.get("ecosystem"), sorted(d["path"] for d in r.get("denied", []))) for r in results]
        if got != [(p, e, sorted(d)) for p, e, d in exp["package-contents"]]:
            errs.append(f"package-contents results {got}, expected {exp['package-contents']}")
    if group == "secrets" and "min_findings" in exp and int(out.get("findings") or 0) < exp["min_findings"]:
        errs.append(f"findings {out.get('findings')}, expected >= {exp['min_findings']}")
    if group == "lint" and "failed" in exp:
        results = json.loads(out.get("results") or "{}")
        for name in [exp["failed"]] if isinstance(exp["failed"], str) else exp["failed"]:
            r = results.get(name, {})
            if r.get("status") != "fail":
                errs.append(f"{name}: status {r.get('status')!r}, expected fail")
    if group == "lint":
        results = json.loads(out.get("results") or "{}")
        for name, status in exp.get("checks", {}).items():
            if results.get(name, {}).get("status") != status:
                errs.append(f"{name}: status {results.get(name, {}).get('status')!r}, expected {status}")
        errs += [f"{name} ran, expected it not to" for name in exp.get("absent", []) if name in results]
    if group == "lint-hygiene":
        results = json.loads(out.get("hygiene-results") or "{}")
        for name in exp["hygiene"]:
            r = results.get(name, {})
            if r.get("status") != "ran" or not r.get("count"):
                errs.append(
                    f"hygiene {name}: status {r.get('status')!r} ({r.get('reason')}) count {r.get('count')}, expected findings"
                )
        for name in exp.get("hygiene_clean", []):
            r = results.get(name, {})
            if r.get("status") != "ran" or r.get("count") != 0:
                errs.append(
                    f"hygiene {name}: status {r.get('status')!r} ({r.get('reason')}) count {r.get('count')}, expected ran with 0"
                )
    for key, want in exp.items():
        if key in (
            "fire",
            "clean",
            "off",
            "min_findings",
            "failed",
            "checks",
            "absent",
            "hygiene",
            "hygiene_clean",
            "package-contents",
        ):
            continue
        if isinstance(want, str) and want.startswith("^"):
            if not out.get(key, "").startswith(want[1:]):
                errs.append(f"{key} {out.get(key)!r}, expected to start with {want[1:]!r}")
            continue
        if out.get(key, "") != want:
            errs.append(f"{key} {out.get(key)!r}, expected {want!r}")
    return errs


def main() -> int:
    group = sys.argv[1]
    if group == "typecheck-direct":
        return check_typecheck_direct()
    if group == "setup-ci":
        errs = check_setup()
        for e in errs:
            print(f"::error title=setup-ci {os.environ['CASE']}::{e}")
        return 1 if errs else 0
    needs = json.loads(os.environ["NEEDS"])
    failures = 0
    for job, exp in EXPECT[group].items():
        n = needs.get(job)
        if n is None:
            print(f"::error::{job}: not in needs")
            failures += 1
            continue
        if "result" in exp:  # a case that must fail its job, such as a guard that stops it
            errs = [] if n["result"] == exp["result"] else [f"job result {n['result']}, expected {exp['result']}"]
            rest = {k: v for k, v in exp.items() if k != "result"}
            if rest and not errs:  # a failed job keeps the outputs of the steps that ran
                errs = check(group, job, n.get("outputs", {}), rest)
        elif n["result"] != "success":
            errs = [f"job result {n['result']}"]
        else:
            errs = check(group, job, n.get("outputs", {}), exp)
        for e in errs:
            print(f"::error title={job}::{e}")
        print(f"{'FAIL' if errs else 'ok  '} {job}")
        failures += bool(errs)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
