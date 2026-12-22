"""security.yml: actionlint, the pin check, trivy config, checkov and OpenSSF Scorecard in one job.

Each check runs only when the files it reads were detected (through `languages`) and its input
switch is on. It reports ran | empty | skipped | error with a count, like supply-chain.

- actionlint: workflow files under .github/workflows (`actions`);
- pins: `uses:` and `FROM` references (`actions`, `docker`);
- trivy config: Dockerfiles and Kubernetes manifests and Helm charts (`docker`, `k8s`);
- checkov: Terraform (`terraform`);
- scorecard: the repository itself. A score is not a pass/fail test, so it is always
  report-only: it shows in the summary and never fails the verdict.

zizmor runs in supply-chain.yml, which audits workflow changes on every PR.
"""

from __future__ import annotations

import json
import os
import shutil

from ciwf import ecosystems, gha, languages, pins
from ciwf.gha import CiwfError, run, slug
from ciwf.results import drop_excluded_results, rebase_sarif_locations, verdict

CHECKS = ("actionlint", "pins", "trivy", "checkov", "scorecard")
USED_LANGUAGES = ("actions", "docker", "terraform", "k8s")
TRIVY_SCANNERS = {"docker": ["dockerfile"], "k8s": ["kubernetes", "helm"]}
CHECKOV_FRAMEWORKS = {"terraform": "terraform"}
WORKFLOW_FILES = ("**/.github/workflows/*.yml", "**/.github/workflows/*.yaml")
TRIVY_SEVERITIES = {
    "low": "LOW,MEDIUM,HIGH,CRITICAL",
    "moderate": "MEDIUM,HIGH,CRITICAL",
    "high": "HIGH,CRITICAL",
    "critical": "CRITICAL",
}
SCORECARD_LOW = 5  # checks scoring below this are listed
SCORECARD_EVENTS = ("schedule", "workflow_dispatch")


def result(status="skipped", count=0, ids=(), reason="", report_only=False) -> dict:
    return {"status": status, "count": count, "ids": sorted(set(ids)), "reason": reason, "report_only": report_only}


def parse_actionlint(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    return json.loads(text) if text else []


def actionlint_sarif(errors: list[dict]) -> dict:
    """SARIF 2.1.0 from actionlint's JSON output (actionlint has no SARIF formatter)."""
    results = [
        {
            "ruleId": e.get("kind") or "actionlint",
            "level": "error",
            "message": {"text": e.get("message", "")},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": e.get("filepath", "")},
                        "region": {
                            "startLine": max(int(e.get("line") or 1), 1),
                            "startColumn": max(int(e.get("column") or 1), 1),
                        },
                    }
                }
            ],
        }
        for e in errors
    ]
    rules = [{"id": r} for r in sorted({res["ruleId"] for res in results})]
    driver = {"name": "actionlint", "informationUri": "https://github.com/rhysd/actionlint", "rules": rules}
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": results}],
    }


def parse_trivy(path: str) -> list[tuple[str, str]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [
        (r.get("Target", ""), m.get("ID", ""))
        for r in data.get("Results") or []
        for m in r.get("Misconfigurations") or []
        if m.get("Status") == "FAIL"
    ]


def parse_checkov(path: str) -> list[tuple[str, int, str]]:
    """checkov -o json: one report object, or a list with one per framework -> (file, line, check id)."""
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        return []
    data = json.loads(text)
    reports = data if isinstance(data, list) else [data]
    out = []
    for r in reports:
        if not isinstance(r, dict):
            raise TypeError("unexpected checkov report")
        for c in (r.get("results") or {}).get("failed_checks") or []:
            lines = c.get("file_line_range") or [0]
            out.append((c.get("file_path", "").lstrip("/"), int(lines[0] or 0), c.get("check_id", "")))
    return out


def parse_scorecard(path: str) -> tuple[float, list[str]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    low = [c["name"] for c in data.get("checks", []) if 0 <= c.get("score", -1) < SCORECARD_LOW]
    return float(data.get("score", -1)), low


class Security:
    def __init__(self, cfg: dict, out: str):
        self.cfg, self.out = cfg, out
        os.makedirs(out, exist_ok=True)
        if cfg["sarif"]:
            os.makedirs(cfg["sarif_dir"], exist_ok=True)
        files = languages.list_files(cfg["root"], cfg["excludes"])
        # actionlint reads workflow files only; action metadata (action.yml) is checked by the pin scan.
        self.workflows = [gha.from_root(f, cfg["root"]) for f in files if ecosystems.matches_any(WORKFLOW_FILES, f)]

    def sarif(self, tool: str) -> str | None:
        return os.path.join(self.cfg["sarif_dir"], f"{tool}-{slug(self.cfg['root'])}.sarif") if self.cfg["sarif"] else None

    def actionlint(self) -> dict:
        if not self.cfg["actionlint"]:
            return result(reason="actionlint: false")
        if "actions" not in self.cfg["languages"]:
            return result(reason="actions not selected")
        if not self.workflows:
            return result("empty", reason="no workflow files")
        out = os.path.join(self.out, "actionlint.json")
        rc = run(["actionlint", "-format", "{{json .}}", *self.workflows], stdout=out)
        if rc not in (0, 1):
            return result("error", reason=f"actionlint exited {rc}")
        try:
            errors = parse_actionlint(out)
        except (OSError, json.JSONDecodeError) as exc:
            return result("error", reason=f"unreadable actionlint output: {exc}")
        for e in errors:
            gha.annotate("error", f"actionlint [{e.get('kind')}]: {e.get('message')}", file=e.get("filepath"), line=e.get("line"))
        sarif = self.sarif("actionlint")
        if sarif:
            with open(sarif, "w", encoding="utf-8") as f:
                json.dump(actionlint_sarif(errors), f)
        return result("ran", len(errors), [e.get("kind", "actionlint") for e in errors])

    def pins(self) -> dict:
        if not self.cfg["pins"]:
            return result(reason="pins: false")
        langs = self.cfg["languages"]
        if "actions" not in langs and "docker" not in langs:
            return result(reason="actions and docker not selected")
        issues = pins.scan(self.cfg["root"], self.cfg["excludes"], "actions" in langs, "docker" in langs)
        for i in issues:
            gha.annotate("error", i.message, file=i.file, line=i.line)
        return result("ran", len(issues), [i.status for i in issues])

    def trivy(self) -> dict:
        scanners = [s for lang in TRIVY_SCANNERS if lang in self.cfg["languages"] for s in TRIVY_SCANNERS[lang]]
        if not self.cfg["trivy"]:
            return result(reason="trivy: false")
        if not scanners:
            return result(reason="docker and k8s not selected")
        base = ["trivy", "config", "--quiet", "--skip-check-update", "--misconfig-scanners", ",".join(scanners),
                "--severity", TRIVY_SEVERITIES[self.cfg["severity"]]]  # fmt: skip
        for g in self.cfg["excludes"]:
            base += ["--skip-files", g]
        out = os.path.join(self.out, "trivy.json")
        rc = run(base + ["--exit-code", "1", "--format", "json", "--output", out, self.cfg["root"]])
        if rc not in (0, 1):
            return result("error", reason=f"trivy exited {rc}")
        try:
            hits = parse_trivy(out)
        except (OSError, json.JSONDecodeError) as exc:
            return result("error", reason=f"unreadable trivy output: {exc}")
        for target, check in hits:
            gha.annotate("error", f"trivy {check}", file=gha.from_root(target, self.cfg["root"]))
        sarif = self.sarif("trivy")
        if sarif:
            run(base + ["--format", "sarif", "--output", sarif, self.cfg["root"]])
        return result("ran", len(hits), [c for _, c in hits])

    def checkov(self) -> dict:
        frameworks = [CHECKOV_FRAMEWORKS[lang] for lang in CHECKOV_FRAMEWORKS if lang in self.cfg["languages"]]
        if not self.cfg["checkov"]:
            return result(reason="checkov: false")
        if not frameworks:
            return result(reason="terraform not selected")
        # --skip-download: no Prisma Cloud calls; findings carry no severity, so any failed check counts.
        base = ["checkov", "-d", self.cfg["root"], "--framework", ",".join(frameworks), "--quiet", "--compact",
                "--skip-download"]  # fmt: skip
        # checkov's --skip-path takes regexes, not the repository-relative globs of exclude-paths, so
        # excluded files are dropped from the findings and the SARIF afterwards instead.
        out = os.path.join(self.out, "checkov.json")
        rc = run(base + ["-o", "json"], stdout=out)
        if rc not in (0, 1):
            return result("error", reason=f"checkov exited {rc}")
        try:
            hits = parse_checkov(out)
        except (OSError, ValueError, TypeError) as exc:
            return result("error", reason=f"unreadable checkov output: {exc}")
        if rc == 1 and not hits:
            return result("error", reason="checkov exited 1 but reported no failed checks")
        root, excludes = self.cfg["root"], self.cfg["excludes"]
        hits = [h for h in hits if not languages.is_excluded(gha.from_root(h[0], root), excludes)]
        for file, line, check in hits:
            gha.annotate("error", f"checkov {check}", file=gha.from_root(file, self.cfg["root"]), line=line or None)
        sarif = self.sarif("checkov")
        if sarif:
            sarif_dir = os.path.join(self.out, "checkov-sarif")
            run(base + ["-o", "sarif", "--output-file-path", sarif_dir])
            produced = os.path.join(sarif_dir, "results_sarif.sarif")
            if os.path.isfile(produced):
                shutil.copyfile(produced, sarif)
                # checkov writes SARIF URIs relative to the working directory, not to -d.
                drop_excluded_results(sarif, excludes, os.getcwd())
        return result("ran", len(hits), [c for _, _, c in hits])

    def scorecard(self) -> dict:
        if not self.cfg["scorecard"]:
            return result(reason="scorecard: false", report_only=True)
        if not self.cfg["public"]:
            return result(reason="scorecard runs on public repositories only", report_only=True)
        if self.cfg["event"] not in SCORECARD_EVENTS:
            return result(reason="scorecard runs on schedule and workflow_dispatch only", report_only=True)
        token = self.cfg.get("scorecard_token", "")
        if not token:
            return result("error", reason="no token for scorecard", report_only=True)
        out = os.path.join(self.out, "scorecard.json")
        # Only this process gets the token; the other checks read repository files without it.
        env = {**os.environ, "GITHUB_AUTH_TOKEN": token}
        cmd = ["scorecard", f"--repo=github.com/{self.cfg['repository']}", "--format=json", "--show-details"]
        rc = run(cmd, stdout=out, env=env)
        if rc != 0:
            return result("error", reason=f"scorecard exited {rc}", report_only=True)
        try:
            score, low = parse_scorecard(out)
        except (OSError, json.JSONDecodeError, KeyError) as exc:
            return result("error", reason=f"unreadable scorecard output: {exc}", report_only=True)
        return result("ran", len(low), low, f"aggregate score {score}; checks below {SCORECARD_LOW} listed", report_only=True)


def config_from_env() -> dict:
    severity = gha.env("CIWF_SEVERITY", "high")
    if severity not in TRIVY_SEVERITIES:
        raise CiwfError(f"severity must be one of {', '.join(TRIVY_SEVERITIES)}, not '{severity}'")
    event = gha.env("CIWF_EVENT")
    return {
        "root": gha.normalize_root(gha.env("CIWF_ROOT", ".")),
        "languages": json.loads(gha.env("CIWF_LANGUAGES_RESOLVED", "[]")),
        "excludes": languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")),
        "severity": severity,
        "scorecard": gha.env_bool("CIWF_SCORECARD", True),
        "actionlint": gha.env_bool("CIWF_ACTIONLINT", True),
        "pins": gha.env_bool("CIWF_PINS", True),
        "trivy": gha.env_bool("CIWF_TRIVY", True),
        "checkov": gha.env_bool("CIWF_CHECKOV", True),
        "enforce": gha.env_bool("CIWF_ENFORCE", True),
        "sarif": gha.env_bool("CIWF_SARIF", True) and event not in ("pull_request", "pull_request_target"),
        "sarif_dir": gha.env("CIWF_SARIF_DIR") or os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-sarif"),
        "event": event,
        "public": gha.env("CIWF_REPO_PRIVATE") != "true",
        "repository": gha.env("GITHUB_REPOSITORY"),
    }


def main() -> int:
    cfg = config_from_env()
    # Take the token out of the environment, so actionlint, trivy and checkov never inherit it.
    cfg["scorecard_token"] = os.environ.pop("CIWF_SCORECARD_TOKEN", "")
    sec = Security(cfg, os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-security"))
    results = {name: getattr(sec, name)() for name in CHECKS}
    outcome, failed = verdict(results)
    sarif_files = sorted(os.listdir(cfg["sarif_dir"])) if cfg["sarif"] and os.path.isdir(cfg["sarif_dir"]) else []
    for name in sarif_files:
        rebase_sarif_locations(os.path.join(cfg["sarif_dir"], name), os.getcwd())
    gha.write_outputs(
        {
            "verdict": outcome,
            "findings": str(sum(r["count"] for r in results.values() if not r["report_only"])),
            "failed": ",".join(failed),
            "languages": json.dumps(cfg["languages"], separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
            "sarif": str(bool(sarif_files)).lower(),
        }
    )
    lines = [f"### security: {outcome}", "", f"Root: `{cfg['root']}`. Languages: `{json.dumps(cfg['languages'])}`.", "",
             "| Check | Status | Findings | Note |", "|---|---|---|---|"]  # fmt: skip
    for n, r in results.items():
        lines.append(
            f"| {n} | {r['status']} | {r['count'] if r['status'] == 'ran' else ''} | {r['reason']}{' (report-only)' if r['report_only'] else ''} |"
        )
    lines.append("")
    lines.append(
        f"SARIF: {len(sarif_files)} file(s) in the `sarif-security` artifact." if sarif_files else "SARIF: none written."
    )
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    if outcome in ("fail", "error"):
        gha.annotate("error" if cfg["enforce"] else "warning", f"security verdict {outcome}: {', '.join(failed)}")
        return 1 if cfg["enforce"] else 0
    return 0


if __name__ == "__main__":
    gha.run_main(main)
